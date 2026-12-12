from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, TypeVar, cast

from .geometry import PathInterpolator, Point, PointResolver, Rect
from .locator import _LOCATOR_TYPES, Locator
from .runtime import MatchResult, Runtime
from .timing import Timing, resolve as resolve_timing

if TYPE_CHECKING:
    import numpy

    from .task import ExecutionContext

StateT = TypeVar("StateT")
# Namespace for cooldown keys derived from an object's identity.
_BY_IDENTITY = object()


def _cooldown_key(key: object) -> object:
    """Index locators by identity so ``match()`` can reset them; keep other keys as given."""
    if isinstance(key, _LOCATOR_TYPES):
        return (_BY_IDENTITY, id(key))
    try:
        hash(key)
    except TypeError:
        return (_BY_IDENTITY, id(key))
    return key


@dataclass(frozen=True, slots=True)
class Tick:
    """One task-handler decision over one fixed screenshot.

    Every ``match()`` call uses the same image captured for this scheduler tick, while actions are
    forwarded to ``Runtime``. Task handlers receive a ``Tick`` directly; application code never
    needs to pass ``runtime`` and ``image`` separately.
    """

    runtime: Runtime
    image: numpy.ndarray
    execution: ExecutionContext | None = None
    # Whether, when this tick began, a higher-priority task was ready or a pause or stop had
    # been requested. Returning ``YIELD`` at a safe point lets the scheduler act on it.
    preemption_pending: bool = False
    _matches: dict[int, tuple[Locator, MatchResult]] = field(
        default_factory=dict, init=False, repr=False, compare=False,
    )
    # Set by a hit or an input; the scheduler clears it before the task handler runs so that
    # guard activity is not mistaken for the task's own progress.
    _active: bool = field(default=False, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.execution is None:
            from .task import ExecutionContext

            object.__setattr__(self, "execution", ExecutionContext(task_name="<detached>"))

    @property
    def context(self) -> ExecutionContext:
        """State for this task execution, fresh for each scheduled run."""
        return cast("ExecutionContext", self.execution)

    def state_of(self, factory: type[StateT] | Callable[[], StateT]) -> StateT:
        """Return this execution's state object for ``factory``, creating it on first use.

        Define the state as a class, usually a dataclass with defaults, and pass the class::

            @dataclass
            class FarmState:
                rounds: int = 0

            state = tick.state_of(FarmState)

        The same object comes back on every tick of this execution. A retry, a new submission,
        or the next periodic run starts from a fresh one. ``factory`` must be callable without
        arguments and hashable.
        """
        return self.context.state_of(factory)

    @property
    def active(self) -> bool:
        """Whether this tick has matched a locator or sent input since the handler began."""
        return self._active

    def _mark_active(self, active: bool = True) -> None:
        object.__setattr__(self, "_active", active)

    def elapsed_ms(self) -> float:
        """Milliseconds this execution has run, excluding pauses, preemption and guard holds.

        Record ``start = tick.elapsed_ms()`` and compare later readings against it to time a
        phase without counting time the task did not own the UI.
        """
        return self.context.elapsed_ms(monotonic())

    def match(
        self, locator: Locator, *, label: str | None = None, fresh: bool = False,
    ) -> MatchResult:
        """Recognize once per locator identity; ``fresh`` refreshes this tick's cache.

        A miss also resets the locator's ``cooldown()``, so pacing restarts from the first step
        the next time the element appears.
        """
        cached = self._matches.get(id(locator))
        if cached is not None and not fresh:
            result = cached[1]
        else:
            if label is None:
                result = self.runtime.match(locator, self.image)
            else:
                result = self.runtime.match(locator, self.image, label=label)
            self._matches[id(locator)] = (locator, result)
        if result.hit:
            self._mark_active()
        else:
            self.context._cooldowns.pop((_BY_IDENTITY, id(locator)), None)
        return result

    def match_any(self, *locators: Locator) -> tuple[Locator, MatchResult] | None:
        """Return the first locator that hits, with its result, or ``None`` when none do.

        Locators are tried in argument order and matching stops at the first hit.
        """
        if not locators:
            raise ValueError("match_any requires at least one locator")
        for locator in locators:
            result = self.match(locator)
            if result.hit:
                return locator, result
        return None

    def match_all(self, *locators: Locator) -> tuple[MatchResult, ...] | None:
        """Return every result in argument order when all locators hit, otherwise ``None``.

        Matching stops at the first miss.
        """
        if not locators:
            raise ValueError("match_all requires at least one locator")
        results: list[MatchResult] = []
        for locator in locators:
            result = self.match(locator)
            if not result.hit:
                return None
            results.append(result)
        return tuple(results)

    def click_on(
        self, locator: Locator, *, cooldown: Timing | timedelta = 0, target: Rect | None = None,
    ) -> bool:
        """Click a hit when ready. Return True only when input was sent."""
        return Button(locator, target, cooldown).press(self, self.match(locator))

    def click_first(
        self, *locators: Locator, cooldown: Timing | timedelta = 0, target: Rect | None = None,
    ) -> bool:
        """Act on the first visible locator. A cooling hit still blocks lower priorities."""
        found = self.match_any(*locators)
        if found is None:
            return False
        locator, result = found
        return Button(locator, target, cooldown).press(self, result)

    def cooldown(
        self, key: object, delay: Timing | timedelta | Sequence[Timing | timedelta],
    ) -> bool:
        """Return whether the action identified by ``key`` may run now, and start its cooldown.

        A single ``delay`` gives a fixed cooldown. A non-empty sequence gives stepped backoff:
        each permitted action waits for the next entry, and the last entry repeats. Passing a
        locator as ``key`` ties the pacing to that element, so a miss in ``match()`` resets it.
        """
        if isinstance(delay, (str, bytes)):
            raise TypeError("cooldown delay must be a timing or a sequence of timings")
        if isinstance(delay, Sequence):
            steps = tuple(delay)
            if not steps:
                raise ValueError("cooldown delay sequence must not be empty")
        else:
            steps = (delay,)

        from .task import _Cooldown

        index = _cooldown_key(key)
        cooldowns = self.context._cooldowns
        now = self.elapsed_ms()
        record = cooldowns.get(index)
        if record is not None and now < record.next_allowed_ms:
            return False
        step = 0 if record is None else min(record.step + 1, len(steps) - 1)
        wait_ms = resolve_timing(steps[step], name="cooldown delay")
        cooldowns[index] = _Cooldown(key, now + wait_ms, step)
        return True

    def reset_cooldown(self, key: object) -> None:
        """Forget the cooldown for ``key`` so its next action is allowed immediately."""
        self.context._cooldowns.pop(_cooldown_key(key), None)

    def draw(
        self, *boxes: Rect, label: str = "debug",
        color: tuple[int, int, int] = (64, 224, 128),
    ) -> Path | None:
        """Save this snapshot with boxes; return None when debug is disabled."""
        return self.runtime.draw(self.image, *boxes, label=label, color=color)

    def mark(self, tag: str, *, label: str = "") -> None:
        """Keep this snapshot as the latest evidence for ``tag`` until the next debug flush."""
        self.runtime.mark(tag, self.image, label=label)

    def click_key(self, key: int) -> None:
        """Send a platform key code."""
        self._mark_active()
        self.runtime.click_key(key)

    def input_text(self, text: str) -> None:
        """Type into the focused control."""
        self._mark_active()
        self.runtime.input_text(text)

    def click(self, point: Point, duration: Timing | None = None) -> bool:
        """Click one exact point."""
        self._mark_active()
        return self.runtime.click(point, duration)

    def click_area(
        self,
        area: Rect,
        resolver: PointResolver | None = None,
        duration: Timing | None = None,
    ) -> bool:
        """Resolve a point inside one rectangular area and click it."""
        self._mark_active()
        return self.runtime.click_area(area, resolver=resolver, duration=duration)

    def swipe(
        self,
        points: Sequence[Point],
        duration: Timing | None = None,
        *,
        interpolation: PathInterpolator | None = None,
    ) -> bool:
        self._mark_active()
        return self.runtime.swipe(points, duration, interpolation=interpolation)


@dataclass(frozen=True, slots=True)
class Button:
    """A locator, optional fixed click area and per-execution action cooldown."""

    locator: Locator
    target: Rect | None = None
    cooldown_ms: Timing | timedelta = 0

    def press(self, tick: Tick, result: MatchResult) -> bool:
        if not result or not tick.cooldown(self.locator, self.cooldown_ms):
            return False
        if self.target is None:
            if not result.click():
                raise RuntimeError("Matched button has no clickable box")
        else:
            tick.click_area(self.target)
        return True
