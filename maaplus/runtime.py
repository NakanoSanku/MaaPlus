from __future__ import annotations

import time
from math import hypot
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, cast

from .debug import Debug
from .geometry import PathInterpolator, Point, PointResolver, Rect
from .interaction import InteractionConfig
from .locator import Locator, locator_name, recognition_type
from .log import get_logger
from .timing import Timing, resolve as resolve_timing

if TYPE_CHECKING:
    import numpy

    from maa.define import RecognitionDetail, RecognitionResult

logger = get_logger(__name__)
recognition_logger = get_logger(f"{__name__}.recognition")
controller_logger = get_logger(f"{__name__}.controller")


def _result_attribute(result: Any, name: str) -> Any:
    try:
        return getattr(result, name, None)
    except Exception:
        return None


@dataclass(slots=True)
class MatchResult:
    """MaaFramework recognition result with click sugar."""

    detail: RecognitionDetail
    _click_area: Callable[..., bool] | None = field(default=None, repr=False)
    debug_path: Path | None = None

    @property
    def hit(self) -> bool:
        return bool(self.detail.hit)

    @property
    def box(self) -> Rect | None:
        if self.detail.box is None:
            return None
        return cast(Rect, tuple(self.detail.box))

    @property
    def best(self) -> RecognitionResult | None:
        """Native best result, when available."""
        return _result_attribute(self.detail, "best_result")

    @property
    def text(self) -> str | None:
        """OCR text from the native best result."""
        text = _result_attribute(self.best, "text")
        return text if isinstance(text, str) else None

    @property
    def score(self) -> float | None:
        """Recognition score from the native best result."""
        score = _result_attribute(self.best, "score")
        try:
            return float(score) if isinstance(score, (int, float)) and not isinstance(score, bool) else None
        except Exception:
            return None

    def _filtered(self) -> tuple[Any, ...]:
        try:
            results = _result_attribute(self.detail, "filtered_results")
            return tuple(results) if results is not None else ()
        except Exception:
            return ()

    @property
    def boxes(self) -> tuple[Rect, ...]:
        """Boxes from the native filtered results."""
        boxes: list[Rect] = []
        for result in self._filtered():
            try:
                box = tuple(_result_attribute(result, "box"))
                if len(box) == 4:
                    boxes.append(cast(Rect, box))
            except Exception:
                continue
        return tuple(boxes)

    @property
    def texts(self) -> tuple[str, ...]:
        """OCR texts from filtered results that expose text."""
        return tuple(
            text for result in self._filtered()
            if isinstance(text := _result_attribute(result, "text"), str)
        )

    def __bool__(self) -> bool:
        return self.hit

    def click(
        self,
        resolver: PointResolver | None = None,
        duration: Timing | None = None,
    ) -> bool:
        """Click the recognition box through the runtime area-click policy."""
        if not self.hit or self._click_area is None:
            return False

        box = self.box
        if box is None:
            return False

        return self._click_area(box, resolver=resolver, duration=duration)


class Runtime:
    """Synchronous MaaFramework facade with configurable interaction behavior."""

    __slots__ = (
        "tasker", "controller", "resource", "interaction", "debug", "on_screencap_error",
        "_last_input_end", "_last_point", "_closed",
    )

    def __init__(
        self,
        *,
        tasker: Any,
        controller: Any,
        resource: Any | None = None,
        interaction: InteractionConfig | None = None,
        debug: Debug | None = None,
        on_screencap_error: Callable[[Runtime, Exception], bool] | None = None,
    ) -> None:
        self.tasker = tasker
        self.controller = controller
        self.resource = resource
        self.interaction = interaction or InteractionConfig()
        self.debug = debug
        self.on_screencap_error = on_screencap_error
        self._last_input_end: float | None = None
        self._last_point: Point | None = None
        self._closed = False

    def screenshot(self) -> numpy.ndarray:
        """Capture a fresh screenshot.

        The tasker's recognition history is cleared first: MaaFramework keeps every recognition
        queryable until told otherwise, which grows without bound in a long-running process.
        When the capture fails and ``on_screencap_error`` is set, the hook runs once; it may
        repair the connection (for example with ``replace_controller()``) and return ``True``
        to retry once.
        """
        self._clear_tasker_cache()
        try:
            return self._capture()
        except Exception as exc:
            hook = self.on_screencap_error
            if hook is None or not hook(self, exc):
                raise
        logger.info("screenshot retry after recovery hook")
        return self._capture()

    def _clear_tasker_cache(self) -> None:
        # Compatible light-weight taskers may omit clear_cache().
        clear_cache = getattr(self.tasker, "clear_cache", None)
        if not callable(clear_cache):
            return
        try:
            clear_cache()
        except Exception:
            logger.warning("tasker cache clear failed", exc_info=True)

    def _capture(self) -> numpy.ndarray:
        started = time.perf_counter()
        job = self.controller.post_screencap().wait()
        elapsed_ms = (time.perf_counter() - started) * 1000
        if not job.succeeded:
            logger.error("screenshot failed elapsed_ms=%.1f", elapsed_ms)
            raise RuntimeError("MaaFramework screencap failed")

        image = job.get()
        logger.debug("screenshot captured elapsed_ms=%.1f", elapsed_ms)
        return image

    def replace_controller(self, controller: Any) -> None:
        """Switch to another connected controller, rebinding it to the tasker.

        The current controller stays in place when the bind is refused.
        """
        bind = getattr(self.tasker, "bind", None)
        if self.resource is not None and callable(bind):
            if not bind(self.resource, controller):
                raise RuntimeError("Failed to bind the replacement controller to the tasker")
        self.controller = controller
        logger.info("controller replaced")

    def match(
        self, locator: Locator, image: numpy.ndarray, *, label: str | None = None
    ) -> MatchResult:
        """Run a MaaFramework recognition parameter against the supplied screenshot."""
        reco_type = recognition_type(locator)
        type_name = getattr(reco_type, "name", str(reco_type))
        name = locator_name(locator)
        if label is None:
            label = name if name is not None else getattr(locator, "custom_recognition", type_name)
        started = time.perf_counter()
        job = self.tasker.post_recognition(reco_type, locator, image).wait()
        if not job.succeeded:
            elapsed_ms = (time.perf_counter() - started) * 1000
            recognition_logger.error(
                "recognition failed type=%s locator=%r elapsed_ms=%.1f",
                type_name,
                locator,
                elapsed_ms,
            )
            raise RuntimeError(f"MaaFramework recognition failed: {locator!r}")

        task_detail = job.get()
        if task_detail is None:
            recognition_logger.error(
                "recognition returned no task detail type=%s locator=%r",
                type_name,
                locator,
            )
            raise RuntimeError("MaaFramework recognition returned no task detail")

        recognition = next(
            (node.recognition for node in reversed(task_detail.nodes) if node.recognition is not None),
            None,
        )
        if recognition is None:
            recognition_logger.error(
                "recognition returned no detail type=%s locator=%r",
                type_name,
                locator,
            )
            raise RuntimeError("MaaFramework recognition returned no recognition detail")

        result = MatchResult(recognition, self.click_area)
        elapsed_ms = (time.perf_counter() - started) * 1000
        recognition_logger.debug(
            "recognition type=%s name=%s locator=%r hit=%s box=%s elapsed_ms=%.1f",
            type_name,
            name,
            locator,
            result.hit,
            result.box,
            elapsed_ms,
        )
        if self.debug is not None:
            result.debug_path = self.debug._match(
                image, locator, result,
                label,
            )
        return result

    def draw(
        self, image: numpy.ndarray, *boxes: Rect, label: str = "debug",
        color: tuple[int, int, int] = (64, 224, 128),
    ) -> Path | None:
        """Draw on a copy of an existing screenshot, or do nothing when debug is disabled."""
        if self.debug is None:
            return None
        return self.debug.draw(image, *boxes, label=label, color=color)

    def mark(self, tag: str, image: numpy.ndarray, *, label: str = "") -> None:
        """Keep ``image`` as the latest evidence for ``tag``; no-op when debug is disabled."""
        if self.debug is not None:
            self.debug.mark(tag, image, label=label)

    def click_area(
        self,
        area: Rect,
        resolver: PointResolver | None = None,
        duration: Timing | None = None,
    ) -> bool:
        """Resolve one point inside ``area`` and perform a normal click there."""
        x, y, width, height = area
        if width <= 0 or height <= 0:
            raise ValueError("click area must have positive width and height")

        strategy = resolver or self.interaction.click.resolver
        point = strategy((x, y, width, height))
        resolver_name = getattr(strategy, "__name__", type(strategy).__name__)
        controller_logger.debug(
            "click area=%s point=%s resolver=%s",
            area,
            point,
            resolver_name,
        )

        return self.click(point, duration)

    def click(self, point: Point, duration: Timing | None = None) -> bool:
        """Press one exact point for the runtime default duration unless overridden."""
        duration_ms = resolve_timing(
            self.interaction.click.duration if duration is None else duration,
            name="click duration",
        )
        controller_logger.debug("click point=%s duration_ms=%d", point, duration_ms)

        self._wait_action_interval(point)

        self._touch_down(point)
        try:
            self._sleep(duration_ms)
        finally:
            self._touch_up()

        self._last_input_end = time.monotonic()
        self._last_point = point
        return True

    def swipe(
        self,
        points: Sequence[Point],
        duration: Timing | None = None,
        *,
        interpolation: PathInterpolator | None = None,
    ) -> bool:
        """Move through a point path using runtime defaults unless overridden."""
        raw_path = tuple(points)
        if len(raw_path) < 2:
            raise ValueError("swipe requires at least two points")

        config = self.interaction.swipe
        # Distance-aware strategies such as ``timing.fitts()`` scale with the stroke length.
        distance = sum(
            hypot(end[0] - start[0], end[1] - start[1])
            for start, end in zip(raw_path, raw_path[1:])
        )
        duration_ms = resolve_timing(
            config.duration if duration is None else duration,
            name="swipe duration",
            distance=distance,
        )

        resolved_path = tuple((interpolation or config.interpolation)(raw_path))
        if len(resolved_path) < 2:
            raise ValueError("path interpolation must return at least two points")

        controller_logger.debug(
            "swipe points=%s path=%s duration_ms=%d", raw_path, resolved_path, duration_ms,
        )

        self._wait_action_interval(resolved_path[0])

        self._touch_down(resolved_path[0])
        started_at = time.monotonic()
        step_duration = duration_ms / 1000 / (len(resolved_path) - 1)

        try:
            for index, point in enumerate(resolved_path[1:], 1):
                delay = started_at + step_duration * index - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                self._touch_move(point)
        finally:
            self._touch_up()

        self._last_input_end = time.monotonic()
        self._last_point = resolved_path[-1]
        return True

    def _wait_action_interval(self, next_point: Point | None = None) -> None:
        if self._last_input_end is None:
            return

        # How far the finger travels from where the last action ended, for distance-aware
        # strategies such as ``timing.fitts()``.
        distance = None
        if self._last_point is not None and next_point is not None:
            distance = hypot(
                next_point[0] - self._last_point[0], next_point[1] - self._last_point[1],
            )
        interval_ms = resolve_timing(
            self.interaction.action_interval,
            name="action_interval",
            distance=distance,
        )
        remaining = interval_ms / 1000 - (time.monotonic() - self._last_input_end)
        if remaining > 0:
            controller_logger.debug(
                "action interval wait interval_ms=%d remaining_ms=%.1f",
                interval_ms,
                remaining * 1000,
            )
            time.sleep(remaining)

    @staticmethod
    def _sleep(milliseconds: int) -> None:
        if milliseconds > 0:
            time.sleep(milliseconds / 1000)

    def _touch_down(self, point: Point) -> None:
        x, y = point
        job = self.controller.post_touch_down(x, y).wait()
        if not job.succeeded:
            controller_logger.error("touch down failed point=%s", point)
            raise RuntimeError(f"MaaFramework touch down failed at ({x}, {y})")

    def _touch_move(self, point: Point) -> None:
        x, y = point
        job = self.controller.post_touch_move(x, y).wait()
        if not job.succeeded:
            controller_logger.error("touch move failed point=%s", point)
            raise RuntimeError(f"MaaFramework touch move failed at ({x}, {y})")

    def _touch_up(self) -> None:
        job = self.controller.post_touch_up().wait()
        if not job.succeeded:
            controller_logger.error("touch up failed")
            raise RuntimeError("MaaFramework touch up failed")

    def stop(self) -> None:
        if self._closed:
            return
        if not getattr(self.tasker, "running", False):
            return
        logger.info("tasker stop requested")
        job = self.tasker.post_stop().wait()
        if not job.succeeded:
            logger.error("tasker stop failed")
            raise RuntimeError("MaaFramework tasker stop failed")
        logger.info("tasker stopped")

    def close(self) -> None:
        """Stop the tasker and close optional wrapped resources when they provide a close hook."""
        if self._closed:
            return
        errors: list[BaseException] = []
        try:
            self.stop()
        except BaseException as exc:
            errors.append(exc)
        seen: set[int] = set()
        for resource in (self.tasker, self.controller, self.resource):
            if resource is None or id(resource) in seen:
                continue
            seen.add(id(resource))
            close = getattr(resource, "close", None)
            if callable(close):
                try:
                    close()
                except BaseException as exc:
                    errors.append(exc)
        self._closed = True
        if errors:
            raise errors[0]
