from __future__ import annotations

from dataclasses import dataclass, field

from . import path as _path, point as _point, timing as _timing
from .geometry import PathInterpolator, PointResolver
from .path import direct
from .point import center
from .timing import Timing


@dataclass(frozen=True, slots=True)
class ClickConfig:
    """Default physical behavior for click actions.

    Waiting for the UI to react belongs to the task handler: return ``CONTINUE.after(...)``.
    """

    resolver: PointResolver = center
    duration: Timing = 50


@dataclass(frozen=True, slots=True)
class SwipeConfig:
    """Default physical behavior for swipe actions."""

    duration: Timing = 300
    interpolation: PathInterpolator = direct


@dataclass(frozen=True, slots=True)
class InteractionConfig:
    """Runtime-level input behavior shared by all task handlers."""

    click: ClickConfig = field(default_factory=ClickConfig)
    swipe: SwipeConfig = field(default_factory=SwipeConfig)
    action_interval: Timing = 0

    @classmethod
    def human(cls) -> InteractionConfig:
        """Return a preset whose taps, swipes and pacing vary like a person's.

        Taps land around the center of the target, press durations and the gap between actions
        are sampled from bounded normal distributions, and swipes follow a slightly curved,
        eased path. Use ``dataclasses.replace()`` to adjust one part.
        """
        return cls(
            click=ClickConfig(
                resolver=_point.gaussian(sigma=0.22, padding=0.1),
                duration=_timing.gaussian(65, 18, min_ms=35, max_ms=130),
            ),
            swipe=SwipeConfig(
                duration=_timing.gaussian(360, 60, min_ms=220, max_ms=550),
                interpolation=_path.bezier(samples=24, curve=0.12, jitter=1.5),
            ),
            action_interval=_timing.gaussian(120, 35, min_ms=60, max_ms=240),
        )
