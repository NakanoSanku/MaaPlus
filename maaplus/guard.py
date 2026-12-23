from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any, TypeAlias

from .tick import Tick


class GuardResult(Enum):
    """Decision returned by one global guard for the current screenshot."""

    IGNORE = auto()
    HANDLED = auto()
    INVALIDATE = auto()
    ABORT = auto()
    HOLD = auto()

    @staticmethod
    def abort(reason: str = "", *, data: Any = None) -> GuardAbort:
        """Abort like ``ABORT``, carrying a reason and data to ``GuardAbortError``."""
        return GuardAbort(reason, data)


@dataclass(frozen=True, slots=True)
class GuardAbort:
    """An abort decision with a machine-readable reason and optional payload."""

    reason: str = ""
    data: Any = None

    def __post_init__(self) -> None:
        if not isinstance(self.reason, str):
            raise TypeError("abort reason must be a string")


class GuardAbortError(RuntimeError):
    """Raised when a guard reports a fatal global UI condition."""

    def __init__(self, guard_name: str, *, reason: str = "", data: Any = None) -> None:
        self.guard_name = guard_name
        self.reason = reason
        self.data = data
        message = f"guard {guard_name!r} requested task abort"
        super().__init__(f"{message}: {reason}" if reason else message)


class GuardLoopError(RuntimeError):
    """Raised when one guard keeps handling the same visible condition."""

    def __init__(self, guard_name: str, attempts: int) -> None:
        self.guard_name = guard_name
        self.attempts = attempts
        super().__init__(
            f"guard {guard_name!r} handled {attempts} consecutive ticks without clearing the condition"
        )


class GuardIntercept(Exception):
    """Unwind a tick whose input was dropped because a guard claimed the screenshot.

    Raised by the input call itself and consumed by the scheduler. Handlers must let it through.
    """

    def __init__(self, decision: GuardResult) -> None:
        self.decision = decision
        super().__init__(f"input dropped by a guard ({decision.name})")


GuardHandler: TypeAlias = Callable[[Tick], "GuardResult | GuardAbort | bool | None"]


def _task_names(value: Collection[str] | None, *, name: str) -> frozenset[str] | None:
    if value is None:
        return None
    # A bare string is a collection of characters, which is never what was meant.
    if isinstance(value, (str, bytes)) or not isinstance(value, Collection):
        raise TypeError(f"guard {name} must be a collection of task names")
    names = frozenset(value)
    if any(not isinstance(item, str) or not item.strip() for item in names):
        raise ValueError(f"guard {name} must contain non-empty task names")
    return names


@dataclass(frozen=True, slots=True, eq=False)
class Guard:
    """One ordered, application-wide check performed before a task handler.

    ``cadence`` limits how often the handler is evaluated and ``cooldown`` delays the next
    evaluation after a handled condition. Both values are milliseconds and default to zero.

    A guard that ``cadence`` skips has not seen the current screenshot, so the task could tap a
    control that a dialog just covered. ``before_input=True`` closes that gap: ``cadence`` then
    only thins out passive watching. The guard still runs on this screenshot right before the
    tick's first input, and a decision other than ``IGNORE`` drops that input and ends the tick.
    It also keeps running on every tick until it returns ``IGNORE``, so a ``HOLD`` cannot lapse.

    ``hold_interval`` is the delay before the next tick after this guard returns ``HOLD``, for
    waits that last minutes. Zero keeps the scheduler's own interval.

    ``tasks`` restricts the guard to ticks of the named tasks, and ``exclude_tasks`` skips it
    for the named tasks; give at most one. A guard restricted by ``tasks`` does not run during
    idle watch, where no task is running. An empty ``tasks`` matches no task, so the guard
    never runs; an empty ``exclude_tasks`` excludes nothing.
    """

    name: str
    handler: GuardHandler
    priority: int = 0
    max_consecutive: int | None = 3
    cadence: int = 0
    cooldown: int = 0
    tasks: Collection[str] | None = None
    exclude_tasks: Collection[str] | None = None
    before_input: bool = False
    hold_interval: int = 0

    def __post_init__(self) -> None:
        # An empty ``tasks`` stays empty and matches no task; it must never widen to "all".
        tasks = _task_names(self.tasks, name="tasks")
        # Excluding nothing is the same as having no exclusion.
        exclude_tasks = _task_names(self.exclude_tasks, name="exclude_tasks") or None
        if tasks is not None and exclude_tasks:
            raise ValueError("guard tasks and exclude_tasks cannot both be set")
        object.__setattr__(self, "tasks", tasks)
        object.__setattr__(self, "exclude_tasks", exclude_tasks)
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("guard name must be a non-empty string")
        if not isinstance(self.priority, int) or isinstance(self.priority, bool):
            raise TypeError("guard priority must be an integer")
        if not callable(self.handler):
            raise TypeError("guard handler must be callable")
        if self.max_consecutive is not None and (
            not isinstance(self.max_consecutive, int)
            or isinstance(self.max_consecutive, bool)
            or self.max_consecutive <= 0
        ):
            raise ValueError("guard max_consecutive must be a positive integer or None")
        if not isinstance(self.before_input, bool):
            raise TypeError("guard before_input must be a boolean")
        for field_name, value in (
            ("cadence", self.cadence), ("cooldown", self.cooldown), ("hold_interval", self.hold_interval),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"guard {field_name} must be a non-negative integer")

    def applies_to(self, task_name: str | None) -> bool:
        """Return whether this guard runs for ``task_name``; ``None`` means idle watch."""
        if self.tasks is not None:
            return task_name is not None and task_name in self.tasks
        return task_name is None or self.exclude_tasks is None or task_name not in self.exclude_tasks
