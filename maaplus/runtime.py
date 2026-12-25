from __future__ import annotations

import time
from contextlib import nullcontext
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from math import hypot
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, cast

from maa.pipeline import JTemplateMatch

from .debug import Debug
from .geometry import PathInterpolator, Point, PointResolver, Rect
from .interaction import InteractionConfig
from .locator import FrameMatcher, Locator, locator_name, recognition_type
from .log import get_logger
from .timing import Timing, milliseconds, resolve as resolve_timing
from .vision import template_absent

if TYPE_CHECKING:
    import numpy

    from maa.define import RecognitionDetail, RecognitionResult
    from maa.job import Job

logger = get_logger(__name__)
recognition_logger = get_logger(f"{__name__}.recognition")
controller_logger = get_logger(f"{__name__}.controller")


class MaaRuntimeError(RuntimeError):
    """A runtime operation failed, as distinct from a normal recognition miss or a task error."""


def _result_attribute(result: Any, name: str) -> Any:
    try:
        return getattr(result, name, None)
    except Exception:
        return None


@dataclass(frozen=True, slots=True)
class MatchItem:
    """One paired filtered recognition entry."""

    box: Rect | None
    text: str | None = None
    score: float | None = None


@dataclass(frozen=True, slots=True)
class _FrameDetail:
    box: Rect | None

    @property
    def hit(self) -> bool:
        return self.box is not None


@dataclass(slots=True)
class MatchResult:
    """MaaFramework recognition result with click sugar."""

    detail: RecognitionDetail | _FrameDetail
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
        """Native filtered boxes, or the single box returned by a frame matcher."""
        if isinstance(self.detail, _FrameDetail):
            return () if self.detail.box is None else (self.detail.box,)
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

    @property
    def items(self) -> tuple[MatchItem, ...]:
        """Paired ``(box, text, score)`` entries from filtered results or a frame matcher."""
        if isinstance(self.detail, _FrameDetail):
            return () if self.detail.box is None else (MatchItem(self.detail.box),)
        items: list[MatchItem] = []
        for result in self._filtered():
            raw_box = _result_attribute(result, "box")
            box: Rect | None = None
            if raw_box is not None:
                try:
                    candidate = tuple(raw_box)
                    if len(candidate) == 4:
                        box = cast(Rect, candidate)
                except Exception:
                    box = None
            raw_text = _result_attribute(result, "text")
            text = raw_text if isinstance(raw_text, str) else None
            raw_score = _result_attribute(result, "score")
            score = (
                float(raw_score)
                if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool)
                else None
            )
            items.append(MatchItem(box=box, text=text, score=score))
        return tuple(items)

    def __bool__(self) -> bool:
        return self.hit

    def click(
        self,
        resolver: PointResolver | None = None,
        duration: Timing | None = None,
    ) -> bool:
        """Click the recognition box through the runtime area-click policy.

        False means that nothing was sent: there is no box, or ``input_gate`` held the tap back.
        """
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
        "screencap_timeout", "on_frame", "input_gate", "input_lock", "template_root", "memory",
        "_last_input_end", "_last_point", "_closed", "_before_input",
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
        screencap_timeout: int | timedelta | None = None,
        on_frame: Callable[[Any], None] | None = None,
        input_gate: Callable[[], bool] | None = None,
        template_root: Path | None = None,
    ) -> None:
        self.tasker = tasker
        self.controller = controller
        self.resource = resource
        self.interaction = interaction or InteractionConfig()
        self.debug = debug
        self.on_screencap_error = on_screencap_error
        self.screencap_timeout: int | None = (
            None if screencap_timeout is None
            else milliseconds(screencap_timeout, name="screencap_timeout", positive=True)
        )
        self.on_frame = on_frame
        self.input_gate = input_gate
        self.input_lock = nullcontext()
        # The ``image`` folder of the resource bundle. Set it to answer template misses locally.
        self.template_root = None if template_root is None else Path(template_root)
        # What an application learned about this device's screens. ``state_of()`` ends with each task.
        self.memory: dict[Any, Any] = {}
        self._last_input_end: float | None = None
        self._last_point: Point | None = None
        self._closed = False
        # Set by the scheduler while guards still owe this tick's screenshot a check.
        self._before_input: Callable[[], None] | None = None

    @classmethod
    def from_maa(
        cls,
        *,
        tasker: Any,
        controller: Any,
        resource: Any,
        bind: bool = True,
        interaction: InteractionConfig | None = None,
        debug: Debug | None = None,
        on_screencap_error: Callable[[Runtime, Exception], bool] | None = None,
        screencap_timeout: int | timedelta | None = None,
        on_frame: Callable[[Any], None] | None = None,
        input_gate: Callable[[], bool] | None = None,
        template_root: Path | None = None,
    ) -> Runtime:
        """Bind MaaFramework objects and return an owned Runtime."""
        if bind and not tasker.bind(resource, controller):
            raise MaaRuntimeError("Failed to bind MaaFramework resource/controller to tasker")
        if getattr(tasker, "inited", True) is False:
            raise MaaRuntimeError("MaaFramework tasker is not initialized")
        return cls(
            tasker=tasker,
            controller=controller,
            resource=resource,
            interaction=interaction,
            debug=debug,
            on_screencap_error=on_screencap_error,
            screencap_timeout=screencap_timeout,
            on_frame=on_frame,
            input_gate=input_gate,
            template_root=template_root,
        )

    def seconds_since_input(self) -> float | None:
        """How long ago the last touch, key or text was sent, or ``None`` if none was."""
        return None if self._last_input_end is None else time.monotonic() - self._last_input_end

    def __enter__(self) -> Runtime:
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        self.close()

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
        pending = self.controller.post_screencap()
        if self.screencap_timeout is not None and isinstance(getattr(pending, "done", None), bool):
            deadline = time.monotonic() + self.screencap_timeout / 1000
            while not pending.done:
                if time.monotonic() >= deadline:
                    elapsed_ms = (time.perf_counter() - started) * 1000
                    logger.error("screenshot timed out elapsed_ms=%.1f", elapsed_ms)
                    raise MaaRuntimeError(
                        f"MaaFramework screencap timed out after {self.screencap_timeout} ms"
                    )
                time.sleep(0.002)
            job = pending
        else:
            job = pending.wait()
        elapsed_ms = (time.perf_counter() - started) * 1000
        if not job.succeeded:
            logger.error("screenshot failed elapsed_ms=%.1f", elapsed_ms)
            raise MaaRuntimeError("MaaFramework screencap failed")

        image = job.get()
        if hasattr(image, "ndim") and hasattr(image, "shape") and hasattr(image, "size"):
            if image.ndim != 3 or image.shape[2] != 3 or not image.size:
                logger.error("screenshot returned invalid frame shape=%r", getattr(image, "shape", None))
                raise MaaRuntimeError("MaaFramework returned an invalid screenshot")
        logger.debug("screenshot captured elapsed_ms=%.1f", elapsed_ms)
        if self.on_frame is not None:
            try:
                self.on_frame(image)
            except Exception:
                logger.warning("on_frame callback failed", exc_info=True)
        return image

    def replace_controller(self, controller: Any, *, close_previous: bool = True) -> None:
        """Switch to another connected controller, rebinding it to the tasker.

        On failure the caller still owns the replacement. Set close_previous=False for
        a shared controller. Native bindings without close() release on garbage collection.
        """
        if self._closed:
            raise MaaRuntimeError("Runtime is closed")
        previous = self.controller
        if controller is previous:
            return
        bind = getattr(self.tasker, "bind", None)
        if self.resource is not None and callable(bind):
            try:
                if not bind(self.resource, controller):
                    raise MaaRuntimeError("Failed to bind the replacement controller to the tasker")
            except Exception:
                # Some bindings update their strong references before the native bind.
                try:
                    if not bind(self.resource, previous):
                        logger.error("Could not restore previous controller binding")
                except Exception:
                    logger.exception("Could not restore previous controller binding")
                raise
        self.controller = controller
        self._last_input_end = self._last_point = None
        close = getattr(previous, "close", None)
        if close_previous and callable(close) and previous is not self.resource and previous is not self.tasker:
            try:
                close()
            except Exception:
                logger.warning("Could not close previous controller", exc_info=True)
        logger.info("controller replaced")

    def post_start_app(self, package: str) -> Job:
        """Start an app asynchronously. Poll the returned job on subsequent ticks."""
        return self.controller.post_start_app(package)

    def post_stop_app(self, package: str) -> Job:
        """Stop an app asynchronously. Poll the returned job on subsequent ticks."""
        return self.controller.post_stop_app(package)

    def start_app(self, package: str) -> None:
        if not self.post_start_app(package).wait().succeeded:
            raise MaaRuntimeError(f"MaaFramework failed to start {package!r}")

    def stop_app(self, package: str) -> None:
        if not self.post_stop_app(package).wait().succeeded:
            raise MaaRuntimeError(f"MaaFramework failed to stop {package!r}")

    def match(
        self, locator: Locator, image: numpy.ndarray, *, label: str | None = None
    ) -> MatchResult:
        """Run a native recognition parameter or local matcher on this screenshot."""
        name = locator_name(locator)
        started = time.perf_counter()
        if isinstance(locator, FrameMatcher):
            type_name = type(locator).__name__
            box = locator.match_frame(image)
            if box is not None and (len(box) != 4 or box[2] <= 0 or box[3] <= 0):
                raise ValueError("match_frame must return a positive-size rectangle or None")
            result = MatchResult(_FrameDetail(box), self.click_area)
        else:
            reco_type = recognition_type(locator)
            type_name = getattr(reco_type, "name", str(reco_type))
            if (self.template_root is not None and isinstance(locator, JTemplateMatch)
                    and template_absent(locator, image, self.template_root)):
                result = MatchResult(_FrameDetail(None), self.click_area)
            else:
                result = self._native_match(locator, image, reco_type, type_name, started)
        if label is None:
            label = name if name is not None else getattr(locator, "custom_recognition", type_name)
        recognition_logger.debug(
            "recognition type=%s name=%s locator=%r hit=%s box=%s elapsed_ms=%.1f",
            type_name, name, locator, result.hit, result.box, (time.perf_counter() - started) * 1000,
        )
        if self.debug is not None:
            result.debug_path = self.debug._match(image, locator, result, label)
        return result

    def _native_match(
        self, locator: Locator, image: numpy.ndarray, reco_type: Any, type_name: str, started: float,
    ) -> MatchResult:
        job = self.tasker.post_recognition(reco_type, locator, image).wait()
        if not job.succeeded:
            elapsed_ms = (time.perf_counter() - started) * 1000
            recognition_logger.error(
                "recognition failed type=%s locator=%r elapsed_ms=%.1f",
                type_name,
                locator,
                elapsed_ms,
            )
            raise MaaRuntimeError(f"MaaFramework recognition failed: {locator!r}")

        task_detail = job.get()
        if task_detail is None:
            recognition_logger.error(
                "recognition returned no task detail type=%s locator=%r",
                type_name,
                locator,
            )
            raise MaaRuntimeError("MaaFramework recognition returned no task detail")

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
            raise MaaRuntimeError("MaaFramework recognition returned no recognition detail")

        return MatchResult(recognition, self.click_area)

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

    def _input_allowed(self) -> bool:
        gate = self.input_gate
        return True if gate is None else bool(gate())

    def _sleep_interruptible(self, seconds: float) -> bool:
        """Sleep up to ``seconds``; return False immediately if ``input_gate`` blocks."""
        if seconds <= 0:
            return self._input_allowed()
        if self.input_gate is None:
            time.sleep(seconds)
            return True
        deadline = time.monotonic() + seconds
        while True:
            if not self._input_allowed():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            time.sleep(min(remaining, 0.015))

    def idle_ms(self) -> float:
        """Milliseconds since the last input was sent, by anyone. Infinite before the first."""
        return float("inf") if self._last_input_end is None else (time.monotonic() - self._last_input_end) * 1000

    def _send_input(self, post, *args, error: str) -> bool:
        # The owner closes the gate under this same lock. Wait only after releasing it.
        with self.input_lock:
            if not self._input_allowed():
                return False
            job = post(*args)
        if not job.wait().succeeded:
            raise MaaRuntimeError(f"MaaFramework {error}")
        return True

    def click_key(self, key: int) -> bool:
        """Send a platform key code, using the same pacing as touch actions. False if gated."""
        if not self._wait_action_interval():
            return False
        if not self._send_input(self.controller.post_click_key, key, error=f"key press failed for key {key}"):
            return False
        self._last_input_end = time.monotonic()
        self._last_point = None
        return True

    def input_text(self, text: str) -> bool:
        """Type into the focused control without including its contents in logs. False if gated."""
        if not self._wait_action_interval():
            return False
        if not self._send_input(self.controller.post_input_text, text, error="text input failed"):
            return False
        self._last_input_end = time.monotonic()
        self._last_point = None
        return True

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
        """Press one exact point for the runtime default duration unless overridden. False if gated."""
        duration_ms = resolve_timing(
            self.interaction.click.duration if duration is None else duration,
            name="click duration",
        )
        controller_logger.debug("click point=%s duration_ms=%d", point, duration_ms)

        if not self._wait_action_interval(point):
            return False

        if not self._touch_down(point):
            return False
        try:
            self._sleep_interruptible(duration_ms / 1000)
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
        """Move through a point path using runtime defaults unless overridden.

        False if ``input_gate`` held it back, or let go of it before the end of the path.
        """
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

        if not self._wait_action_interval(resolved_path[0]):
            return False

        if not self._touch_down(resolved_path[0]):
            return False
        started_at = time.monotonic()
        step_duration = duration_ms / 1000 / (len(resolved_path) - 1)
        completed = True

        try:
            for index, point in enumerate(resolved_path[1:], 1):
                delay = started_at + step_duration * index - time.monotonic()
                if not self._sleep_interruptible(delay):
                    completed = False
                    break
                if not self._touch_move(point):
                    completed = False
                    break
        finally:
            self._touch_up()

        self._last_input_end = time.monotonic()
        self._last_point = resolved_path[-1]
        return completed

    def _wait_action_interval(self, next_point: Point | None = None) -> bool:
        if not self._input_allowed():
            return False
        if self._before_input is not None:
            self._before_input()
        if self._last_input_end is None:
            return True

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
            return self._sleep_interruptible(remaining)
        return self._input_allowed()

    @staticmethod
    def _sleep(milliseconds: int) -> None:
        if milliseconds > 0:
            time.sleep(milliseconds / 1000)

    def _touch_down(self, point: Point) -> bool:
        return self._send_input(self.controller.post_touch_down, *point, error=f"touch down failed at {point}")

    def _touch_move(self, point: Point) -> bool:
        return self._send_input(self.controller.post_touch_move, *point, error=f"touch move failed at {point}")

    def _touch_up(self) -> None:
        job = self.controller.post_touch_up().wait()
        if not job.succeeded:
            controller_logger.error("touch up failed")
            raise MaaRuntimeError("MaaFramework touch up failed")

    def stop(self) -> None:
        if self._closed:
            return
        if not getattr(self.tasker, "running", False):
            return
        logger.info("tasker stop requested")
        job = self.tasker.post_stop().wait()
        if not job.succeeded:
            logger.error("tasker stop failed")
            raise MaaRuntimeError("MaaFramework tasker stop failed")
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
