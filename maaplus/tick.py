from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, cast

from .geometry import PathInterpolator, Point, PointResolver, Rect
from .locator import _RECOGNITION_TYPES, Locator
from .runtime import MatchResult, Runtime
from .timing import Timing, milliseconds, resolve as resolve_timing

if TYPE_CHECKING:
    import numpy

    from .task import ExecutionContext

_LOCATOR_TYPES = tuple(_RECOGNITION_TYPES)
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
    _matches: dict[int, tuple[Locator, MatchResult]] = field(
        default_factory=dict, init=False, repr=False, compare=False,
    )

    def __post_init__(self) -> None:
        if self.execution is None:
            from .task import ExecutionContext

            object.__setattr__(self, "execution", ExecutionContext(task_name="<detached>"))
        # One Tick is one observed frame for ``stable()``, whoever constructs it.
        self.context._tick_seq += 1

    @property
    def context(self) -> ExecutionContext:
        """State for this task execution, fresh for each scheduled run."""
        return cast("ExecutionContext", self.execution)

    @property
    def state(self) -> dict[object, Any]:
        """Mutable state owned by this execution."""
        return self.context.state

    def _now_ms(self) -> float:
        """Execution time, which excludes scheduler pauses and preemption."""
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
        if not result.hit:
            self.context._cooldowns.pop((_BY_IDENTITY, id(locator)), None)
        return result

    def stable(
        self,
        locator: Locator,
        *,
        frames: int = 2,
        duration: int | timedelta = 0,
        drift: int = 2,
        label: str | None = None,
        fresh: bool = False,
    ) -> MatchResult | None:
        """Return the match only once the element has stopped moving.

        The locator must hit on ``frames`` consecutive ticks, for at least ``duration``, with no
        box coordinate changing by more than ``drift`` pixels between frames. Until then, and on
        a miss, the result is ``None``. Calling this again within the same tick does not count
        another frame.
        """
        if isinstance(frames, bool) or not isinstance(frames, int) or frames < 1:
            raise ValueError("frames must be a positive integer")
        if isinstance(drift, bool) or not isinstance(drift, int) or drift < 0:
            raise ValueError("drift must be a non-negative integer")
        duration_ms = milliseconds(duration, name="duration")

        from .task import _Stability

        result = self.match(locator, label=label, fresh=fresh)
        context = self.context
        key = id(locator)
        box = result.box if result.hit else None
        if box is None:
            context._stability.pop(key, None)
            context._cooldowns.pop((_BY_IDENTITY, key), None)
            return None

        now = self._now_ms()
        current = tuple(box)
        record = context._stability.get(key)
        if record is None or any(abs(a - b) > drift for a, b in zip(current, record.box)):
            # First sighting, or still moving: this frame starts a new streak.
            record = _Stability(locator, current, 1, now, context._tick_seq)
            context._stability[key] = record
        elif record.tick_seq != context._tick_seq:
            record.hits += 1
            record.box = current
            record.tick_seq = context._tick_seq

        if record.hits >= frames and now - record.first_seen_ms >= duration_ms:
            return result
        return None

    def cooldown(
        self, key: object, delay: Timing | timedelta | Sequence[Timing | timedelta],
    ) -> bool:
        """Return whether the action identified by ``key`` may run now, and start its cooldown.

        A single ``delay`` gives a fixed cooldown. A non-empty sequence gives stepped backoff:
        each permitted action waits for the next entry, and the last entry repeats. Passing a
        locator as ``key`` ties the pacing to that element, so a miss in ``match()`` resets it.
        """
        if isinstance(delay, Sequence) and not isinstance(delay, (str, bytes)):
            steps = tuple(delay)
            if not steps:
                raise ValueError("cooldown delay sequence must not be empty")
        else:
            steps = (delay,)

        from .task import _Cooldown

        index = _cooldown_key(key)
        cooldowns = self.context._cooldowns
        now = self._now_ms()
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

    def click(self, point: Point, duration: Timing | None = None) -> bool:
        """Click one exact point."""
        return self.runtime.click(point, duration)

    def click_area(
        self,
        area: Rect,
        resolver: PointResolver | None = None,
        duration: Timing | None = None,
    ) -> bool:
        """Resolve a point inside one rectangular area and click it."""
        return self.runtime.click_area(area, resolver=resolver, duration=duration)

    def swipe(
        self,
        points: Sequence[Point],
        duration: Timing | None = None,
        *,
        interpolation: PathInterpolator | None = None,
    ) -> bool:
        return self.runtime.swipe(points, duration, interpolation=interpolation)
