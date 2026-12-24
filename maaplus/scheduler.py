from __future__ import annotations

from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from heapq import heapify, heappop, heappush
from itertools import count
from pathlib import Path
from threading import Condition
from time import monotonic
from typing import Any

from .chain import ChainTimeoutError, TaskChain
from .debug import Debug
from .events import EventKind, EventListener, SchedulerEvent
from .guard import (
    Guard,
    GuardAbort,
    GuardAbortError,
    GuardIntercept,
    GuardLoopError,
    GuardResult,
)
from .interaction import InteractionConfig
from .log import current_instance, get_logger
from .routing import RoutedTaskHandler
from .runtime import Runtime
from .task import (
    ExecutionContext,
    ExecutionSummary,
    Task,
    TaskFailure,
    TaskResult,
    TaskStatus,
    TaskStep,
    TaskTimeoutError,
)
from .tick import Tick

logger = get_logger(__name__)


class _IdleWatch:
    """A scheduler wakeup with no active task."""


_IDLE_WATCH = _IdleWatch()


@dataclass(slots=True)
class _Schedule:
    """Internal trigger that turns a task into ready work."""

    task: Task
    deadline: float
    trigger: str
    interval: float | None = None
    attempt: int = 0


# ``watch_frozen()`` compares every 16th pixel; the mean difference that counts as a change.
_SAMPLE_STEP = 16
_SAMPLE_CHANGE = 4


class Scheduler:
    """Priority scheduler with explicit safe-point cooperative preemption."""

    __slots__ = (
        "runtime",
        "_condition",
        "_current",
        "_current_yielded",
        "_paused",
        "_pending",
        "_ready",
        "_running",
        "_scheduled",
        "_sequence",
        "_stop_requested",
        "_suspended",
        "_cancelled",
        "_executions",
        "_attempts",
        "_failures",
        "_statuses",
        "_summaries",
        "_recurring_intervals",
        "_guards",
        "_guard_streaks",
        "_guard_last_checked",
        "_guard_cooldowns",
        "_guards_engaged",
        "_frozen_timeout",
        "_frozen_exclude",
        "_idle_watch_interval",
        "_idle_error",
        "_idle_error_signature",
        "_forgotten",
        "_listeners",
        "_events",
        "_chains",
    )

    def __init__(
        self,
        runtime: Runtime,
        *,
        guards: Iterable[Guard] | None = None,
        on_event: EventListener | None = None,
    ) -> None:
        self.runtime = runtime
        self._condition = Condition()
        self._current: Task | None = None
        self._current_yielded = False
        self._paused = False
        self._pending: set[Task] = set()
        self._ready: list[tuple[int, int, Task]] = []
        self._running = False
        self._scheduled: list[tuple[float, int, _Schedule]] = []
        self._sequence = count()
        self._stop_requested = False
        self._suspended: list[Task] = []
        self._cancelled: set[Task] = set()
        self._executions: dict[Task, ExecutionContext] = {}
        self._attempts: dict[Task, int] = {}
        self._failures: dict[Task, TaskFailure] = {}
        self._statuses: dict[Task, TaskStatus] = {}
        self._summaries: dict[Task, ExecutionSummary] = {}
        self._recurring_intervals: dict[Task, int] = {}
        self._guards: list[Guard] = []
        self._guard_streaks: dict[Guard, int] = {}
        self._guard_last_checked: dict[Guard, float] = {}
        self._guard_cooldowns: dict[Guard, float] = {}
        # ``before_input`` guards whose latest evaluation consumed its frame.
        self._guards_engaged: set[Guard] = set()
        self._frozen_timeout: int | None = None
        self._frozen_exclude: frozenset[str] = frozenset()
        self._idle_watch_interval: int | None = None
        self._idle_error: Exception | None = None
        self._idle_error_signature: tuple[type[Exception], str] | None = None
        self._forgotten: set[Task] = set()
        self._listeners: list[EventListener] = []
        self._events: list[SchedulerEvent] = []
        # Only active chains own stages. Repeated visits use the same reservation.
        self._chains: dict[Task, TaskChain] = {}
        if on_event is not None:
            self.add_listener(on_event)
        for guard in guards or ():
            self.add_guard(guard)

    @classmethod
    def from_maa(
        cls,
        *,
        tasker: Any,
        controller: Any,
        resource: Any,
        bind: bool = True,
        interaction: InteractionConfig | None = None,
        debug: Debug | None = None,
        guards: Iterable[Guard] | None = None,
        on_event: EventListener | None = None,
        on_screencap_error: Callable[[Runtime, Exception], bool] | None = None,
        screencap_timeout: int | timedelta | None = None,
        on_frame: Callable[[Any], None] | None = None,
        input_gate: Callable[[], bool] | None = None,
        template_root: Path | None = None,
    ) -> Scheduler:
        if bind and not tasker.bind(resource, controller):
            raise RuntimeError("Failed to bind MaaFramework resource/controller to tasker")
        # ``inited`` is available in the official MaaFramework Python binding. Keep the
        # attribute check conditional so compatible light-weight bindings can omit it.
        if getattr(tasker, "inited", True) is False:
            raise RuntimeError("MaaFramework tasker is not initialized")
        return cls(
            Runtime(
                tasker=tasker,
                controller=controller,
                resource=resource,
                interaction=interaction,
                debug=debug,
                on_screencap_error=on_screencap_error,
                screencap_timeout=screencap_timeout,
                on_frame=on_frame,
                input_gate=input_gate,
                template_root=template_root,
            ),
            guards=guards,
            on_event=on_event,
        )

    def add_listener(self, callback: EventListener) -> EventListener:
        """Call ``callback`` with every ``SchedulerEvent`` from now on.

        Listeners run outside the scheduler lock, on the thread that produced the event, so
        they may read scheduler state. An exception raised by a listener is logged and dropped.
        """
        if not callable(callback):
            raise TypeError("event listener must be callable")
        with self._condition:
            if callback not in self._listeners:
                self._listeners.append(callback)
        return callback

    def remove_listener(self, callback: EventListener) -> bool:
        """Stop calling ``callback`` and return whether it was registered."""
        with self._condition:
            try:
                self._listeners.remove(callback)
            except ValueError:
                return False
        return True

    def _queue_event_locked(
        self, kind: EventKind, task: Task | None = None, **fields: Any,
    ) -> None:
        """Record an event while holding the lock; ``_dispatch_events()`` delivers it."""
        if not self._listeners:
            return
        if task is not None:
            fields.setdefault("task_name", task.name)
            fields.setdefault("priority", task.priority)
            if chain := self._chains.get(task):
                fields.setdefault("chain_name", chain.name)
                fields.setdefault("cycle", chain._completed_cycles + 1)
                fields.setdefault("stage_index", chain._index)
        self._events.append(
            SchedulerEvent(
                kind=kind, occurred_at=datetime.now(timezone.utc),
                instance=current_instance(), **fields,
            )
        )

    def _dispatch_events(self) -> None:
        """Deliver queued events. Must be called without holding the scheduler lock."""
        with self._condition:
            if not self._events:
                return
            events, self._events = self._events, []
            listeners = tuple(self._listeners)
        for event in events:
            for listener in listeners:
                try:
                    listener(event)
                except Exception:
                    logger.warning(
                        "event listener failed event=%s", event.kind.name, exc_info=True,
                    )

    def _emit(self, kind: EventKind, **fields: Any) -> None:
        with self._condition:
            self._queue_event_locked(kind, **fields)
        self._dispatch_events()

    @property
    def guards(self) -> tuple[Guard, ...]:
        """Return global guards in their execution order."""
        with self._condition:
            return tuple(self._guards)

    def add_guard(
        self,
        guard: Guard,
        *,
        tasks: Collection[str] | None = None,
        exclude_tasks: Collection[str] | None = None,
    ) -> Guard:
        """Register one global guard; higher priority guards run first.

        ``tasks`` or ``exclude_tasks`` replace the guard's own task scope, and the scoped guard
        that was registered is returned.
        """
        if not isinstance(guard, Guard):
            raise TypeError("guard must be a Guard instance")
        if tasks is not None or exclude_tasks is not None:
            guard = replace(guard, tasks=tasks, exclude_tasks=exclude_tasks)
        with self._condition:
            if any(existing.name == guard.name for existing in self._guards):
                raise ValueError(f"guard name already registered: {guard.name!r}")
            self._guards.append(guard)
            self._guards.sort(key=lambda item: -item.priority)
            self._guard_streaks[guard] = 0
            self._guard_last_checked.pop(guard, None)
            self._guard_cooldowns.pop(guard, None)
            self._condition.notify_all()
        return guard

    def remove_guard(self, guard: Guard) -> bool:
        """Remove a global guard and return whether it was registered."""
        with self._condition:
            try:
                self._guards.remove(guard)
            except ValueError:
                return False
            self._guard_streaks.pop(guard, None)
            self._guard_last_checked.pop(guard, None)
            self._guard_cooldowns.pop(guard, None)
            self._guards_engaged.discard(guard)
            self._condition.notify_all()
        return True

    def watch_idle(self, interval: int = 1_000) -> None:
        """Keep the scheduler alive and run guards while no task is active.

        This is intended for global UI conditions such as notification dialogs that may appear
        between tasks. The interval is in milliseconds and must be positive.
        """
        if isinstance(interval, bool) or not isinstance(interval, int) or interval <= 0:
            raise ValueError("idle watch interval must be a positive integer in milliseconds")
        with self._condition:
            self._idle_watch_interval = interval
            self._condition.notify_all()

    def watch_frozen(self, timeout: int | None, *, exclude_tasks: Collection[str] = ()) -> None:
        """Fail a task whose picture has not visibly changed for ``timeout`` milliseconds.

        ``stall_timeout`` bounds a task that recognizes nothing. This bounds one that keeps
        recognizing the same dead screen, such as a hung client. It shares the stall rules:
        ``wait()`` steps, navigation, holds and ``report_progress()`` restart the clock.
        ``exclude_tasks`` names tasks that may sit on a still page, such as a waiting room.
        ``None`` turns the check off.
        """
        if timeout is not None and (
            isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0
        ):
            raise ValueError("frozen timeout must be a positive integer in milliseconds or None")
        if isinstance(exclude_tasks, (str, bytes)):
            raise TypeError("exclude_tasks must be a collection of task names")
        with self._condition:
            self._frozen_timeout = timeout
            self._frozen_exclude = frozenset(exclude_tasks)

    @property
    def idle_error(self) -> Exception | None:
        """Most recent idle-watch failure, cleared by a successful idle pass."""
        with self._condition:
            return self._idle_error

    @property
    def running(self) -> bool:
        with self._condition:
            return self._running

    @property
    def paused(self) -> bool:
        with self._condition:
            return self._paused

    @property
    def current(self) -> Task | None:
        with self._condition:
            return self._current

    def failure(self, task: Task) -> TaskFailure | None:
        """Return the last terminal failure for ``task``, if any."""
        with self._condition:
            return self._failures.get(task)

    @property
    def failures(self) -> tuple[TaskFailure, ...]:
        """Return terminal task failures retained by this scheduler."""
        with self._condition:
            return tuple(self._failures.values())

    def status(self, task: Task) -> TaskStatus:
        """Return the current lifecycle state for ``task``."""
        with self._condition:
            return self._statuses.get(task, TaskStatus.PENDING)

    def last_execution(self, task: Task) -> ExecutionSummary | None:
        """Return the most recent terminal execution summary for ``task``."""
        with self._condition:
            return self._summaries.get(task)

    def _require_unreserved_locked(self, task: Task) -> None:
        if owner := self._chains.get(task):
            raise RuntimeError(f"Task {task.name!r} belongs to active chain {owner.name!r}")

    def _start_chain(self, chain: TaskChain, delay: int) -> None:
        with self._condition:
            for stage in chain.stages:
                task = stage.task
                self._require_unreserved_locked(task)
                if (self._task_active_locked(task) or task in self._recurring_intervals
                        or any(item[2].task is task for item in self._scheduled)):
                    raise RuntimeError(f"Chain stage {task.name!r} is already scheduled")
            chain._index = 0
            chain._completed_cycles = 0
            chain._spent_ms = 0
            chain._failure = None
            for stage in chain.stages:
                self._chains[stage.task] = chain
            self._queue_event_locked(EventKind.CHAIN_STARTED, chain.stages[0].task)
            self._enqueue_stage_locked(chain.stages[0].task, delay)
        self._dispatch_events()

    def _enqueue_stage_locked(self, task: Task, delay: int) -> None:
        self._statuses[task] = TaskStatus.PENDING
        self._failures.pop(task, None)
        if delay:
            self._add_schedule(task, monotonic() + delay / 1000, trigger="chain")
        else:
            self._request_task_locked(task)
        self._condition.notify_all()

    def _cancel_chain(self, chain: TaskChain) -> bool:
        with self._condition:
            stage = chain.current
            if stage is None or stage.task in self._cancelled:
                return False
            active = self._cancel_locked(stage.task)
        self._dispatch_events()
        return active

    def _finish_chain_locked(self, task: Task, status: TaskStatus, *, delay: int | None = None) -> None:
        chain = self._chains.get(task)
        if chain is None:
            return
        assert chain._index is not None
        if status is TaskStatus.DONE:
            final_stage = chain._index + 1 == len(chain.stages)
            if final_stage:
                self._queue_event_locked(EventKind.CHAIN_CYCLE_COMPLETED, task)
            if delay is not None:
                if final_stage:
                    chain._completed_cycles += 1
                chain._index = (chain._index + 1) % len(chain.stages)
                self._enqueue_stage_locked(chain.stages[chain._index].task, delay)
                return
            self._queue_event_locked(EventKind.CHAIN_COMPLETED, task)
            if final_stage:
                chain._completed_cycles += 1
        elif status is TaskStatus.FAILED:
            chain._failure = self._failures[task]
            self._queue_event_locked(EventKind.CHAIN_FAILED, task, error=chain._failure.error)
        else:
            self._queue_event_locked(EventKind.CHAIN_CANCELLED, task)
        chain._status = status
        chain._index = None
        for stage in chain.stages:
            self._chains.pop(stage.task, None)

    def submit(self, task: Task) -> Task:
        """Request an immediate execution of ``task``.

        A task already current, ready, or suspended is not duplicated. Repeated requests coalesce
        into at most one pending execution that is released after the active execution completes.
        """
        logger.info("task requested task=%s priority=%d trigger=submit", task.name, task.priority)
        with self._condition:
            self._require_unreserved_locked(task)
            self._statuses[task] = TaskStatus.PENDING
            self._request_task_locked(task)
            self._condition.notify_all()
        return task

    def cancel(self, task: Task) -> bool:
        """Cancel all queued and recurring executions of ``task``.

        If the task is currently inside a handler, that handler is allowed to finish its
        current tick and the execution is discarded before the next tick. This keeps
        cancellation cooperative and avoids interrupting a controller input half-way through.
        Returns ``True`` when the task had any active, queued, or scheduled work.
        """
        with self._condition:
            active = self._cancel_locked(task)
        self._dispatch_events()
        return active

    def _cancel_locked(self, task: Task) -> bool:
        active = self._current is task
        active = active or any(ready_task is task for _, _, ready_task in self._ready)
        active = active or any(suspended_task is task for suspended_task in self._suspended)
        active = active or task in self._pending
        active = active or any(schedule.task is task for _, _, schedule in self._scheduled)

        self._pending.discard(task)
        self._ready = [item for item in self._ready if item[2] is not task]
        heapify(self._ready)
        self._scheduled = [
            item for item in self._scheduled if item[2].task is not task
        ]
        heapify(self._scheduled)
        self._suspended = [
            suspended_task
            for suspended_task in self._suspended
            if suspended_task is not task
        ]

        if self._current is task:
            if self._running:
                self._cancelled.add(task)
            else:
                # A stopped scheduler keeps its current task so it can be resumed. Once
                # cancellation is requested outside the run loop, release that slot now.
                self._current = None
                self._current_yielded = False
                self._cancelled.discard(task)
        else:
            self._cancelled.discard(task)
        if self._current is not task:
            self._discard_execution_locked(task)
            self._attempts.pop(task, None)
        if active:
            self._statuses[task] = TaskStatus.CANCELLED
            logger.info("task canceled task=%s", task.name)
            if task not in self._cancelled:
                # A running handler reports its cancellation after its tick finishes.
                self._queue_event_locked(EventKind.TASK_CANCELLED, task)
                self._finish_chain_locked(task, TaskStatus.CANCELLED)
        self._recurring_intervals.pop(task, None)
        self._condition.notify_all()
        return active

    def forget(self, task: Task) -> bool:
        """Cancel ``task`` and drop every record this scheduler keeps about it.

        Use this when a task object will not be scheduled again, so the task and its handler can
        be garbage collected. A handler that is running finishes its current tick first.
        """
        with self._condition:
            active = self._cancel_locked(task)
            if self._current is task:
                # The run loop still owns this execution; it purges after the tick.
                self._forgotten.add(task)
            else:
                self._purge_locked(task)
        self._dispatch_events()
        return active

    def _purge_locked(self, task: Task) -> None:
        self._forgotten.discard(task)
        self._discard_execution_locked(task)
        for records in (
            self._statuses, self._failures, self._summaries, self._attempts,
            self._recurring_intervals,
        ):
            records.pop(task, None)

    def resume_task(self, task: Task) -> Task:
        """Clear a terminal failure and request a fresh execution.

        Recurring tasks resume their previous interval; one-shot tasks are submitted immediately.
        """
        with self._condition:
            self._require_unreserved_locked(task)
            self._failures.pop(task, None)
            self._statuses[task] = TaskStatus.PENDING
            self._attempts[task] = 0
            if not self._running and self._current is task:
                # Replace the stopped execution rather than coalescing an extra request
                # behind it. A later run must start exactly one fresh execution.
                self._current = None
                self._current_yielded = False
            self._discard_execution_locked(task)
            interval = self._recurring_intervals.get(task)
            if interval is not None:
                self._scheduled = [
                    item for item in self._scheduled
                    if not (item[2].task is task and item[2].interval is not None)
                ]
                heapify(self._scheduled)
                self._add_schedule(
                    task,
                    monotonic() + interval / 1000,
                    trigger="every",
                    interval=interval / 1000,
                )
            else:
                self._request_task_locked(task)
            self._condition.notify_all()
        return task

    def after(self, task: Task, *, delay: int) -> Task:
        """Request one execution after ``delay`` milliseconds."""
        if delay < 0:
            raise ValueError("delay must be >= 0")

        logger.info(
            "task scheduled task=%s priority=%d trigger=after delay_ms=%d",
            task.name,
            task.priority,
            delay,
        )
        with self._condition:
            self._require_unreserved_locked(task)
            self._statuses[task] = TaskStatus.PENDING
            self._add_schedule(task, monotonic() + delay / 1000, trigger="after")
        return task

    def at(self, task: Task, *, when: datetime) -> Task:
        """Request one execution at a wall-clock ``datetime``.

        Naive datetimes are interpreted in the process local timezone. A past datetime is due
        immediately. The wall-clock value is converted once to a monotonic deadline for waiting.
        """
        now = datetime.now(when.tzinfo) if when.tzinfo is not None else datetime.now()
        delay = max(0.0, (when - now).total_seconds())
        logger.info(
            "task scheduled task=%s priority=%d trigger=at when=%s",
            task.name,
            task.priority,
            when.isoformat(),
        )
        with self._condition:
            self._require_unreserved_locked(task)
            self._statuses[task] = TaskStatus.PENDING
            self._add_schedule(task, monotonic() + delay, trigger="at")
        return task

    def every(self, task: Task, *, interval: int) -> Task:
        """Request recurring executions every ``interval`` milliseconds.

        The first trigger happens after one interval. Recurrence follows the original monotonic
        timeline instead of ``now + interval`` so late execution does not cause schedule drift.
        Missed periods coalesce into one execution request.
        """
        if interval <= 0:
            raise ValueError("interval must be > 0")

        # One recurring trigger per task keeps repeated ``every()`` calls idempotent.
        with self._condition:
            self._require_unreserved_locked(task)
            self._scheduled = [
                item for item in self._scheduled
                if not (item[2].task is task and item[2].interval is not None)
            ]
            heapify(self._scheduled)

        logger.info(
            "task scheduled task=%s priority=%d trigger=every interval_ms=%d",
            task.name,
            task.priority,
            interval,
        )
        with self._condition:
            self._require_unreserved_locked(task)
            self._recurring_intervals[task] = interval
            self._statuses[task] = TaskStatus.PENDING
            seconds = interval / 1000
            self._add_schedule(task, monotonic() + seconds, trigger="every", interval=seconds)
        return task

    def tick(self, task: Task) -> TaskResult:
        """Capture one fresh screenshot and invoke one task handler.

        A ``TaskStep`` returned by the handler is reduced to its result; no delay is applied.
        """
        result = self._tick(task, ExecutionContext(task_name=task.name))
        return result.result if isinstance(result, TaskStep) else result

    def _discard_execution_locked(self, task: Task) -> None:
        self._executions.pop(task, None)

    def _tick(self, task: Task, execution: ExecutionContext) -> TaskResult | TaskStep:
        """Invoke one task handler with its current execution context."""
        tick_started = monotonic()
        self._check_timeout(task, execution)
        try:
            image = self.runtime.screenshot()
            with self._condition:
                # If pause or stop arrived during capture, drop this frame instead of
                # invoking guards or handlers with a misleading preemption signal.
                if self._paused or self._stop_requested:
                    return TaskResult.CONTINUE
                # Read after the capture so the handler sees the latest request, including
                # a schedule that came due while the screenshot was being taken.
                self._activate_due_locked()
                preemption_pending = (
                    bool(self._ready) and self._ready[0][2].priority > task.priority
                )

            def _report_progress(completed: int, total: int | None, message: str) -> None:
                execution.restart_stall()
                self._emit(
                    EventKind.TASK_PROGRESS,
                    task=task,
                    completed=completed,
                    total=total,
                    message=message,
                )

            tick = Tick(
                runtime=self.runtime,
                image=image,
                execution=execution,
                preemption_pending=preemption_pending,
                _on_progress=_report_progress,
            )
            guard_started = monotonic()
            result: TaskResult | TaskStep | None = None
            try:
                decision = self._run_guards(task.name, tick, execution)
                self._apply_hold(execution, decision, tick_started)
                if decision is GuardResult.IGNORE:
                    # Only what the handler itself does counts as its progress.
                    tick._mark_active(False)
                    handler_started = monotonic()
                    result = task.handler(tick)
            except GuardIntercept as intercepted:
                decision = intercepted.decision
                self._apply_hold(execution, decision, tick_started)
            finally:
                if getattr(self.runtime, "_before_input", None) is not None:
                    self.runtime._before_input = None
            if decision is not GuardResult.IGNORE:
                self._check_timeout(task, execution)
                guard_elapsed_ms = (monotonic() - guard_started) * 1000
                tick_elapsed_ms = (monotonic() - tick_started) * 1000
                logger.debug(
                    "global guard handled task=%s guard_ms=%.1f tick_ms=%.1f",
                    task.name,
                    guard_elapsed_ms,
                    tick_elapsed_ms,
                )
                # The guard may have changed the screen. Do not run a handler
                # against the stale image; the next tick gets a fresh one. Whatever the
                # handler was stalled on is no longer what is on screen either.
                execution.stall_since_ms = None
                if decision is GuardResult.HOLD:
                    execution.restart_stall()
                else:
                    self._check_frozen(task, tick, execution)
                if decision is GuardResult.HOLD and execution._hold_interval:
                    return TaskResult.CONTINUE.after(execution._hold_interval)
                return TaskResult.CONTINUE
        except Exception:
            logger.exception("task tick failed task=%s", task.name)
            raise

        self._check_timeout(task, execution)

        handler_elapsed_ms = (monotonic() - handler_started) * 1000
        tick_elapsed_ms = (monotonic() - tick_started) * 1000

        if not isinstance(result, (TaskResult, TaskStep)):
            logger.error(
                "invalid task result task=%s result_type=%s",
                task.name,
                type(result).__name__,
            )
            raise TypeError(
                f"Task {task.name!r} handler must return TaskResult or TaskStep, "
                f"got {type(result).__name__}"
            )

        self._check_stall(task, tick, execution, result)

        logger.debug(
            "handler result task=%s result=%s next_delay_ms=%s handler_ms=%.1f tick_ms=%.1f",
            task.name,
            (result.result if isinstance(result, TaskStep) else result).name,
            result.delay_ms if isinstance(result, TaskStep) else "default",
            handler_elapsed_ms,
            tick_elapsed_ms,
        )
        return result

    def _apply_hold(self, execution: ExecutionContext, decision: GuardResult, since: float) -> None:
        with self._condition:
            if decision is GuardResult.HOLD:
                # Include capture and guard work, even on the first held frame.
                execution._guard_held = True
                execution.suspend_timeout(since)
            elif execution._guard_held:
                execution._guard_held = False
                if not self._paused and not self._stop_requested:
                    execution.resume_timeout(monotonic())

    def _run_guards(
        self,
        task_name: str | None,
        tick: Tick,
        execution: ExecutionContext,
    ) -> GuardResult:
        """Run the guards in scope for ``task_name`` (``None`` during idle watch) by priority.

        Return the first decision that consumes the frame.
        """
        with self._condition:
            guards = tuple(guard for guard in self._guards if guard.applies_to(task_name))
        if not guards:
            return GuardResult.IGNORE

        checked: list[Guard] = []
        skipped: list[Guard] = []

        def before_input() -> None:
            # Guards may click while settling the frame, so uninstall the hook first.
            self.runtime._before_input = None
            for guard in skipped:
                with self._condition:
                    self._guard_last_checked[guard] = monotonic()
                decision = self._evaluate_guard(task_name, guard, guards, tick, execution)
                if decision is not GuardResult.IGNORE:
                    raise GuardIntercept(decision)

        now = monotonic()
        for guard in guards:
            with self._condition:
                last_checked = self._guard_last_checked.get(guard)
                cooldown_until = self._guard_cooldowns.get(guard, 0.0)
                if cooldown_until > now:
                    continue
                if (
                    last_checked is not None and now - last_checked < guard.cadence / 1000
                    and guard not in self._guards_engaged
                ):
                    if guard.before_input:
                        skipped.append(guard)
                        self.runtime._before_input = before_input
                    continue
                self._guard_last_checked[guard] = now
            checked.append(guard)
            decision = self._evaluate_guard(task_name, guard, guards, tick, execution)
            if decision is not GuardResult.IGNORE:
                return decision

        with self._condition:
            for guard in checked:
                self._guard_streaks[guard] = 0
        return GuardResult.IGNORE

    def _evaluate_guard(
        self,
        task_name: str | None,
        guard: Guard,
        guards: tuple[Guard, ...],
        tick: Tick,
        execution: ExecutionContext,
    ) -> GuardResult:
        """Run one guard on this screenshot and apply the consequences of its decision."""
        raw_decision = guard.handler(tick)
        if isinstance(raw_decision, GuardAbort):
            raise self._guard_abort(
                task_name, guard, reason=raw_decision.reason, data=raw_decision.data,
            )
        if raw_decision is None or raw_decision is False:
            decision = GuardResult.IGNORE
        elif raw_decision is True:
            decision = GuardResult.HANDLED
        else:
            decision = raw_decision
        if not isinstance(decision, GuardResult):
            raise TypeError(
                f"Guard {guard.name!r} handler must return GuardResult, GuardAbort, bool, or None; "
                f"got {type(raw_decision).__name__}"
            )

        if decision is GuardResult.IGNORE:
            with self._condition:
                self._guards_engaged.discard(guard)
            return decision
        if decision is GuardResult.ABORT:
            raise self._guard_abort(task_name, guard)

        with self._condition:
            if guard.before_input:
                self._guards_engaged.add(guard)
            attempts = self._guard_streaks.get(guard, 0) + 1
            self._guard_streaks[guard] = attempts
            for other in guards:
                if other is not guard:
                    self._guard_streaks[other] = 0
        if guard.max_consecutive is not None and attempts > guard.max_consecutive:
            with self._condition:
                self._guard_streaks[guard] = 0
            raise GuardLoopError(guard.name, attempts)

        execution._hold_interval = guard.hold_interval
        if decision is GuardResult.INVALIDATE:
            execution.invalidate_route()
        if guard.cooldown:
            with self._condition:
                self._guard_cooldowns[guard] = monotonic() + guard.cooldown / 1000
        self._emit(
            EventKind.GUARD_HELD if decision is GuardResult.HOLD else EventKind.GUARD_HANDLED,
            task_name=task_name,
            guard_name=guard.name,
        )
        return decision

    def _guard_abort(
        self, task_name: str | None, guard: Guard, *, reason: str = "", data: Any = None,
    ) -> GuardAbortError:
        error = GuardAbortError(guard.name, reason=reason, data=data)
        self._emit(
            EventKind.GUARD_ABORTED, task_name=task_name, guard_name=guard.name,
            reason=reason, error=error,
        )
        return error

    def _check_frozen(self, task: Task, tick: Tick, execution: ExecutionContext) -> None:
        """Fail a task whose sampled picture stays the same for the ``watch_frozen()`` limit."""
        limit = self._frozen_timeout
        if limit is None or task.name in self._frozen_exclude or getattr(tick.image, "ndim", 0) != 3:
            return
        now_ms = execution.elapsed_ms(monotonic())
        sample = tick.image[::_SAMPLE_STEP, ::_SAMPLE_STEP].astype("int16")
        if execution._still_picture is not None:
            still, since_ms = execution._still_picture
            if still.shape == sample.shape and abs(sample - still).mean() < _SAMPLE_CHANGE:
                if now_ms - since_ms >= limit:
                    raise TaskTimeoutError(
                        f"Task {task.name!r} picture has not changed for {now_ms - since_ms:.1f} ms "
                        f"(watch_frozen {limit} ms)"
                    )
                return
        execution._still_picture = (sample, now_ms)

    def _check_stall(
        self, task: Task, tick: Tick, execution: ExecutionContext, result: TaskResult | TaskStep,
    ) -> None:
        """Fail a task that made no progress for ``stall_timeout``, or whose picture froze."""
        outcome = result.result if isinstance(result, TaskStep) else result
        if outcome is TaskResult.DONE:
            return
        # Restoring the route is bounded by the navigation timeout instead.
        navigating = isinstance(task.handler, RoutedTaskHandler) and not execution.route_ready
        if navigating or (isinstance(result, TaskStep) and result.waiting):
            execution.restart_stall()
            return
        self._check_frozen(task, tick, execution)
        if task.stall_timeout is None:
            return
        if tick.active and not (isinstance(result, TaskStep) and result.stalled):
            execution.stall_since_ms = None
            return
        now_ms = execution.elapsed_ms(monotonic())
        if execution.stall_since_ms is None:
            execution.stall_since_ms = now_ms
            return
        stalled_ms = now_ms - execution.stall_since_ms
        if stalled_ms > task.stall_timeout:
            raise TaskTimeoutError(
                f"Task {task.name!r} made no progress for "
                f"{stalled_ms:.1f} ms (stall_timeout {task.stall_timeout} ms)"
            )

    def _check_timeout(self, task: Task, execution: ExecutionContext) -> None:
        elapsed_ms = execution.elapsed_ms(monotonic())
        chain = self._chains.get(task)
        if chain is not None and chain.timeout is not None and chain._spent_ms + elapsed_ms >= chain.timeout:
            raise ChainTimeoutError(f"Chain {chain.name!r} exceeded timeout {chain.timeout} ms at {task.name!r}")
        if task.timeout is not None and elapsed_ms > task.timeout:
            raise TaskTimeoutError(
                f"Task {task.name!r} exceeded timeout {task.timeout} ms "
                f"after {elapsed_ms:.1f} ms"
            )

    def run(
        self, *, interval: int = 0, on_started: Callable[[], None] | None = None,
        max_duration: int | None = None,
    ) -> None:
        """Run scheduled work until no work remains or ``stop()`` is called.

        ``interval`` is the default delay in milliseconds between consecutive invocations of the
        same task. A handler replaces it for one tick by returning ``CONTINUE.after(...)`` or
        ``YIELD.after(...)``, which may be shorter or longer than ``interval``. A newly selected
        or preempting task runs immediately. A higher-priority ready task may preempt the current
        task only after that handler explicitly returns ``TaskResult.YIELD``.

        A scheduler containing recurring ``every()`` work remains alive until ``stop()`` is called
        or ``max_duration`` elapses. This optional wall-time limit includes pauses, caps scheduler
        waits, and preserves unfinished executions just like ``stop()``. Zero stops before a tick.
        ``on_started`` runs after lifecycle initialization and before the first tick, allowing an
        owner to apply a pending pause or stop without racing that initialization.
        """
        if interval < 0:
            raise ValueError("interval must be >= 0")
        if max_duration is not None and (
            isinstance(max_duration, bool) or not isinstance(max_duration, int) or max_duration < 0
        ):
            raise ValueError("max_duration must be a non-negative integer in milliseconds")
        deadline = None if max_duration is None else monotonic() + max_duration / 1000

        with self._condition:
            if self._running:
                raise RuntimeError("Scheduler is already running")
            self._running = True
            self._paused = False
            self._stop_requested = False

        logger.info("scheduler started interval_ms=%d", interval)

        try:
            if on_started is not None:
                on_started()
            delay = 0
            while True:
                task = self._wait_for_task(delay, deadline)
                self._dispatch_events()
                if isinstance(task, _IdleWatch):
                    self._run_idle_watch()
                    delay = 0
                    continue
                if task is None:
                    if deadline is not None and monotonic() >= deadline:
                        self.stop()
                    break

                with self._condition:
                    execution = self._executions.setdefault(
                        task,
                        ExecutionContext(
                            task_name=task.name,
                            attempt=self._attempts.pop(task, 0),
                        ),
                    )
                    if task in self._cancelled:
                        self._finish_cancelled_locked(task, execution, error=None)
                        delay = 0
                        continue
                    if self._paused:
                        execution.suspend_timeout(monotonic())
                    elif not execution._guard_held:
                        execution.resume_timeout(monotonic())
                    self._statuses[task] = TaskStatus.RUNNING

                step_delay: int | None = None
                next_stage_delay: int | None = None
                advancing = False
                try:
                    result = self._tick(task, execution)
                    if isinstance(result, TaskStep):
                        step_delay, result = result.delay_ms, result.result
                    if result is TaskResult.DONE:
                        with self._condition:
                            chain = self._chains.get(task) if task not in self._cancelled else None
                        if chain is not None:
                            advancing = True
                            next_stage_delay = chain._next_delay()
                            self._check_timeout(task, execution)
                except Exception as exc:
                    with self._condition:
                        if task in self._cancelled:
                            # Cancellation wins over the failure: no retry, no retained failure.
                            logger.info("task canceled after failed tick task=%s", task.name)
                            self._finish_cancelled_locked(task, execution, error=exc)
                            terminal = False
                        else:
                            terminal = self._handle_failure_locked(task, execution, exc, advancing=advancing)
                        self._condition.notify_all()
                    self._dispatch_events()
                    if terminal:
                        self._flush_debug(task)
                    delay = 0
                    continue

                with self._condition:
                    cancelled = task in self._cancelled
                    if cancelled:
                        self._cancelled.discard(task)
                        if self._current is task:
                            logger.info("task canceled after tick task=%s", task.name)
                            self._finish_cancelled_locked(task, execution, error=None)
                            delay = 0
                    elif self._current is task and result is TaskResult.DONE:
                        logger.info("task completed task=%s", task.name)
                        self._queue_event_locked(EventKind.TASK_COMPLETED, task)
                        self._current = None
                        self._current_yielded = False
                        self._discard_execution_locked(task)
                        self._statuses[task] = TaskStatus.DONE
                        self._record_summary_locked(
                            task,
                            execution,
                            status=TaskStatus.DONE,
                            result=result,
                            error=None,
                        )
                        self._release_pending_locked(task)
                        if any(item[2].task is task for item in self._scheduled) or self._task_active_locked(task):
                            self._statuses[task] = TaskStatus.PENDING
                        if chain := self._chains.get(task):
                            chain._spent_ms += execution.elapsed_ms(monotonic())
                            self._finish_chain_locked(task, TaskStatus.DONE, delay=next_stage_delay)
                        delay = 0
                    elif self._current is task:
                        self._statuses[task] = (
                            TaskStatus.PAUSED if self._stop_requested or self._paused
                            else TaskStatus.RUNNING
                        )
                        self._current_yielded = result is TaskResult.YIELD
                        if self._current_yielded:
                            logger.debug("task yielded task=%s", task.name)
                        delay = interval if step_delay is None else step_delay
                    self._condition.notify_all()
                self._dispatch_events()
        finally:
            with self._condition:
                self._running = False
                if self._current in self._cancelled:
                    cancelled_task = self._current
                    assert cancelled_task is not None
                    execution = self._executions.get(cancelled_task) or ExecutionContext(cancelled_task.name)
                    self._finish_cancelled_locked(cancelled_task, execution, error=None)
                self._paused = False
                self._stop_requested = False
                self._condition.notify_all()
            self._dispatch_events()
            logger.info("scheduler stopped")

    def pause(self, *, invalidate_route: bool = False) -> None:
        """Pause before the next task handler invocation without interrupting the current one.

        Set ``invalidate_route=True`` when pausing for manual takeover so resuming re-navigates.
        """
        task: Task | None = None
        with self._condition:
            if not self._running or self._paused:
                return
            self._paused = True
            task = self._current
            if task is not None:
                execution = self._executions.get(task)
                if execution is not None:
                    if invalidate_route:
                        execution.invalidate_route()
                    execution.suspend_timeout(monotonic())
                self._statuses[task] = TaskStatus.PAUSED
            if invalidate_route:
                for suspended in self._suspended:
                    execution = self._executions.get(suspended)
                    if execution is not None:
                        execution.invalidate_route()
            self._queue_event_locked(EventKind.SCHEDULER_PAUSED, task=task)
            self._condition.notify_all()
        self._dispatch_events()
        logger.info("scheduler paused")

    def resume(self) -> None:
        """Resume a paused scheduler loop."""
        task: Task | None = None
        with self._condition:
            if not self._running or not self._paused:
                return
            self._paused = False
            task = self._current
            if task is not None:
                execution = self._executions.get(task)
                if execution is not None:
                    execution.resume_timeout(monotonic())
                self._statuses[task] = TaskStatus.RUNNING
            self._queue_event_locked(EventKind.SCHEDULER_RESUMED, task=task)
            self._condition.notify_all()
        self._dispatch_events()
        logger.info("scheduler resumed")

    def stop(self) -> None:
        """Stop execution without discarding unfinished current or queued tasks."""
        with self._condition:
            was_running = self._running
            self._stop_requested = True
            self._paused = False
            if self._current is not None:
                execution = self._executions.get(self._current)
                if execution is not None:
                    execution.invalidate_route()
                    execution.suspend_timeout(monotonic())
                self._statuses[self._current] = TaskStatus.PAUSED
            self._condition.notify_all()
        if was_running:
            logger.info("scheduler stop requested")
        self.runtime.stop()

    def _add_schedule(
        self,
        task: Task,
        deadline: float,
        *,
        trigger: str,
        interval: float | None = None,
        attempt: int = 0,
    ) -> None:
        schedule = _Schedule(
            task=task,
            deadline=deadline,
            trigger=trigger,
            interval=interval,
            attempt=attempt,
        )
        with self._condition:
            self._push_schedule_locked(schedule)
            self._condition.notify_all()

    def _wait_for_task(self, interval: int, deadline: float | None = None) -> Task | _IdleWatch | None:
        delay = interval / 1000
        interval_deadline: float | None = None

        with self._condition:
            while True:
                if self._stop_requested or (deadline is not None and monotonic() >= deadline):
                    return None

                while self._paused and not self._stop_requested:
                    remaining = None if deadline is None else deadline - monotonic()
                    if remaining is not None and remaining <= 0:
                        return None
                    self._condition.wait(remaining)
                    interval_deadline = None

                if self._stop_requested or (deadline is not None and monotonic() >= deadline):
                    return None

                self._activate_due_locked()
                switched = self._select_or_preempt_locked()

                if self._current is None:
                    if not self._scheduled:
                        if self._idle_watch_interval is None:
                            return None
                        wait_for = self._idle_watch_interval / 1000
                    else:
                        wait_for = max(0.0, self._scheduled[0][0] - monotonic())
                        if self._idle_watch_interval is not None:
                            wait_for = min(wait_for, self._idle_watch_interval / 1000)
                    if deadline is not None:
                        wait_for = min(wait_for, max(0.0, deadline - monotonic()))
                    woke = self._condition.wait(wait_for)
                    if deadline is not None and monotonic() >= deadline:
                        return None
                    if not woke and self._idle_watch_interval is not None:
                        next_deadline = self._scheduled[0][0] if self._scheduled else None
                        if next_deadline is None or next_deadline > monotonic():
                            return _IDLE_WATCH
                    continue

                if switched or delay <= 0:
                    return self._current

                if interval_deadline is None:
                    interval_deadline = monotonic() + delay

                now = monotonic()
                remaining = interval_deadline - now
                if remaining <= 0:
                    return self._current

                if self._scheduled:
                    until_scheduled = max(0.0, self._scheduled[0][0] - now)
                    remaining = min(remaining, until_scheduled)
                chain = self._chains.get(self._current)
                execution = self._executions.get(self._current)
                if chain and chain.timeout is not None and execution and not execution._guard_held:
                    budget_ms = chain.timeout - chain._spent_ms - execution.elapsed_ms(now)
                    if budget_ms <= 0:
                        return self._current
                    remaining = min(remaining, budget_ms / 1000)
                if deadline is not None:
                    remaining = min(remaining, max(0.0, deadline - now))

                self._condition.wait(remaining)

    def _run_idle_watch(self) -> None:
        try:
            if self.guards:
                execution = ExecutionContext(task_name="__maaplus_idle_watch__")
                tick = Tick(
                    runtime=self.runtime, image=self.runtime.screenshot(), execution=execution,
                )
                try:
                    self._run_guards(None, tick, execution)
                except GuardIntercept:
                    pass  # A higher-priority guard took this frame instead.
                finally:
                    if getattr(self.runtime, "_before_input", None) is not None:
                        self.runtime._before_input = None
        except Exception as exc:
            with self._condition:
                signature = (type(exc), str(exc))
                repeated = self._idle_error_signature == signature
                self._idle_error = exc
                self._idle_error_signature = signature
                # A failed pass breaks the consecutive-handling sequence.
                for guard in self._guard_streaks:
                    self._guard_streaks[guard] = 0
            if repeated:
                logger.debug("idle guard watch still failing: %s: %s", type(exc).__name__, exc)
            else:
                logger.exception("idle guard watch failed")
        else:
            with self._condition:
                self._idle_error = None
                self._idle_error_signature = None

    def _activate_due_locked(self) -> None:
        now = monotonic()
        while self._scheduled and self._scheduled[0][0] <= now:
            _, _, schedule = heappop(self._scheduled)
            logger.info(
                "task trigger due task=%s priority=%d trigger=%s",
                schedule.task.name,
                schedule.task.priority,
                schedule.trigger,
            )
            self._request_task_with_attempt_locked(schedule.task, attempt=schedule.attempt)

            if schedule.interval is not None:
                next_deadline = schedule.deadline + schedule.interval
                while next_deadline <= now:
                    next_deadline += schedule.interval
                schedule.deadline = next_deadline
                self._push_schedule_locked(schedule)

    def _select_or_preempt_locked(self) -> bool:
        if self._current is None:
            suspended = self._suspended[-1] if self._suspended else None
            self._current = self._pop_next_locked()
            self._current_yielded = False
            if self._current is None:
                return False

            if self._current is suspended:
                execution = self._executions.get(self._current)
                if execution is not None:
                    execution.invalidate_route()
                logger.info(
                    "task resumed task=%s priority=%d",
                    self._current.name,
                    self._current.priority,
                )
                self._queue_event_locked(EventKind.TASK_RESUMED, self._current)
            else:
                logger.info(
                    "task started task=%s priority=%d",
                    self._current.name,
                    self._current.priority,
                )
                self._queue_event_locked(EventKind.TASK_STARTED, self._current)
            return True

        if not self._current_yielded or not self._ready:
            return False

        candidate = self._ready[0][2]
        if candidate.priority <= self._current.priority:
            return False

        previous = self._current
        execution = self._executions.get(previous)
        if execution is not None:
            execution.invalidate_route()
            execution.suspend_timeout(monotonic())
        self._suspended.append(previous)
        self._statuses[previous] = TaskStatus.PAUSED
        self._current = self._pop_ready_locked()
        self._current_yielded = False
        logger.info(
            "task preempted task=%s priority=%d by=%s priority=%d",
            previous.name,
            previous.priority,
            self._current.name,
            self._current.priority,
        )
        logger.info(
            "task started task=%s priority=%d",
            self._current.name,
            self._current.priority,
        )
        self._queue_event_locked(EventKind.TASK_PREEMPTED, previous, by_task=self._current.name)
        self._queue_event_locked(EventKind.TASK_STARTED, self._current)
        return True

    def _pop_next_locked(self) -> Task | None:
        suspended = self._suspended[-1] if self._suspended else None
        ready = self._ready[0][2] if self._ready else None

        if suspended is None:
            return self._pop_ready_locked() if ready is not None else None
        if ready is None or suspended.priority >= ready.priority:
            return self._suspended.pop()
        return self._pop_ready_locked()

    def _request_task_locked(self, task: Task) -> None:
        self._request_task_with_attempt_locked(task, attempt=None)

    def _request_task_with_attempt_locked(self, task: Task, *, attempt: int | None) -> None:
        # An explicit submit after cancellation starts a fresh execution request.
        self._cancelled.discard(task)
        self._forgotten.discard(task)
        if attempt is None:
            self._attempts[task] = 0
            self._failures.pop(task, None)
        elif not self._task_active_locked(task):
            self._attempts[task] = attempt
            self._statuses[task] = TaskStatus.PENDING
        if self._task_active_locked(task):
            already_pending = task in self._pending
            self._pending.add(task)
            logger.debug(
                "task request coalesced task=%s pending_new=%s",
                task.name,
                not already_pending,
            )
            return
        self._push_ready_locked(task)
        logger.debug("task ready task=%s priority=%d", task.name, task.priority)

    def _handle_failure_locked(
        self,
        task: Task,
        execution: ExecutionContext,
        error: BaseException,
        *,
        advancing: bool = False,
    ) -> bool:
        """Record a failed tick; return whether the failure is terminal."""
        if self._current is task:
            self._current = None
            self._current_yielded = False
        self._discard_execution_locked(task)
        next_attempt = execution.attempt + 1
        # A guard verdict describes the global UI, so running the same task again cannot fix it.
        if chain := self._chains.get(task):
            chain._spent_ms += execution.elapsed_ms(monotonic())
        retryable = not advancing and not isinstance(error, (GuardAbortError, GuardLoopError, ChainTimeoutError))
        if retryable and next_attempt <= task.retries:
            self._attempts[task] = next_attempt
            self._statuses[task] = TaskStatus.PENDING
            self._add_schedule(
                task,
                monotonic() + task.retry_delay / 1000,
                trigger="retry",
                attempt=next_attempt,
            )
            logger.warning(
                "task failed; retry scheduled task=%s attempt=%d/%d error=%s",
                task.name,
                next_attempt,
                task.retries,
                error,
            )
            return False

        self._attempts.pop(task, None)
        self._failures[task] = TaskFailure(
            task_name=task.name,
            error=error,
            attempts=next_attempt,
            occurred_at=datetime.now(timezone.utc),
        )
        self._statuses[task] = TaskStatus.FAILED
        self._queue_event_locked(EventKind.TASK_FAILED, task, error=error)
        self._finish_chain_locked(task, TaskStatus.FAILED)
        self._record_summary_locked(
            task,
            execution,
            status=TaskStatus.FAILED,
            result=None,
            error=error,
        )
        logger.error(
            "task failed permanently task=%s attempts=%d error=%s",
            task.name,
            next_attempt,
            error,
        )
        if task in self._recurring_intervals and not task.continue_recurring:
            self._scheduled = [
                item for item in self._scheduled
                if item[2].task is not task or item[2].interval is None
            ]
            heapify(self._scheduled)
            # A request coalesced during the failed run would otherwise run it once more.
            self._pending.discard(task)
            logger.warning("recurring task paused after terminal failure task=%s", task.name)
        self._release_pending_locked(task)
        return True

    def _finish_cancelled_locked(
        self, task: Task, execution: ExecutionContext, *, error: BaseException | None,
    ) -> None:
        self._cancelled.discard(task)
        if self._current is task:
            self._current = None
            self._current_yielded = False
        self._discard_execution_locked(task)
        self._pending.discard(task)
        self._queue_event_locked(EventKind.TASK_CANCELLED, task, error=error)
        self._finish_chain_locked(task, TaskStatus.CANCELLED)
        if task in self._forgotten:
            self._purge_locked(task)
            return
        self._statuses[task] = TaskStatus.CANCELLED
        self._record_summary_locked(
            task, execution, status=TaskStatus.CANCELLED, result=None, error=error,
        )

    def _flush_debug(self, task: Task) -> None:
        """Write buffered recognition snapshots as evidence for a terminal failure."""
        debug = getattr(self.runtime, "debug", None)
        flush = getattr(debug, "flush", None)
        if not callable(flush):
            return
        try:
            paths = flush()
        except Exception:
            logger.warning("debug flush failed task=%s", task.name, exc_info=True)
            return
        if paths:
            logger.error(
                "failure snapshots task=%s count=%d dir=%s",
                task.name, len(paths), paths[-1].parent,
            )

    def _record_summary_locked(
        self,
        task: Task,
        execution: ExecutionContext,
        *,
        status: TaskStatus,
        result: TaskResult | None,
        error: BaseException | None,
    ) -> None:
        self._summaries[task] = ExecutionSummary(
            task_name=task.name,
            status=status,
            result=result,
            attempts=execution.attempt + 1,
            started_at=execution.started_at,
            finished_at=datetime.now(timezone.utc),
            error=error,
        )

    def _release_pending_locked(self, task: Task) -> None:
        if task not in self._pending:
            return
        self._pending.remove(task)
        self._push_ready_locked(task)
        logger.debug("pending task released task=%s", task.name)

    def _task_active_locked(self, task: Task) -> bool:
        if self._current is task:
            return True
        if any(ready_task is task for _, _, ready_task in self._ready):
            return True
        return any(suspended_task is task for suspended_task in self._suspended)

    def _push_ready_locked(self, task: Task) -> None:
        heappush(self._ready, (-task.priority, next(self._sequence), task))

    def _pop_ready_locked(self) -> Task:
        _, _, task = heappop(self._ready)
        return task

    def _push_schedule_locked(self, schedule: _Schedule) -> None:
        heappush(self._scheduled, (schedule.deadline, next(self._sequence), schedule))

    def __enter__(self) -> Scheduler:
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        self.stop()
