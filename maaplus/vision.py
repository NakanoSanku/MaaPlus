"""Optional relative color matching on a single BGR frame."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import numpy as np

from .geometry import Point, Rect

if TYPE_CHECKING:
    from .tick import Tick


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
