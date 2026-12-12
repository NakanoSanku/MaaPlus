from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum, auto
from time import monotonic
from typing import Generic, Protocol, TypeVar

from .task import TaskHandler, TaskResult, TaskStep
from .locator import Locator
from .log import get_logger
from .tick import Tick
from .timing import milliseconds

ContextT = TypeVar("ContextT")
TargetT = TypeVar("TargetT", contravariant=True)
logger = get_logger(__name__)


class NavigationState(Enum):
    """Outcome of one context-restoration step."""

    READY = auto()
    WAITING = auto()
    FAILED = auto()


class NavigationError(RuntimeError):
    """Raised when context restoration exceeds its configured limits."""


class Navigator(Protocol[TargetT]):
    """Application-defined adapter that makes an external UI context available.

    ``ensure()`` receives the current ``Tick``. It returns ``READY`` only when that snapshot already
    satisfies ``target``. It may perform one navigation action and return ``WAITING``; a terminal
    ``FAILED`` result stops the routed task. Legacy boolean returns remain accepted.
    """

    def ensure(self, target: TargetT, tick: Tick) -> NavigationState: ...


class GraphNavigator(Generic[ContextT]):
    """Stateless scene detection and shortest-path navigation, one action per tick.

    A scene transition usually takes longer than one scheduler interval, and the source scene
    stays recognizable while it plays. ``action_cooldown`` stops the same link action from
    being repeated during that time: after it runs once, the navigator only observes until the
    cooldown has passed. Pacing is per task execution and restarts when the route is
    invalidated. The default ``0`` repeats the action on every tick that still shows the source.
    """

    def __init__(
        self,
        *,
        on_unknown: Callable[[Tick], None] | None = None,
        action_cooldown: int | timedelta = 0,
    ) -> None:
        self.on_unknown = on_unknown
        self.action_cooldown = milliseconds(action_cooldown, name="action_cooldown")
        self._scenes: dict[ContextT, Locator | Callable[[Tick], bool]] = {}
        self._links: dict[ContextT, list[tuple[ContextT, Locator | Callable[[Tick], object]]]] = {}

    def scene(
        self, scene: ContextT, marker: Locator | Callable[[Tick], bool],
    ) -> GraphNavigator[ContextT]:
        if scene in self._scenes:
            raise ValueError(f"scene already registered: {scene!r}")
        self._scenes[scene] = marker
        self._links[scene] = []
        return self

    def link(
        self, source: ContextT, target: ContextT, action: Locator | Callable[[Tick], object],
    ) -> GraphNavigator[ContextT]:
        if source not in self._scenes or target not in self._scenes:
            raise ValueError("link endpoints must be registered scenes")
        if source == target:
            raise ValueError("a scene cannot link to itself")
        self._links[source].append((target, action))
        return self

    def detect(self, tick: Tick) -> ContextT | None:
        """Return the first registered scene whose marker hits on this snapshot."""
        for scene, marker in self._scenes.items():
            hit = marker(tick) if callable(marker) else tick.match(marker)
            if hit:
                return scene
        return None

    def ensure(self, target: ContextT, tick: Tick) -> NavigationState:
        if target not in self._scenes:
            raise ValueError(f"target scene is not registered: {target!r}")
        current = self.detect(tick)
        if current is None:
            if self.on_unknown is not None:
                self.on_unknown(tick)
            return NavigationState.WAITING
        if current == target:
            return NavigationState.READY

        visited = {current}
        pending = deque((neighbor, action) for neighbor, action in self._links[current])
        while pending:
            scene, first_action = pending.popleft()
            if scene in visited:
                continue
            visited.add(scene)
            if scene == target:
                if callable(first_action):
                    if self._may_act(tick, current, first_action):
                        first_action(tick)
                elif result := tick.match(first_action):
                    # Only a visible control starts the cooldown.
                    if self._may_act(tick, current, first_action):
                        result.click()
                return NavigationState.WAITING
            pending.extend((neighbor, first_action) for neighbor, _ in self._links[scene])
        return NavigationState.FAILED

    def _may_act(self, tick: Tick, source: ContextT, action: object) -> bool:
        """Whether the link action leaving ``source`` is outside its cooldown, starting one."""
        if not self.action_cooldown:
            return True
        # Keyed by source as well: one control (a shared Back button) may serve several links.
        return tick.cooldown((self, source, id(action)), self.action_cooldown)


@dataclass(slots=True)
class RoutedTaskHandler(Generic[ContextT]):
    """Task-handler wrapper that restores its required UI context before business logic."""

    handler: TaskHandler
    target: ContextT
    navigator: Navigator[ContextT]
    max_steps: int = 100
    timeout: int | None = 30_000
    yield_on_wait: bool = False

    def __call__(self, tick: Tick) -> TaskResult | TaskStep:
        context = getattr(tick, "context", None)
        # After reaching the target, the task owns the context until it yields
        # and another task takes over. This allows the business handler to
        # process private substates such as battles and result dialogs.
        # Direct calls without an ExecutionContext retain stateless behavior.
        if context is not None and context.route_ready:
            return self.handler(tick)

        raw_state = self.navigator.ensure(self.target, tick)
        if raw_state is True:
            state = NavigationState.READY
        elif raw_state is False:
            state = NavigationState.WAITING
        else:
            state = raw_state

        if not isinstance(state, NavigationState):
            raise TypeError("Navigator.ensure must return NavigationState or bool")

        if state is NavigationState.FAILED:
            raise NavigationError(f"failed to restore context {self.target!r}")
        if state is NavigationState.WAITING:
            if context is not None:
                context.route_steps += 1
                elapsed_ms = context.elapsed_ms(monotonic())
                if context.route_started_ms is None:
                    context.route_started_ms = elapsed_ms
                if context.route_steps > self.max_steps:
                    raise NavigationError(
                        f"context {self.target!r} exceeded {self.max_steps} navigation steps"
                    )
                if (
                    self.timeout is not None
                    and elapsed_ms - context.route_started_ms > self.timeout
                ):
                    raise NavigationError(
                        f"context {self.target!r} exceeded navigation timeout {self.timeout} ms"
                    )
            logger.debug("context pending target=%r", self.target)
            return TaskResult.YIELD if self.yield_on_wait else TaskResult.CONTINUE

        logger.debug("context ready target=%r", self.target)
        if context is not None:
            context.route_ready = True
            context.route_steps = 0
            context.route_started_ms = None
        return self.handler(tick)


def routed(
    handler: TaskHandler,
    *,
    target: ContextT,
    navigator: Navigator[ContextT],
    max_steps: int = 100,
    timeout: int | None = 30_000,
    yield_on_wait: bool = False,
) -> RoutedTaskHandler[ContextT]:
    """Wrap ``handler`` so each execution or resume first restores ``target`` context."""
    if max_steps <= 0:
        raise ValueError("navigation max_steps must be > 0")
    if timeout is not None and timeout <= 0:
        raise ValueError("navigation timeout must be > 0")
    return RoutedTaskHandler(
        handler=handler,
        target=target,
        navigator=navigator,
        max_steps=max_steps,
        timeout=timeout,
        yield_on_wait=yield_on_wait,
    )
