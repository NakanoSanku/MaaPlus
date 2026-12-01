from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from .geometry import PathInterpolator, Point, PointResolver, Rect
from .locator import Locator
from .runtime import MatchResult, Runtime
from .timing import Timing

if TYPE_CHECKING:
    import numpy

    from .task import ExecutionContext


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

    @property
    def context(self) -> ExecutionContext:
        """State for this task execution, fresh for each scheduled run."""
        return cast("ExecutionContext", self.execution)

    @property
    def state(self) -> dict[object, Any]:
        """Mutable state owned by this execution."""
        return self.context.state

    def expedite_next_tick(self, delay_ms: int = 0) -> None:
        """Cap the scheduler delay before the next tick of this task, once."""
        if type(delay_ms) is not int or delay_ms < 0:
            raise ValueError("delay_ms must be a non-negative integer")
        previous = self.context._next_tick_delay_ms
        self.context._next_tick_delay_ms = delay_ms if previous is None else min(previous, delay_ms)

    def match(
        self, locator: Locator, *, label: str | None = None, fresh: bool = False,
    ) -> MatchResult:
        """Recognize once per locator identity; ``fresh`` refreshes this tick's cache."""
        cached = self._matches.get(id(locator))
        if cached is not None and not fresh:
            return cached[1]
        if label is None:
            result = self.runtime.match(locator, self.image)
        else:
            result = self.runtime.match(locator, self.image, label=label)
        self._matches[id(locator)] = (locator, result)
        return result

    def draw(
        self, *boxes: Rect, label: str = "debug",
        color: tuple[int, int, int] = (64, 224, 128),
    ) -> Path | None:
        """Save this snapshot with boxes; return None when debug is disabled."""
        return self.runtime.draw(self.image, *boxes, label=label, color=color)

    def click(
        self,
        point: Point,
        duration: Timing | None = None,
        *,
        pre_delay: Timing | None = None,
        post_delay: Timing | None = None,
    ) -> bool:
        """Click one exact point."""
        if pre_delay is None and post_delay is None:
            if duration is None:
                return self.runtime.click(point)
            return self.runtime.click(point, duration)

        return self.runtime.click(
            point,
            duration,
            pre_delay=pre_delay,
            post_delay=post_delay,
        )

    def click_area(
        self,
        area: Rect,
        resolver: PointResolver | None = None,
        duration: Timing | None = None,
        *,
        pre_delay: Timing | None = None,
        post_delay: Timing | None = None,
    ) -> bool:
        """Resolve a point inside one rectangular area and click it."""
        return self.runtime.click_area(
            area,
            resolver=resolver,
            duration=duration,
            pre_delay=pre_delay,
            post_delay=post_delay,
        )

    def swipe(
        self,
        points: Sequence[Point],
        duration: Timing | None = None,
        *,
        pre_delay: Timing | None = None,
        post_delay: Timing | None = None,
        interpolation: PathInterpolator | None = None,
    ) -> bool:
        if pre_delay is None and post_delay is None and interpolation is None:
            if duration is None:
                return self.runtime.swipe(points)
            return self.runtime.swipe(points, duration)

        return self.runtime.swipe(
            points,
            duration,
            pre_delay=pre_delay,
            post_delay=post_delay,
            interpolation=interpolation,
        )
