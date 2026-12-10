from __future__ import annotations

from dataclasses import dataclass, field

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
