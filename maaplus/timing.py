from __future__ import annotations

import inspect
import random as _random
from collections.abc import Callable
from datetime import timedelta
from functools import lru_cache
from math import isfinite, log2
from typing import TypeAlias, cast

# A strategy takes no argument, or one required positional argument: the movement distance in
# pixels of the action being timed (0 when the action has none, such as a click).
TimingResolver: TypeAlias = Callable[[], int] | Callable[[float], int]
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


def fitts(
    base_ms: int = 180, scale_ms: float = 95, *, min_ms: int = 150, max_ms: int = 900,
    jitter: float = 0.08,
) -> TimingResolver:
    """Return a distance-aware strategy: longer movements take longer, as in Fitts's law.

    The duration is ``base_ms + scale_ms * log2(1 + distance / 100)``, varied by up to
    ``jitter`` as a fraction, then limited to ``[min_ms, max_ms]``. It receives the swipe
    length from ``Runtime.swipe()``; where there is no distance it resolves from ``base_ms``.
    """
    base = _validate_milliseconds(base_ms, name="base_ms")
    minimum = _validate_milliseconds(min_ms, name="min_ms")
    maximum = _validate_milliseconds(max_ms, name="max_ms")
    if minimum > maximum:
        raise ValueError("min_ms must be <= max_ms")
    for label, amount in (("scale_ms", scale_ms), ("jitter", jitter)):
        if (
            isinstance(amount, bool) or not isinstance(amount, (int, float))
            or not isfinite(amount) or amount < 0
        ):
            raise ValueError(f"{label} must be a non-negative number")
    if jitter >= 1:
        raise ValueError("jitter must be < 1")

    def sample(distance: float) -> int:
        duration = base + scale_ms * log2(1 + max(0.0, distance) / 100)
        duration *= 1 + _random.uniform(-jitter, jitter)
        return min(max(round(duration), minimum), maximum)

    return sample


def _inspect_distance(strategy: Callable[..., int]) -> bool:
    try:
        parameters = inspect.signature(strategy).parameters.values()
    except (TypeError, ValueError):
        return False
    # Only a required positional parameter opts in, so zero-argument strategies that bind
    # their own defaults (``lambda low=40, high=80: ...``) keep working unchanged.
    return any(
        parameter.default is inspect.Parameter.empty
        and parameter.kind in (parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD)
        for parameter in parameters
    )


_inspect_distance_cached = lru_cache(maxsize=256)(_inspect_distance)


def _wants_distance(strategy: Callable[..., int]) -> bool:
    try:
        return _inspect_distance_cached(strategy)
    except TypeError:  # unhashable callable
        return _inspect_distance(strategy)


def resolve(
    value: Timing | timedelta, *, name: str = "timing", distance: float | None = None,
) -> int:
    """Resolve integer milliseconds, a ``timedelta``, or a timing strategy to milliseconds.

    A strategy is called once per resolution, so ``random(40, 80)`` samples a new value each time.
    A strategy with one required positional parameter receives ``distance`` (0 when the caller
    has none). The result is always a non-negative integer.
    """
    if isinstance(value, timedelta):
        return milliseconds(value, name=name)
    if not callable(value):
        return _validate_milliseconds(value, name=name)
    # _wants_distance inspects the signature to choose the correct call arity.
    strategy = cast(Callable[..., int], value)
    if _wants_distance(strategy):
        resolved = strategy(0.0 if distance is None else float(distance))
    else:
        resolved = strategy()
    return _validate_milliseconds(resolved, name=name)
