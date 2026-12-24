"""Optional local color and fast single-hit template matching on a BGR frame."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from math import sqrt
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from .geometry import Point, Rect

if TYPE_CHECKING:
    from maa.pipeline import JTemplateMatch

    from .tick import Tick


# A page change or a fade alters 50 to 100 % of the screen between two snapshots, an animated page
# at rest rarely more than a quarter.
STILL_AREA = 1 / 3


def changed_area(before: np.ndarray, image: np.ndarray, levels: float = 2) -> float:
    """The share of a 16×9 grid whose mean colour differs by more than ``levels`` between two frames."""
    if before.shape != image.shape or image.shape[0] < 72 or image.shape[1] < 128:
        return float(before.shape != image.shape or not np.array_equal(before, image))
    height, width = image.shape[0] // 72 * 8, image.shape[1] // 128 * 8
    grids = (
        frame[:height * 9:8, :width * 16:8].reshape(9, height // 8, 16, width // 8, -1).mean((1, 3), np.float32)
        for frame in (before, image)
    )
    return float((np.abs(next(grids) - next(grids)).max(axis=-1) > levels).mean())


@dataclass(frozen=True, slots=True)
class PixelPattern:
    """Match a small set of relative RGB samples in one existing BGR frame."""

    region: Rect
    samples: tuple[tuple[int, int, int], ...]
    tolerance: int

    _bounds: Rect = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if len(self.region) != 4 or any(type(v) is not int for v in self.region) or min(self.region[2:]) <= 0:
            raise ValueError("region must be an integer rectangle of positive size")
        if type(self.tolerance) is not int or not 0 <= self.tolerance <= 255:
            raise ValueError("tolerance must be an integer between 0 and 255")
        if not self.samples or any(
            len(sample) != 3 or any(type(v) is not int for v in sample) or not 0 <= sample[2] <= 0xFFFFFF
            for sample in self.samples
        ):
            raise ValueError("samples must contain (dx, dy, 0xRRGGBB) integer triples")
        xs, ys, _ = zip(*self.samples)
        left, top = min(xs), min(ys)
        object.__setattr__(self, "_bounds", (left, top, max(xs) - left + 1, max(ys) - top + 1))

    @property
    def roi(self) -> Rect:
        return self.region

    def match_frame(self, image: np.ndarray) -> Rect | None:
        point = self.find(image)
        if point is None:
            return None
        dx, dy, width, height = self._bounds
        return point[0] + dx, point[1] + dy, width, height

    def locate(self, tick: Tick) -> Point | None:
        """Return the matched anchor, accounting for negative sample offsets."""
        hit = tick.match(self)
        if not hit or hit.box is None:
            return None
        return hit.box[0] - self._bounds[0], hit.box[1] - self._bounds[1]

    def find(self, image: np.ndarray) -> Point | None:
        """Search a raw frame outside a task. Inside a task use locate(tick) or tick.match()."""
        height, width = image.shape[:2]
        x, y, region_width, region_height = self.region
        dx, dy, w, h = self._bounds
        left, top = max(x, 0, -dx), max(y, 0, -dy)
        right = min(x + region_width, width, width - dx - w + 1)
        bottom = min(y + region_height, height, height - dy - h + 1)
        if right <= left or bottom <= top:
            return None

        dx, dy, rgb = self.samples[0]
        first = (rgb & 255, (rgb >> 8) & 255, (rgb >> 16) & 255)
        area = image[top + dy:bottom + dy, left + dx:right + dx]
        candidates = np.ones(area.shape[:2], dtype=bool)
        for channel, value in zip(area.transpose(2, 0, 1), first):
            candidates &= (channel >= max(0, value - self.tolerance)) & (
                channel <= min(255, value + self.tolerance)
            )
        rows, columns = np.nonzero(candidates)
        for dx, dy, rgb in self.samples[1:]:
            if not rows.size:
                return None
            expected_bgr = np.array(
                (rgb & 255, (rgb >> 8) & 255, (rgb >> 16) & 255), dtype=np.int16,
            )
            pixels = image[top + rows + dy, left + columns + dx]
            nearby = np.all(np.abs(pixels - expected_bgr) <= self.tolerance, axis=1)
            rows, columns = rows[nearby], columns[nearby]
        return (left + int(columns[0]), top + int(rows[0])) if rows.size else None


def _cv2():
    try:
        import cv2
    except ImportError as exc:
        raise RuntimeError(
            "TemplatePresence requires opencv-python (or opencv-python-headless)"
        ) from exc
    return cv2


def _lightness(image: np.ndarray) -> np.ndarray:
    cv2 = _cv2()
    # Keep the projection linear. Rounding to 8 bits can hide low-contrast hits.
    return cv2.cvtColor(image.astype(np.float32), cv2.COLOR_BGR2GRAY)


@lru_cache(maxsize=1024)
def _load_template(path_str: str, threshold: float):
    cv2 = _cv2()
    raw = Path(path_str).read_bytes()
    pixels = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
    if pixels is None:
        raise ValueError(f"Could not decode template image: {path_str}")
    gray = _lightness(pixels)
    # Bound BGR normalized correlation before the much costlier color pass:
    # with p of centered template energy in the gray projection, Cauchy-Schwarz
    # gives color_score^2 <= (1 - p) + p * max(gray_score, 0)^2.
    axis_energy = 0.114**2 + 0.587**2 + 0.299**2
    total = float(pixels.var(axis=(0, 1)).sum())
    projected = float(gray.var()) / (axis_energy * total) if total else 0.0
    cutoff = sqrt(max(0.0, 1.0 - (1.0 - threshold**2) / projected)) if projected else 0.0
    return pixels, gray, cutoff - 0.02  # Margin for OpenCV floating-point error.


# MaaFramework scores a plain template match with the same OpenCV correlation. Anything this
# close to the threshold still goes there, so rounding never decides a match.
_NATIVE_MARGIN = 0.01


def template_absent(locator: JTemplateMatch, image: np.ndarray, root: Path) -> bool:
    """Whether a native template match would surely miss on this frame.

    False only means "ask MaaFramework": the element may be there, or the parameter uses
    something that is not reproduced here (a mask, another method, a relative region, a folder).
    """
    if locator.green_mask or locator.method != 5 or image.ndim != 3 or image.shape[2] != 3 or image.dtype != np.uint8:
        return False
    roi, templates, thresholds = locator.roi, locator.template, locator.threshold
    if isinstance(roi, (str, bool, int)) or len(roi) != 4 or any(locator.roi_offset):
        return False
    if isinstance(templates, str) or not templates or len(templates) != len(thresholds):
        return False
    frame_h, frame_w = image.shape[:2]
    x, y, width, height = roi if any(roi) else (0, 0, frame_w, frame_h)
    if min(x, y) < 0 or min(width, height) <= 0:
        return False
    area = image[y:y + height, x:x + width]
    try:
        for name, threshold in zip(templates, thresholds):
            floor = threshold - _NATIVE_MARGIN
            if floor <= 0:
                return False
            pixels, gray, cutoff = _load_template(str(root / name), floor)
            if area.shape[0] < gray.shape[0] or area.shape[1] < gray.shape[1]:
                return False
            if _best(area, pixels, gray, cutoff, floor) is not None:
                return False
    except (OSError, ValueError, RuntimeError):
        return False
    return True


def _best(area: np.ndarray, pixels: np.ndarray, gray: np.ndarray, cutoff: float, threshold: float) -> Point | None:
    """The best color match in ``area`` at or above ``threshold``."""
    cv2 = _cv2()
    h, w = gray.shape
    ox = oy = 0
    if cutoff > 0 and area.shape[0] * area.shape[1] >= 20_000:
        scores = cv2.matchTemplate(_lightness(area), gray, cv2.TM_CCOEFF_NORMED)
        ox, oy, cols, rows = cv2.boundingRect((scores >= cutoff).view(np.uint8))
        if not cols:
            return None
        area = area[oy:oy + rows + h - 1, ox:ox + cols + w - 1]
    _, best, _, (dx, dy) = cv2.minMaxLoc(cv2.matchTemplate(area, pixels, cv2.TM_CCOEFF_NORMED))
    return (ox + dx, oy + dy) if best >= threshold else None


@dataclass(frozen=True, slots=True)
class TemplatePresence:
    """Fast single-hit local BGR template matcher with gray-projection pre-filtering.

    Conforms to ``FrameMatcher`` so hits participate in ``Tick.match()`` caching, ``tick.active``,
    locator-bound cooldown resets, and ``Debug`` overlays. Keep multi-hit matching on MaaFramework.
    """

    template: tuple[str, ...]
    threshold: float
    roi: Rect = (0, 0, 1280, 720)
    root: Path | None = None

    def __post_init__(self) -> None:
        if isinstance(self.template, str):
            object.__setattr__(self, "template", (self.template,))
        if not self.template:
            raise ValueError("template must contain at least one path")
        if not 0.0 < self.threshold <= 1.0:
            raise ValueError("threshold must be in (0, 1]")
        if len(self.roi) != 4 or any(type(v) is not int for v in self.roi) or min(self.roi[2:]) <= 0:
            raise ValueError("roi must be an integer rectangle of positive size")
        if self.root is not None and not isinstance(self.root, Path):
            object.__setattr__(self, "root", Path(self.root))

    def _resolve_path(self, rel: str) -> str:
        path = Path(rel)
        if not path.is_absolute() and self.root is not None:
            path = self.root / path
        return str(path)

    def match_frame(self, image: np.ndarray) -> Rect | None:
        x, y, width, height = self.roi
        frame_h, frame_w = image.shape[:2]
        left = max(0, x)
        top = max(0, y)
        right = min(frame_w, x + width)
        bottom = min(frame_h, y + height)
        if right <= left or bottom <= top:
            return None
        base_area = image[top:bottom, left:right]
        for rel in self.template:
            pixels, gray, cutoff = _load_template(self._resolve_path(rel), self.threshold)
            h, w = gray.shape
            if base_area.shape[0] < h or base_area.shape[1] < w:
                continue
            if (point := _best(base_area, pixels, gray, cutoff, self.threshold)) is not None:
                return (left + point[0], top + point[1], w, h)
        return None
