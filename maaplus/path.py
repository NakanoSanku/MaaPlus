from __future__ import annotations

import random as _random
from collections.abc import Callable, Sequence
from math import hypot, isfinite
from typing import TypeAlias

from .geometry import PathInterpolator, Point

_Easing: TypeAlias = Callable[[float], float]


def direct(points: Sequence[Point]) -> tuple[Point, ...]:
    """Keep the caller-supplied path unchanged."""
    return tuple(points)


def _validate_samples(samples: int) -> int:
    if not isinstance(samples, int) or isinstance(samples, bool):
        raise TypeError("samples must be an integer")
    if not 2 <= samples <= 1000:
        raise ValueError("samples must be between 2 and 1000")
    return samples


def _resample(points: Sequence[Point], samples: int, easing: _Easing) -> tuple[Point, ...]:
    path = tuple(points)
    if len(path) < 2:
        raise ValueError("path interpolation requires at least two points")

    segments: list[tuple[float, float, Point, Point]] = []
    distance = 0.0
    for start, end in zip(path, path[1:]):
        length = hypot(end[0] - start[0], end[1] - start[1])
        if length <= 0:
            continue
        segments.append((distance, distance + length, start, end))
        distance += length

    if distance <= 0:
        return (path[0], path[-1])

    resolved: list[Point] = []
    for index in range(samples):
        if index == 0:
            point = path[0]
        elif index == samples - 1:
            point = path[-1]
        else:
            progress = easing(index / (samples - 1))
            target = min(max(progress, 0.0), 1.0) * distance
            point = path[-1]
            for start_distance, end_distance, start, end in segments:
                if target <= end_distance:
                    ratio = (target - start_distance) / (end_distance - start_distance)
                    point = (
                        round(start[0] + (end[0] - start[0]) * ratio),
                        round(start[1] + (end[1] - start[1]) * ratio),
                    )
                    break

        if not resolved or resolved[-1] != point:
            resolved.append(point)

    if len(resolved) == 1:
        resolved.append(path[-1])
    elif resolved[-1] != path[-1]:
        resolved.append(path[-1])
    return tuple(resolved)


def _strategy(samples: int, easing: _Easing) -> PathInterpolator:
    sample_count = _validate_samples(samples)
    return lambda points: _resample(points, sample_count, easing)


def linear(samples: int = 20) -> PathInterpolator:
    """Resample a path using constant progress."""
    return _strategy(samples, lambda value: value)


def ease_in(samples: int = 20) -> PathInterpolator:
    """Resample a path that starts slowly and accelerates."""
    return _strategy(samples, lambda value: value * value)


def ease_out(samples: int = 20) -> PathInterpolator:
    """Resample a path that starts quickly and decelerates."""
    return _strategy(samples, lambda value: 1 - (1 - value) * (1 - value))


def ease_in_out(samples: int = 20) -> PathInterpolator:
    """Resample a path with smooth acceleration and deceleration."""
    return _strategy(samples, lambda value: value * value * (3 - 2 * value))


def _validate_amount(value: float, *, name: str) -> float:
    if (
        isinstance(value, bool) or not isinstance(value, (int, float))
        or not isfinite(value) or value < 0
    ):
        raise ValueError(f"{name} must be a non-negative number")
    return value


def _curved(points: Sequence[Point], curve: float) -> list[tuple[float, float]]:
    """Replace every segment with a randomly bowed quadratic Bezier, as a dense polyline."""
    dense: list[tuple[float, float]] = [(float(points[0][0]), float(points[0][1]))]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        length = hypot(x1 - x0, y1 - y0)
        if length <= 0:
            continue
        along = _random.uniform(0.3, 0.7)
        offset = _random.uniform(-curve, curve) * length
        # The control point sits beside the segment, displaced along its unit normal.
        control_x = x0 + (x1 - x0) * along - (y1 - y0) / length * offset
        control_y = y0 + (y1 - y0) * along + (x1 - x0) / length * offset
        for index in range(1, 17):
            t = index / 16
            a, b, c = (1 - t) * (1 - t), 2 * (1 - t) * t, t * t
            dense.append((a * x0 + b * control_x + c * x1, a * y0 + b * control_y + c * y1))
    return dense


def bezier(samples: int = 20, *, curve: float = 0.15, jitter: float = 0.0) -> PathInterpolator:
    """Resample a path as a slightly bowed, eased stroke, like a human swipe.

    Each segment bends sideways by up to ``curve`` times its length, chosen at random per swipe.
    Points are spaced with smooth acceleration and deceleration, and interior points wander by up
    to ``jitter`` pixels. The first and last points are always exactly the ones supplied.
    """
    sample_count = _validate_samples(samples)
    _validate_amount(curve, name="curve")
    _validate_amount(jitter, name="jitter")

    def interpolate(points: Sequence[Point]) -> tuple[Point, ...]:
        path = tuple(points)
        if len(path) < 2:
            raise ValueError("path interpolation requires at least two points")
        dense = _curved(path, curve)
        if len(dense) < 2:
            return (path[0], path[-1])

        # Cumulative arc length lets progress map to a position along the curve.
        lengths = [0.0]
        for (ax, ay), (bx, by) in zip(dense, dense[1:]):
            lengths.append(lengths[-1] + hypot(bx - ax, by - ay))
        total = lengths[-1]

        resolved: list[Point] = [path[0]]
        segment = 1
        for index in range(1, sample_count - 1):
            progress = index / (sample_count - 1)
            target = progress * progress * (3 - 2 * progress) * total
            while segment < len(lengths) - 1 and lengths[segment] < target:
                segment += 1
            span = lengths[segment] - lengths[segment - 1]
            ratio = (target - lengths[segment - 1]) / span if span > 0 else 0.0
            (ax, ay), (bx, by) = dense[segment - 1], dense[segment]
            point = (
                round(ax + (bx - ax) * ratio + _random.uniform(-jitter, jitter)),
                round(ay + (by - ay) * ratio + _random.uniform(-jitter, jitter)),
            )
            if resolved[-1] != point:
                resolved.append(point)
        if len(resolved) == 1 or resolved[-1] != path[-1]:
            resolved.append(path[-1])
        return tuple(resolved)

    return interpolate
