from __future__ import annotations

from collections import deque
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum, auto
from time import monotonic
from typing import Generic, Protocol, TypeVar

from .task import ExecutionContext, TaskHandler, TaskResult, TaskStep
from .locator import Locator
from .log import get_logger
from .tick import Tick
from .timing import milliseconds
from .vision import STILL_AREA, changed_area

ContextT = TypeVar("ContextT")
TargetT = TypeVar("TargetT", contravariant=True)
logger = get_logger(__name__)
# A recognized page that is still moving is worth another look right away.
_SETTLE_POLL_MS = 20
# An unknown picture that does not change is searched again only after this.
_SEARCH_AGAIN_MS = 1_000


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
    cooldown has passed. An action that returns ``False`` did nothing and starts no cooldown, so it
    can look again on the next tick. Pacing is per task execution and restarts when the route is
    invalidated. The default ``0`` repeats the action on every tick that still shows the source.
    ``retry_ms`` shortens that for a page that looks as it did when the tap was sent. One that has
    changed received it, even if it is at rest again before the next page opens, and a frozen
    picture may only be lagging. Both wait for the cooldown.

    ``settle_ms`` holds the first action on a scene until the picture is at rest, at most that long.

    An unknown page is the most expensive one: every marker runs and misses. ``unknown_delay``
    lists the waits in milliseconds after consecutive unknown snapshots, the last one repeating.

    Scenes are recognized in registration order, the first hit wins. With many scenes, set
    ``nearby_misses`` to look for the last recognized scene and its linked neighbors first. Only
    after that many snapshots without any of them does ``detect()`` search every scene again;
    until then, and between two such searches, it reports an unknown page. Declare what registration order alone used to settle:
    ``overlay`` scenes can cover any page and are always checked first, ``shared`` scenes have a
    marker that other pages show as well and are only accepted by the full search. A scene is
    also never accepted before the linked scenes registered ahead of it have missed.
    """

    def __init__(
        self,
        *,
        on_unknown: Callable[[Tick], None] | None = None,
        action_cooldown: int | timedelta = 0,
        retry_ms: int | timedelta | None = None,
        settle_ms: int | timedelta = 0,
        scene_stall_timeout: int | timedelta | None = None,
        unknown_delay: Sequence[int | timedelta] = (),
        nearby_misses: int = 0,
    ) -> None:
        if isinstance(nearby_misses, bool) or not isinstance(nearby_misses, int) or nearby_misses < 0:
            raise ValueError("nearby_misses must be a non-negative integer")
        self.nearby_misses = nearby_misses
        self.unknown_delay = tuple(milliseconds(step, name="unknown_delay") for step in unknown_delay)
        self.on_unknown = on_unknown
        self.action_cooldown = milliseconds(action_cooldown, name="action_cooldown")
        self.retry_ms = None if retry_ms is None else milliseconds(retry_ms, name="retry_ms", positive=True)
        self.settle_ms = milliseconds(settle_ms, name="settle_ms")
        self.scene_stall_timeout = (
            None if scene_stall_timeout is None
            else milliseconds(scene_stall_timeout, name="scene_stall_timeout", positive=True)
        )
        self._scenes: dict[ContextT, Locator | Callable[[Tick], bool]] = {}
        self._links: dict[ContextT, list[tuple[ContextT, Locator | Callable[[Tick], object]]]] = {}
        self._overlays: list[ContextT] = []
        self._shared: set[ContextT] = set()
        self._neighbors: dict[ContextT, tuple[ContextT, ...]] = {}

    def scene(
        self, scene: ContextT, marker: Locator | Callable[[Tick], bool],
        *, overlay: bool = False, shared: bool = False,
    ) -> GraphNavigator[ContextT]:
        if scene in self._scenes:
            raise ValueError(f"scene already registered: {scene!r}")
        if overlay and shared:
            raise ValueError("an overlay scene needs a marker of its own")
        if overlay:
            self._overlays.append(scene)
        if shared:
            self._shared.add(scene)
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
        self._neighbors.clear()
        return self

    @property
    def overlays(self) -> tuple[ContextT, ...]:
        """Scenes registered with ``overlay=True``."""
        return tuple(self._overlays)

    def outgoing(self, scene: ContextT) -> tuple[ContextT, ...]:
        """Return direct outgoing neighbor scenes in registration order."""
        return tuple(target for target, _ in self._links.get(scene, ()))

    def path(self, source: ContextT, target: ContextT) -> tuple[ContextT, ...] | None:
        """Return a shortest scene path from ``source`` to ``target``, or ``None``."""
        if source not in self._scenes or target not in self._scenes:
            return None
        if source == target:
            return (source,)
        visited = {source}
        pending: deque[tuple[ContextT, tuple[ContextT, ...]]] = deque([(source, (source,))])
        while pending:
            current, trail = pending.popleft()
            for neighbor, _ in self._links.get(current, ()):
                if neighbor in visited:
                    continue
                next_trail = (*trail, neighbor)
                if neighbor == target:
                    return next_trail
                visited.add(neighbor)
                pending.append((neighbor, next_trail))
        return None

    def can_reach(self, source: ContextT, target: ContextT) -> bool:
        """Return whether a directed path exists from ``source`` to ``target``."""
        return self.path(source, target) is not None

    def detect(self, tick: Tick, *, fresh: bool = False) -> ContextT | None:
        """Return the scene on this snapshot, or ``None``; see the class for the search order."""
        cache = getattr(tick, "_route_cache", None)
        if isinstance(cache, dict) and not fresh and id(self) in cache:
            return cache[id(self)]
        found = self._search_nearby(tick) if self.nearby_misses else self._first(tick, self._scenes)
        if isinstance(cache, dict):
            cache[id(self)] = found
        return found

    def _first(self, tick: Tick, scenes: Iterable[ContextT]) -> ContextT | None:
        for scene in scenes:
            marker = self._scenes[scene]
            if marker(tick) if callable(marker) else tick.match(marker):
                return scene
        return None

    def _search_nearby(self, tick: Tick) -> ContextT | None:
        if tick.context._unknown_image is not None:
            image, searched_ms = tick.context._unknown_image
            if (image is not tick.image and tick.elapsed_ms() - searched_ms < _SEARCH_AGAIN_MS
                    and not changed_area(image, tick.image, 0.5)):
                return None  # Still the same loading screen.
            tick.context._unknown_image = None
        overlay = self._first(tick, self._overlays)
        if overlay is not None:
            return overlay  # The page below stays the one to look for afterwards.
        memory = tick.context._last_scene
        last, misses = memory.get(self, (None, 0))
        if last is not None:
            found = self._first(tick, self._near(last))
            if found is not None:
                # A child page often keeps its parent's marker in view.
                order = list(self._scenes)
                ahead = (scene for scene in self._near(found) if order.index(scene) < order.index(found))
                first = self._first(tick, ahead)
                found = found if first is None else first
                memory[self] = found, 0
                return found
            # A picture that has just come to rest is worth the full search one snapshot earlier.
            if misses < self.nearby_misses - tick.still():
                memory[self] = last, misses + 1
                return None
        overlays = set(self._overlays)
        found = self._first(tick, (scene for scene in self._scenes if scene not in overlays))
        if found is None:
            tick.context._unknown_image = tick.image, tick.elapsed_ms()
            if last is not None:
                memory[self] = last, 0
        elif found in self._shared:
            memory.pop(self, None)
        else:
            memory[self] = found, 0
        return found

    def _near(self, scene: ContextT) -> tuple[ContextT, ...]:
        """``scene`` and the pages linked to or from it that a nearby search may accept."""
        if scene not in self._neighbors:
            linked = {scene, *self.outgoing(scene)}
            linked.update(source for source in self._scenes if scene in self.outgoing(source))
            linked -= self._shared.union(self._overlays)
            self._neighbors[scene] = tuple(item for item in self._scenes if item in linked)
        return self._neighbors[scene]

    def ensure(
        self, target: ContextT, tick: Tick, *, accept: Collection[ContextT] = (), act: bool = True,
    ) -> NavigationState:
        """Take one step towards ``target``; ``READY`` once the snapshot shows it.

        ``accept`` names further scenes that are just as good, such as a page beyond ``target``
        on which the task can resume. They end the navigation but are never its destination.
        ``act=False`` only observes: an application can report the current scene and wait for the
        user or the game to leave it, without its dwell time counting as a stall.
        """
        if target not in self._scenes:
            raise ValueError(f"target scene is not registered: {target!r}")
        current = self.detect(tick)
        context = tick.context
        now = tick.elapsed_ms()
        if not act or context.route_scene is None or context.route_scene[0] != current:
            context.route_scene = (current, now)
        context.route_unknown = context.route_unknown + 1 if current is None else 0
        if current is None:
            if self.unknown_delay:
                context.route_delay_ms = self.unknown_delay[min(context.route_unknown, len(self.unknown_delay)) - 1]
            if self.on_unknown is not None:
                self.on_unknown(tick)
            return NavigationState.WAITING
        if current == target or current in accept:
            context.route_scene = None
            return NavigationState.READY
        if not act:
            return NavigationState.WAITING
        dwell = now - context.route_scene[1]
        if self.scene_stall_timeout is not None and dwell > self.scene_stall_timeout:
            raise NavigationError(f"navigation stalled on scene {current!r} toward {target!r}")
        if self.settle_ms and dwell < self.settle_ms and not tick.still():
            context.route_delay_ms = _SETTLE_POLL_MS
            return NavigationState.WAITING

        visited = {current}
        pending = deque((neighbor, action) for neighbor, action in self._links[current])
        while pending:
            scene, first_action = pending.popleft()
            if scene in visited:
                continue
            visited.add(scene)
            if scene == target:
                if callable(first_action):
                    self._act(tick, current, first_action, lambda: first_action(tick) is not False)
                elif result := tick.match(first_action):
                    # Only a visible control starts the cooldown.
                    self._act(tick, current, first_action, result.click)
                return NavigationState.WAITING
            pending.extend((neighbor, first_action) for neighbor, _ in self._links[scene])
        return NavigationState.FAILED

    def _act(self, tick: Tick, source: ContextT, action: object, send: Callable[[], bool]) -> None:
        """Run the link action leaving ``source`` unless it is cooling down."""
        if tick.outdated():
            return
        context = tick.context
        if not self.action_cooldown:
            send()
            return
        # Keyed by source as well: one control (a shared Back button) may serve several links.
        key, now = (self, source, id(action)), context._image_ms
        if self.retry_ms is not None and context._route_tap is not None:
            tapped, image, sent_ms = context._route_tap
            if (tapped == key and now - sent_ms >= self.retry_ms and changed_area(image, tick.image) < STILL_AREA
                    and changed_area(image, tick.image, 0)):
                tick.reset_cooldown(key)
        if tick.paced(key, self.action_cooldown, send):
            context._route_tap = key, tick.image, now


def _last_scene(context: ExecutionContext) -> str:
    return "" if context.route_scene is None else f", last scene {context.route_scene[0]!r}"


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

        if context is not None:
            context.route_delay_ms = None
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
                        f"{_last_scene(context)}"
                    )
                if (
                    self.timeout is not None
                    and elapsed_ms - context.route_started_ms > self.timeout
                ):
                    raise NavigationError(
                        f"context {self.target!r} exceeded navigation timeout {self.timeout} ms"
                        f"{_last_scene(context)}"
                    )
            logger.debug("context pending target=%r", self.target)
            pending = TaskResult.YIELD if self.yield_on_wait else TaskResult.CONTINUE
            delay_ms = None if context is None else context.route_delay_ms
            return pending if delay_ms is None else pending.after(delay_ms)

        logger.debug("context ready target=%r", self.target)
        if context is not None:
            context.route_ready = True
            context.route_steps = 0
            context.route_started_ms = None
            context.route_scene = None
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
