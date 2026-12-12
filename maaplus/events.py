"""Typed lifecycle events emitted by a scheduler to its listeners."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, auto
from typing import TypeAlias


class EventKind(Enum):
    TASK_STARTED = auto()
    TASK_RESUMED = auto()
    TASK_PREEMPTED = auto()
    TASK_COMPLETED = auto()
    TASK_FAILED = auto()
    TASK_CANCELLED = auto()
    GUARD_HANDLED = auto()
    GUARD_ABORTED = auto()
    CHAIN_STARTED = auto()
    CHAIN_CYCLE_COMPLETED = auto()
    CHAIN_COMPLETED = auto()
    CHAIN_FAILED = auto()
    CHAIN_CANCELLED = auto()


@dataclass(frozen=True, slots=True)
class SchedulerEvent:
    """One scheduler transition.

    ``TASK_FAILED`` is emitted for a terminal failure only, not for an attempt that will be
    retried. Guard events during idle watch have no ``task_name``.
    """

    kind: EventKind
    occurred_at: datetime
    task_name: str | None = None
    priority: int | None = None
    by_task: str | None = None      # TASK_PREEMPTED: the task that took over
    guard_name: str | None = None   # GUARD_*: the guard that decided
    reason: str = ""                # GUARD_ABORTED: GuardAbortError.reason
    error: BaseException | None = None
    instance: str | None = None     # current_instance() where the event was produced
    chain_name: str | None = None
    cycle: int | None = None        # one-based, on chain and stage lifecycle events
    stage_index: int | None = None  # zero-based, distinguishes repeated stage handles


EventListener: TypeAlias = Callable[[SchedulerEvent], None]
