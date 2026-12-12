"""Sequential execution of registered tasks on their original scheduler."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import timedelta
from typing import TYPE_CHECKING

from .task import TaskFailedError, TaskFailure, TaskStatus, TaskTimeoutError
from .timing import milliseconds

if TYPE_CHECKING:
    from .app import TaskHandle
    from .scheduler import Scheduler


class ChainTimeoutError(TaskTimeoutError):
    """The aggregate execution budget of a chain has been exhausted."""


class TaskChain:
    """One reusable chain. Stage identity, priorities, guards and retries are preserved.

    Submit with submit() or after(). While active the chain reserves all its stages.
    Each visit, including repeated occurrences of the same stage, has fresh execution state.
    """

    def __init__(
        self, scheduler: Scheduler, name: str, stages: Iterable[TaskHandle], *,
        repeats: int = 1, between_cycles: int | timedelta | Callable[[int], int | timedelta] = 0,
        stop_after: Callable[[str], bool] | None = None, timeout: int | timedelta | None = None,
    ) -> None:
        self.scheduler = scheduler
        self.name = name
        self.stages = tuple(stages)
        if not isinstance(name, str) or not name.strip():
            raise ValueError("chain name must be a non-empty string")
        if not self.stages or any(stage.scheduler is not scheduler for stage in self.stages):
            raise ValueError("chain requires stages from the same scheduler")
        if type(repeats) is not int or repeats < 0:
            raise ValueError("repeats must be a non-negative integer")
        if stop_after is not None and not callable(stop_after):
            raise TypeError("stop_after must be callable")
        self.between_cycles: int | Callable[[int], int | timedelta]
        if isinstance(between_cycles, (int, timedelta)) or not callable(between_cycles):
            self.between_cycles = milliseconds(between_cycles, name="between_cycles")
        else:
            self.between_cycles = between_cycles
        self.repeats = repeats
        self.stop_after = stop_after
        self.timeout = None if timeout is None else milliseconds(timeout, name="timeout", positive=True)
        self._index: int | None = None
        self._status = TaskStatus.PENDING
        self._spent_ms = 0.0
        self._completed_cycles = 0
        self._failure: TaskFailure | None = None

    @property
    def current(self) -> TaskHandle | None:
        with self.scheduler._condition:
            return None if self._index is None else self.stages[self._index]

    @property
    def status(self) -> TaskStatus:
        with self.scheduler._condition:
            stage = self.current
            return self._status if stage is None else stage.status

    @property
    def completed_cycles(self) -> int:
        with self.scheduler._condition:
            return self._completed_cycles

    @property
    def failure(self) -> TaskFailure | None:
        with self.scheduler._condition:
            return self._failure

    def raise_for_failure(self) -> TaskChain:
        if failure := self.failure:
            raise TaskFailedError((failure,))
        return self

    def submit(self) -> TaskChain:
        return self.after(0)

    def after(self, delay: int | timedelta) -> TaskChain:
        self.scheduler._start_chain(self, milliseconds(delay, name="delay"))
        return self

    def cancel(self) -> bool:
        return self.scheduler._cancel_chain(self)

    def _next_delay(self) -> int | None:
        """Evaluate user callbacks outside the scheduler lock. None ends the chain."""
        assert self._index is not None
        if self.stop_after and self.stop_after(self.stages[self._index].task.name):
            return None
        if self._index + 1 < len(self.stages):
            return 0
        completed = self._completed_cycles + 1
        if self.repeats and completed >= self.repeats:
            return None
        delay = self.between_cycles
        if isinstance(delay, int):
            return delay
        return milliseconds(delay(completed), name="between_cycles")
