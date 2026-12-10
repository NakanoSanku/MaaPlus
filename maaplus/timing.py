from __future__ import annotations

import random as _random
from collections.abc import Callable
from datetime import timedelta
from typing import TypeAlias

TimingResolver: TypeAlias = Callable[[], int]
Timing: TypeAlias = int | TimingResolver


def milliseconds(
    value: int | timedelta, *, name: str = "duration", positive: bool = False,
) -> int:
    """Validate a duration and round to the nearest millisecond (ties up)."""
    if isinstance(value, bool) or not isinstance(value, (int, timedelta)):
        raise TypeError(f"{name} must be integer milliseconds or timedelta")
    if isinstance(value, timedelta):
        microseconds = (value.days * 86_400 + value.seconds) * 1_000_000 + value.microseconds
        if microseconds < 0:
            raise ValueError(f"{name} must be >= 0")
        value = (microseconds + 500) // 1000
    if value < 0 or (positive and value == 0):
        raise ValueError(f"{name} must be {'> 0' if positive else '>= 0'} milliseconds")
    return value


def _validate_milliseconds(value: int, *, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{name} must resolve to an integer number of milliseconds")
    if value < 0:
        raise ValueError(f"{name} must be >= 0")
    return value


def fixed(milliseconds: int) -> TimingResolver:
    """Return a timing strategy that always resolves to ``milliseconds``."""
    value = _validate_milliseconds(milliseconds, name="milliseconds")
    return lambda: value


def random(min_ms: int, max_ms: int) -> TimingResolver:
    """Return a timing strategy that samples an inclusive millisecond range per use."""
    minimum = _validate_milliseconds(min_ms, name="min_ms")
    maximum = _validate_milliseconds(max_ms, name="max_ms")
    if minimum > maximum:
        raise ValueError("min_ms must be <= max_ms")

    return lambda: _random.randint(minimum, maximum)


def gaussian(
    mean_ms: int, std_ms: int, *, min_ms: int = 0, max_ms: int | None = None,
) -> TimingResolver:
    """Return a timing strategy that samples around ``mean_ms`` within ``[min_ms, max_ms]``."""
    mean = _validate_milliseconds(mean_ms, name="mean_ms")
    deviation = _validate_milliseconds(std_ms, name="std_ms")
    minimum = _validate_milliseconds(min_ms, name="min_ms")
    maximum = None if max_ms is None else _validate_milliseconds(max_ms, name="max_ms")
    if minimum > mean:
        raise ValueError("min_ms must be <= mean_ms")
    if maximum is not None and mean > maximum:
        raise ValueError("mean_ms must be <= max_ms")
    if deviation == 0:
        return lambda: mean

    def sample() -> int:
        for _ in range(8):
            value = round(_random.gauss(mean, deviation))
            if value >= minimum and (maximum is None or value <= maximum):
                return value
        # Rejection keeps the tails from piling up on the limits; clamping is the rare fallback.
        value = max(value, minimum)
        return value if maximum is None else min(value, maximum)

    return sample


def resolve(value: Timing | timedelta, *, name: str = "timing") -> int:
    """Resolve integer milliseconds, a ``timedelta``, or a timing strategy to milliseconds.

    A strategy is called once per resolution, so ``random(40, 80)`` samples a new value each time.
    The result is always a non-negative integer.
    """
    if isinstance(value, timedelta):
        return milliseconds(value, name=name)
    resolved = value() if callable(value) else value
    return _validate_milliseconds(resolved, name=name)
