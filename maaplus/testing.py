"""Faithful deterministic test doubles for MaaPlus task handlers."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal

import numpy as np

from .geometry import PathInterpolator, Point, PointResolver, Rect
from .locator import _LOCATOR_TYPES, FrameMatcher, Locator, locator_name
from .runtime import MatchResult, _FrameDetail
from .task import ExecutionContext
from .tick import Button, ClickStatus, CooldownDelay, Tick
from .timing import Timing


@dataclass(frozen=True, slots=True)
class _FakeResult:
    box: Rect | None = None
    text: str | None = None
    score: float | None = None


@dataclass(frozen=True, slots=True)
class _FakeDetail:
    hit: bool
    box: Rect | None = None
    best_result: _FakeResult | None = None
    filtered_results: tuple[_FakeResult, ...] = ()


def fake_match(
    box: Rect | None = None,
    *,
    text: str | None = None,
    score: float | None = None,
    boxes: Sequence[Rect] | None = None,
    texts: Sequence[str] | None = None,
    hit: bool | None = None,
    click_area: Callable[..., bool] | None = None,
) -> MatchResult:
    """Construct a real ``MatchResult`` for deterministic unit tests."""
    is_hit = (
        hit if hit is not None
        else (box is not None or text is not None or bool(boxes) or bool(texts))
    )
    if not is_hit:
        return MatchResult(_FakeDetail(hit=False), click_area)
    primary_box = box if box is not None else (boxes[0] if boxes else None)
    primary_text = text if text is not None else (texts[0] if texts else None)
    best = _FakeResult(box=primary_box, text=primary_text, score=score)
    filtered: list[_FakeResult] = []
    if boxes is not None or texts is not None:
        box_seq = tuple(boxes or ())
        text_seq = tuple(texts or ())
        count = max(len(box_seq), len(text_seq))
        for i in range(count):
            filtered.append(
                _FakeResult(
                    box=box_seq[i] if i < len(box_seq) else primary_box,
                    text=text_seq[i] if i < len(text_seq) else primary_text,
                    score=score,
                )
            )
    else:
        filtered.append(best)
    return MatchResult(
        _FakeDetail(
            hit=True,
            box=primary_box,
            best_result=best,
            filtered_results=tuple(filtered),
        ),
        click_area,
    )


class _FakeRuntime:
    """Minimal runtime backing ``FakeTick`` with recorded inputs and fake matches."""

    def __init__(self, owner: FakeTick) -> None:
        self._owner = owner
        self.debug = None
        self.memory: dict[Any, Any] = {}
        self._sent_ms = -float("inf")

    def idle_ms(self) -> float:
        return self._owner._now_ms - self._sent_ms

    def match(self, locator: Locator, image: np.ndarray, *, label: str | None = None) -> MatchResult:
        return self._owner._resolve_match(locator, image)

    def click(self, point: Point, duration: Timing | None = None) -> bool:
        self._sent_ms = self._owner._now_ms
        self._owner.clicks.append(point)
        return True

    def click_area(
        self,
        area: Rect,
        resolver: PointResolver | None = None,
        duration: Timing | None = None,
    ) -> bool:
        self._sent_ms = self._owner._now_ms
        self._owner.area_clicks.append(area)
        cx, cy = area[0] + area[2] // 2, area[1] + area[3] // 2
        self._owner.clicks.append((cx, cy))
        return True

    def swipe(
        self,
        points: Sequence[Point],
        duration: Timing | None = None,
        *,
        interpolation: PathInterpolator | None = None,
    ) -> bool:
        self._sent_ms = self._owner._now_ms
        self._owner.swipes.append(tuple(points))
        return True

    def click_key(self, key: int) -> bool:
        self._sent_ms = self._owner._now_ms
        self._owner.keys.append(key)
        return True

    def input_text(self, text: str) -> bool:
        self._sent_ms = self._owner._now_ms
        self._owner.texts.append(text)
        return True

    def mark(self, tag: str, image: np.ndarray, *, label: str = "") -> None:
        self._owner.marks.append((tag, label))

    def draw(self, image: np.ndarray, *boxes: Rect, label: str = "debug", color=(64, 224, 128)) -> Path | None:
        return None


class FakeTick(Tick):
    """Deterministic ``Tick`` test double that preserves real MaaPlus semantics.

    Unlike ad-hoc mocks, misses return a real ``MatchResult(hit=False)`` (never ``None``), and
    ``state_of()``, ``cooldown()``, ``steady()``, ``sustained()``, ``click_on()``, and
    ``click_first()`` all run the exact production ``Tick`` / ``ExecutionContext`` logic against
    an explicit ``now_ms`` clock.
    """

    __setattr__ = object.__setattr__
    __delattr__ = object.__delattr__

    def __init__(
        self,
        *,
        hits: Mapping[object, Any] | Iterable[object] = (),
        image: np.ndarray | None = None,
        execution: ExecutionContext | None = None,
        now_ms: float = 0.0,
        preemption_pending: bool = False,
        run_frame_matchers: bool = False,
    ) -> None:
        self.clicks: list[Point] = []
        self.area_clicks: list[Rect] = []
        self.swipes: list[tuple[Point, ...]] = []
        self.keys: list[int] = []
        self.texts: list[str] = []
        self.marks: list[tuple[str, str]] = []
        self.progress: list[tuple[int, int | None, str]] = []
        self._now_ms: float = float(now_ms)
        self._run_frame_matchers = run_frame_matchers
        self._hits_by_id: dict[int, Any] = {}
        self.set_hits(hits)
        runtime = _FakeRuntime(self)
        frame = image if image is not None else np.zeros((720, 1280, 3), dtype=np.uint8)
        ctx = execution if execution is not None else ExecutionContext(task_name="<fake>")

        def _on_progress(completed: int, total: int | None, message: str) -> None:
            self.progress.append((completed, total, message))

        super().__init__(
            runtime=runtime,  # type: ignore[arg-type]
            image=frame,
            execution=ctx,
            preemption_pending=preemption_pending,
            _on_progress=_on_progress,
        )

    def set_hits(self, hits: Mapping[object, Any] | Iterable[object]) -> None:
        """Replace configured hits for subsequent ticks (keys matched by locator identity).

        Because MaaFramework native locators are unhashable, pass either an iterable of bare
        locators/Buttons (meaning ``True``) or ``(locator, spec)`` 2-tuples, or a Mapping for
        hashable locators.
        """
        self._hits_by_id.clear()
        if isinstance(hits, Mapping):
            entries = hits.items()
        else:
            entries = []
            for item in hits:
                if (
                    isinstance(item, tuple)
                    and len(item) == 2
                    and isinstance(item[0], (*_LOCATOR_TYPES, Button))
                ):
                    entries.append(item)
                else:
                    entries.append((item, True))
        for loc, value in entries:
            target = loc.locator if isinstance(loc, Button) else loc
            self._hits_by_id[id(target)] = value

    def advance(
        self,
        delta_ms: float = 0.0,
        *,
        hits: Mapping[object, Any] | Iterable[object] | None = None,
        image: np.ndarray | None = None,
        preemption_pending: bool | None = None,
    ) -> FakeTick:
        """Advance the simulated execution clock and start a fresh frame on the same context."""
        self._now_ms += float(delta_ms)
        if hits is not None:
            self.set_hits(hits)
        if image is not None:
            object.__setattr__(self, "image", image)
        self.context._previous_image, self.context._image = self.context._image, self.image
        self.context._image_ms = self._now_ms
        if preemption_pending is not None:
            object.__setattr__(self, "preemption_pending", preemption_pending)
        self._matches.clear()
        self._route_cache.clear()
        self._mark_active(False)
        return self

    def elapsed_ms(self) -> float:
        return self._now_ms

    def _resolve_match(self, locator: Locator, image: np.ndarray) -> MatchResult:
        if id(locator) in self._hits_by_id:
            spec = self._hits_by_id[id(locator)]
            if callable(spec):
                spec = spec(self)
            if isinstance(spec, MatchResult):
                return MatchResult(spec.detail, self.runtime.click_area, spec.debug_path)
            if spec is None or spec is False:
                return MatchResult(_FakeDetail(hit=False), self.runtime.click_area)
            if spec is True:
                roi = getattr(locator, "roi", None)
                box = tuple(roi) if roi and len(roi) == 4 and roi[2] > 0 and roi[3] > 0 else (0, 0, 10, 10)
                return fake_match(box=box, click_area=self.runtime.click_area)  # type: ignore[arg-type]
            if isinstance(spec, str):
                return fake_match(box=(0, 0, 10, 10), text=spec, click_area=self.runtime.click_area)
            if isinstance(spec, tuple) and len(spec) == 4 and all(isinstance(v, int) for v in spec):
                return fake_match(box=spec, click_area=self.runtime.click_area)
            if isinstance(spec, dict):
                return fake_match(click_area=self.runtime.click_area, **spec)
            raise TypeError(f"Unsupported FakeTick hit specification: {spec!r}")
        if self._run_frame_matchers and isinstance(locator, FrameMatcher):
            box = locator.match_frame(image)
            return MatchResult(_FrameDetail(box), self.runtime.click_area)
        return MatchResult(_FakeDetail(hit=False), self.runtime.click_area)


def verify_frame(
    tick: Tick,
    *,
    expect: Iterable[Locator] = (),
    reject: Iterable[Locator] = (),
) -> list[str]:
    """Assert expected hits and rejected misses on ``tick``; return a list of failure messages."""
    failures: list[str] = []
    for locator in expect:
        if not tick.match(locator):
            failures.append(f"expected hit missed: {locator_name(locator) or locator!r}")
    for locator in reject:
        if hit := tick.match(locator):
            failures.append(f"rejected locator hit: {locator_name(locator) or locator!r} box={hit.box}")
    return failures


__all__ = ["FakeTick", "fake_match", "verify_frame"]
