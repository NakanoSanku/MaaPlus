from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum, auto
from time import monotonic
from typing import Any, Generic, TypeAlias, TypeVar

from .tick import Tick
from .timing import Timing, resolve as resolve_timing

StateT = TypeVar("StateT")
PhaseT = TypeVar("PhaseT")
PhaseStateT = TypeVar("PhaseStateT", bound="PhaseState[Any]")


class TaskResult(Enum):
    """Result of one task-handler invocation.

    ``CONTINUE`` keeps ownership of the external UI state and therefore blocks preemption.
    ``YIELD`` keeps the execution alive but marks the current boundary as safe for preemption.
    ``DONE`` completes the execution and releases ownership entirely.
    """

    CONTINUE = auto()
    YIELD = auto()
    DONE = auto()

    def after(self, delay: Timing | timedelta) -> TaskStep:
        """Return this result with an explicit delay before the task's next tick.

        The delay replaces the scheduler's ``run(interval=...)`` for that one tick, so it may be
        shorter (rapid tapping) or longer (waiting for an animation). ``DONE`` has no next tick.
        """
        if self is TaskResult.DONE:
            raise ValueError("DONE.after() is invalid: a finished task has no next tick")
        return TaskStep(self, resolve_timing(delay, name="delay"))

    def wait(self, delay: Timing | timedelta = 0) -> TaskStep:
        """Return this result as an intentional wait that does not trip ``stall_timeout``."""
        if self is TaskResult.DONE:
            raise ValueError("DONE.wait() is invalid: a finished task has no next tick")
        return TaskStep(self, resolve_timing(delay, name="delay"), waiting=True)

    def stalled(self, delay: Timing | timedelta = 0) -> TaskStep:
        """Return this result as a tick without progress, whatever it matched or tapped.

        A reward that stays up under repeated taps is recognized on every tick, so activity alone
        would keep resetting ``stall_timeout``. Such ticks count towards it instead.
        """
        if self is TaskResult.DONE:
            raise ValueError("DONE.stalled() is invalid: a finished task has no next tick")
        return TaskStep(self, resolve_timing(delay, name="delay"), stalled=True)


@dataclass(frozen=True, slots=True)
class TaskStep:
    """A ``CONTINUE`` or ``YIELD`` result carrying the delay before the next tick."""

    result: TaskResult
    delay_ms: int
    waiting: bool = False
    stalled: bool = False

    def __post_init__(self) -> None:
        if self.result not in (TaskResult.CONTINUE, TaskResult.YIELD):
            raise ValueError("TaskStep result must be CONTINUE or YIELD")
        if isinstance(self.delay_ms, bool) or not isinstance(self.delay_ms, int) or self.delay_ms < 0:
            raise ValueError("TaskStep delay_ms must be a non-negative integer")
        if self.waiting and self.stalled:
            raise ValueError("TaskStep cannot be both waiting and stalled")


class TaskStatus(Enum):
    """Observable lifecycle state of a scheduled task."""

    PENDING = auto()
    RUNNING = auto()
    PAUSED = auto()
    DONE = auto()
    FAILED = auto()
    CANCELLED = auto()


@dataclass(slots=True)
class _Cooldown:
    """Backoff position for one action key."""

    key: Any  # Strong reference keeps an id()-based key from being reused.
    next_allowed_ms: float
    step: int


@dataclass(slots=True)
class ExecutionContext:
    """Fresh state owned by one scheduled execution of a task."""

    task_name: str
    attempt: int = 0
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    started_monotonic: float = field(default_factory=monotonic, repr=False)
    # Scheduler-owned routing state. It is cleared when a suspended task is
    # activated again, so routed tasks restore their context after preemption
    # while still handling private screens between activations.
    route_ready: bool = False
    route_steps: int = 0
    # Measured on ``elapsed_ms``, so pauses and preemption do not count against navigation.
    route_started_ms: float | None = None
    # Scene a navigator last observed on this route, and since when. ``None`` until it looked.
    route_scene: tuple[object, float] | None = None
    # Consecutive snapshots without a known scene, and the delay a navigator wants before the next.
    route_unknown: int = 0
    route_delay_ms: int | None = None
    # Per navigator: the page last recognized and how many snapshots in a row were not near it.
    _last_scene: dict[object, tuple[Any, int]] = field(default_factory=dict, init=False, repr=False)
    excluded_seconds: float = field(default=0.0, init=False, repr=False)
    _excluded_since: float | None = field(default=None, init=False, repr=False)
    _guard_held: bool = field(default=False, init=False, repr=False)
    _hold_interval: int = field(default=0, init=False, repr=False)
    _cooldowns: dict[object, _Cooldown] = field(default_factory=dict, init=False, repr=False)
    _wall_cooldowns: dict[object, _Cooldown] = field(default_factory=dict, init=False, repr=False)
    _steady: dict[object, tuple[Any, int]] = field(default_factory=dict, init=False, repr=False)
    # When each condition began to hold and when it was last seen to.
    _sustained: dict[object, tuple[float, float]] = field(default_factory=dict, init=False, repr=False)
    # The two latest snapshots, for ``Tick.still()``.
    _image: Any = field(default=None, init=False, repr=False)
    _previous_image: Any = field(default=None, init=False, repr=False)
    # When the latest one was handed out, and the last one that was too old to aim by.
    _image_ms: float = field(default=0.0, init=False, repr=False)
    _outdated: Any = field(default=None, init=False, repr=False)
    # A snapshot on which a full search found no scene, and when.
    _unknown_image: tuple[Any, float] | None = field(default=None, init=False, repr=False)
    # The last navigation tap: its cooldown key, what the screen showed, and when it was sent.
    _route_tap: tuple[object, Any, float] | None = field(default=None, init=False, repr=False)
    # One object per state factory, created on first use; see ``state_of()``.
    _state: dict[object, Any] = field(default_factory=dict, init=False, repr=False)
    # Execution-clock time of the first tick in the current run of ticks without activity.
    stall_since_ms: float | None = field(default=None, init=False, repr=False)
    # Sampled picture that later ticks are compared with, and when it was first seen.
    _still_picture: tuple[Any, float] | None = field(default=None, init=False, repr=False)

    def state_of(self, factory: type[StateT] | Callable[[], StateT]) -> StateT:
        """Return this execution's state object for ``factory``, creating it on first use.

        ``factory`` is called without arguments and is also the lookup key, so pass the same
        class or function each time. A retry, a new submission, or the next periodic run has a
        new context and therefore starts from a fresh object.
        """
        if not callable(factory):
            raise TypeError("state factory must be callable")
        try:
            return self._state[factory]
        except KeyError:
            state = self._state[factory] = factory()
            return state
        except TypeError as exc:
            raise TypeError("state factory must be hashable") from exc

    def suspend_timeout(self, now: float) -> None:
        """Exclude time until this execution owns the UI again."""
        if self._excluded_since is None or now < self._excluded_since:
            self._excluded_since = now

    def resume_timeout(self, now: float) -> None:
        """Finish a suspended interval without changing the start timestamp."""
        if self._excluded_since is not None and not self._guard_held:
            self.excluded_seconds += now - self._excluded_since
            self._excluded_since = None

    def elapsed_ms(self, now: float) -> float:
        """Return execution time excluding preemption, scheduler pauses and guard holds."""
        end = now if self._excluded_since is None else self._excluded_since
        return (end - self.started_monotonic - self.excluded_seconds) * 1000

    def invalidate_route(self) -> None:
        """Require context restoration before this execution runs again."""
        self.route_ready = False
        self.route_steps = 0
        self.route_started_ms = None
        self.route_scene = None
        self.route_unknown = 0
        # The screen may have changed while another owner had the UI, so earlier
        # action pacing no longer describes it.
        self._cooldowns.clear()
        self._wall_cooldowns.clear()
        self._steady.clear()
        self._sustained.clear()
        self._image = self._previous_image = self._route_tap = self._unknown_image = None
        self.restart_stall()

    def restart_stall(self) -> None:
        """Forget how long the task has gone without progress."""
        self.stall_since_ms = None
        self._still_picture = None


@dataclass(slots=True)
class PhaseState(Generic[PhaseT]):
    """Reusable per-execution phase tracker built on ``tick.elapsed_ms()``.

    Subclass it with ``PhaseState[MyPhase]`` and give ``phase`` its initial value.
    """

    phase: PhaseT = None  # type: ignore[assignment]
    phase_started_ms: float = 0.0
    last_progress_ms: float = 0.0

    @classmethod
    def start(cls: type[PhaseStateT], tick: Tick) -> PhaseStateT:
        """Create a state whose clocks start now, for a workflow nested in a running task."""
        state = cls()
        state.enter(state.phase, tick)
        return state

    def enter(self, phase: PhaseT, tick: Tick) -> None:
        self.phase = phase
        self.restart_clock(tick)
        self.on_enter(phase, tick)

    def restart_clock(self, tick: Tick, *, since_ms: float | None = None) -> None:
        """Restart the phase and progress clocks, optionally from an earlier ``elapsed_ms()``."""
        self.phase_started_ms = self.last_progress_ms = tick.elapsed_ms() if since_ms is None else since_ms

    def on_enter(self, phase: PhaseT, tick: Tick) -> None:
        """Override in subclasses to clear per-phase scratch fields on entry."""

    def progressed(self, tick: Tick) -> None:
        self.last_progress_ms = tick.elapsed_ms()

    def elapsed_ms(self, tick: Tick) -> float:
        return tick.elapsed_ms() - self.phase_started_ms

    def idle_ms(self, tick: Tick) -> float:
        return tick.elapsed_ms() - self.last_progress_ms

    def timed_out(self, tick: Tick, limit_ms: float) -> bool:
        return self.idle_ms(tick) >= limit_ms


@dataclass(frozen=True, slots=True)
class TaskFailure:
    """Terminal failure information retained by a scheduler."""

    task_name: str
    error: BaseException
    attempts: int
    occurred_at: datetime


@dataclass(frozen=True, slots=True)
class ExecutionSummary:
    """The most recent completed, failed, or cancelled task execution."""

    task_name: str
    status: TaskStatus
    result: TaskResult | None
    attempts: int
    started_at: datetime
    finished_at: datetime
    error: BaseException | None = None


class TaskTimeoutError(TimeoutError):
    """Raised when a task execution exceeds its configured deadline."""


class TaskFailedError(RuntimeError):
    """One or more tasks have retained terminal failures."""

    def __init__(self, failures: tuple[TaskFailure, ...]) -> None:
        self.failures = tuple(failures)
        message = "; ".join(
            f"{failure.task_name!r}: {type(failure.error).__name__}: {failure.error}"
            for failure in self.failures
        )
        super().__init__(f"Tasks failed: {message}")
        if self.failures:
            self.__cause__ = self.failures[0].error


TaskHandler: TypeAlias = Callable[[Tick], "TaskResult | TaskStep"]


@dataclass(frozen=True, slots=True, eq=False)
class Task:
    """One schedulable task backed by a handler and priority."""

    name: str
    handler: TaskHandler
    priority: int = 0
    timeout: int | None = None
    # Fail when the handler neither matched nor acted for this long; see ``Scheduler``.
    stall_timeout: int | None = None
    retries: int = 0
    retry_delay: int = 0
    continue_recurring: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("task name must be a non-empty string")
        if not isinstance(self.priority, int) or isinstance(self.priority, bool):
            raise TypeError("task priority must be an integer")
        if not callable(self.handler):
            raise TypeError("task handler must be callable")
        if self.timeout is not None and (
            not isinstance(self.timeout, int) or isinstance(self.timeout, bool) or self.timeout <= 0
        ):
            raise ValueError("task timeout must be a positive integer in milliseconds")
        if self.stall_timeout is not None and (
            not isinstance(self.stall_timeout, int) or isinstance(self.stall_timeout, bool)
            or self.stall_timeout <= 0
        ):
            raise ValueError("task stall_timeout must be a positive integer in milliseconds")
        if not isinstance(self.retries, int) or isinstance(self.retries, bool) or self.retries < 0:
            raise ValueError("task retries must be a non-negative integer")
        if not isinstance(self.retry_delay, int) or isinstance(self.retry_delay, bool) or self.retry_delay < 0:
            raise ValueError("task retry_delay must be a non-negative integer in milliseconds")
        if not isinstance(self.continue_recurring, bool):
            raise TypeError("task continue_recurring must be a boolean")
