from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any, Generic, TypeVar, overload

from .chain import TaskChain
from .debug import Debug
from .events import EventListener
from .guard import Guard, GuardHandler
from .interaction import InteractionConfig
from .log import get_logger
from .routing import Navigator, routed
from .runtime import Runtime
from .scheduler import Scheduler
from .task import ExecutionSummary, Task, TaskFailedError, TaskFailure, TaskHandler, TaskStatus
from .timing import milliseconds

ContextT = TypeVar("ContextT")
logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class TaskHandle:
    """Fluent scheduling handle returned by ``App.task()``."""

    scheduler: Scheduler
    task: Task

    def submit(self) -> TaskHandle:
        self.scheduler.submit(self.task)
        return self

    def after(self, delay: int | timedelta) -> TaskHandle:
        self.scheduler.after(self.task, delay=milliseconds(delay, name="delay"))
        return self

    def at(self, when: datetime) -> TaskHandle:
        self.scheduler.at(self.task, when=when)
        return self

    def every(self, interval: int | timedelta) -> TaskHandle:
        self.scheduler.every(self.task, interval=milliseconds(interval, name="interval", positive=True))
        return self

    def cancel(self) -> bool:
        """Cancel queued, recurring, or currently running work for this task."""
        return self.scheduler.cancel(self.task)

    def resume(self) -> TaskHandle:
        """Resume a failed or paused task with a fresh execution context."""
        self.scheduler.resume_task(self.task)
        return self

    @property
    def failure(self) -> TaskFailure | None:
        """Return the last terminal failure for this task."""
        return self.scheduler.failure(self.task)

    def raise_for_failure(self) -> TaskHandle:
        """Raise for this task's retained terminal failure, or return this handle."""
        failure = self.failure
        if failure is not None:
            raise TaskFailedError((failure,))
        return self

    @property
    def status(self) -> TaskStatus:
        return self.scheduler.status(self.task)

    @property
    def last_execution(self) -> ExecutionSummary | None:
        return self.scheduler.last_execution(self.task)


class App(Generic[ContextT]):
    """Opinionated facade for normal MaaPlus application development.

    Application code defines task handlers with ``handler(tick)`` and registers them through
    ``task()``. ``App`` owns the mechanical Task/routing/Scheduler composition while the underlying
    low-level APIs remain available for advanced use.
    """

    __slots__ = ("scheduler", "navigator", "_closed", "_tasks", "_chains", "_owns_runtime", "_debug")

    def __init__(
        self,
        scheduler: Scheduler,
        *,
        navigator: Navigator[ContextT] | None = None,
        guards: Iterable[Guard] | None = None,
        on_event: EventListener | None = None,
        owns_runtime: bool = True,
        debug: Debug | None = None,
    ) -> None:
        self.scheduler = scheduler
        self._owns_runtime = owns_runtime
        self._debug = debug
        self._chains: dict[str, TaskChain] = {}
        self.navigator = navigator
        self._closed = False
        self._tasks: dict[str, TaskHandle] = {}
        if on_event is not None:
            self.scheduler.add_listener(on_event)
        for guard in guards or ():
            self.scheduler.add_guard(guard)

    @classmethod
    def from_maa(
        cls,
        *,
        tasker: Any,
        controller: Any,
        resource: Any,
        navigator: Navigator[ContextT] | None = None,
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
    ) -> App[ContextT]:
        """Build an app from MaaFramework objects prepared by the application.

        Create and connect the native controller and load resource bundles before calling this
        method. With ``bind=True``, the resource and controller are bound to the supplied tasker.
        ``on_screencap_error`` may repair a failed capture; see ``Runtime.screenshot()``.
        """
        return cls(
            Scheduler.from_maa(
                tasker=tasker,
                controller=controller,
                resource=resource,
                bind=bind,
                interaction=interaction,
                debug=debug,
                on_screencap_error=on_screencap_error,
                screencap_timeout=screencap_timeout,
                on_frame=on_frame,
                input_gate=input_gate,
                template_root=template_root,
            ),
            navigator=navigator,
            guards=guards,
            on_event=on_event,
        )

    @classmethod
    def from_runtime(
        cls,
        runtime: Any,
        *,
        navigator: Navigator[ContextT] | None = None,
        guards: Iterable[Guard] | None = None,
        on_event: EventListener | None = None,
        owns_runtime: bool = True,
        debug: Debug | None = None,
    ) -> App[ContextT]:
        """Set owns_runtime=False to borrow a runtime across sequential applications."""
        return cls(
            Scheduler(runtime),
            navigator=navigator,
            guards=guards,
            on_event=on_event,
            owns_runtime=owns_runtime,
            debug=debug,
        )

    def add_listener(self, callback: EventListener) -> EventListener:
        """Call ``callback`` with every scheduler lifecycle event; usable as a decorator."""
        return self.scheduler.add_listener(callback)

    def remove_listener(self, callback: EventListener) -> bool:
        """Stop calling ``callback`` and return whether it was registered."""
        return self.scheduler.remove_listener(callback)

    @overload
    def guard(
        self, name: str, handler: GuardHandler, *, priority: int = 0,
        max_consecutive: int | None = 3, cadence: int | timedelta = 0,
        cooldown: int | timedelta = 0, tasks: Collection[str] | None = None,
        exclude_tasks: Collection[str] | None = None, before_input: bool = False,
        hold_interval: int | timedelta = 0,
    ) -> Guard: ...

    @overload
    def guard(
        self, name: str, handler: None = None, *, priority: int = 0,
        max_consecutive: int | None = 3, cadence: int | timedelta = 0,
        cooldown: int | timedelta = 0, tasks: Collection[str] | None = None,
        exclude_tasks: Collection[str] | None = None, before_input: bool = False,
        hold_interval: int | timedelta = 0,
    ) -> Callable[[GuardHandler], Guard]: ...

    def guard(
        self,
        name: str,
        handler: GuardHandler | None = None,
        *,
        priority: int = 0,
        max_consecutive: int | None = 3,
        cadence: int | timedelta = 0,
        cooldown: int | timedelta = 0,
        tasks: Collection[str] | None = None,
        exclude_tasks: Collection[str] | None = None, before_input: bool = False,
        hold_interval: int | timedelta = 0,
    ) -> Guard | Callable[[GuardHandler], Guard]:
        """Register one global guard checked before routed task handlers.

        ``tasks`` limits the guard to the named tasks and ``exclude_tasks`` skips it for them.
        ``before_input`` makes a guard thinned out by ``cadence`` check the current screenshot
        before the first input of a tick that skipped it.
        """
        cadence_ms = milliseconds(cadence, name="cadence")
        cooldown_ms = milliseconds(cooldown, name="cooldown")
        hold_interval_ms = milliseconds(hold_interval, name="hold_interval")
        if handler is None:
            def register(handler: GuardHandler) -> Guard:
                return self.guard(
                    name, handler, priority=priority, max_consecutive=max_consecutive,
                    cadence=cadence_ms, cooldown=cooldown_ms, tasks=tasks,
                    exclude_tasks=exclude_tasks, before_input=before_input,
                    hold_interval=hold_interval_ms,
                )
            return register
        return self.scheduler.add_guard(
            Guard(
                name=name,
                handler=handler,
                priority=priority,
                max_consecutive=max_consecutive,
                cadence=cadence_ms,
                cooldown=cooldown_ms,
                tasks=tasks,
                exclude_tasks=exclude_tasks,
                before_input=before_input,
                hold_interval=hold_interval_ms,
            )
        )

    @overload
    def task(
        self, name: str, handler: TaskHandler, *, context: ContextT | None = None,
        priority: int = 0, timeout: int | timedelta | None = None, retries: int = 0,
        retry_delay: int | timedelta = 0, continue_recurring: bool = False,
        navigation_max_steps: int = 100, navigation_timeout: int | timedelta | None = 30_000,
        yield_on_wait: bool = False, stall_timeout: int | timedelta | None = None,
    ) -> TaskHandle: ...

    @overload
    def task(
        self, name: str, handler: None = None, *, context: ContextT | None = None,
        priority: int = 0, timeout: int | timedelta | None = None, retries: int = 0,
        retry_delay: int | timedelta = 0, continue_recurring: bool = False,
        navigation_max_steps: int = 100, navigation_timeout: int | timedelta | None = 30_000,
        yield_on_wait: bool = False, stall_timeout: int | timedelta | None = None,
    ) -> Callable[[TaskHandler], TaskHandle]: ...

    def task(
        self,
        name: str,
        handler: TaskHandler | None = None,
        *,
        context: ContextT | None = None,
        priority: int = 0,
        timeout: int | timedelta | None = None,
        retries: int = 0,
        retry_delay: int | timedelta = 0,
        continue_recurring: bool = False,
        navigation_max_steps: int = 100,
        navigation_timeout: int | timedelta | None = 30_000,
        yield_on_wait: bool = False,
        stall_timeout: int | timedelta | None = None,
    ) -> TaskHandle | Callable[[TaskHandler], TaskHandle]:
        """Register a named task, directly or as a decorator.

        ``timeout`` bounds the whole execution. ``stall_timeout`` fails it sooner when the handler
        goes that long without a locator hit or an input, which is what a stuck task looks like.
        Ticks returned as ``CONTINUE.stalled()`` count as such even when something matched.
        """
        if not isinstance(name, str) or not name.strip():
            raise ValueError("task name must be a non-empty string")
        if name in self._tasks:
            raise ValueError(f"task name already registered: {name!r}")
        timeout_ms = None if timeout is None else milliseconds(timeout, name="timeout", positive=True)
        stall_timeout_ms = (
            None if stall_timeout is None
            else milliseconds(stall_timeout, name="stall_timeout", positive=True)
        )
        retry_delay_ms = milliseconds(retry_delay, name="retry_delay")
        navigation_timeout_ms = (
            None if navigation_timeout is None
            else milliseconds(navigation_timeout, name="navigation_timeout", positive=True)
        )
        if handler is None:
            def register(handler: TaskHandler) -> TaskHandle:
                return self.task(
                    name, handler, context=context, priority=priority, timeout=timeout_ms,
                    retries=retries, retry_delay=retry_delay_ms, continue_recurring=continue_recurring,
                    navigation_max_steps=navigation_max_steps,
                    navigation_timeout=navigation_timeout_ms, yield_on_wait=yield_on_wait,
                    stall_timeout=stall_timeout_ms,
                )
            return register
        task_handler = handler

        if context is not None:
            if self.navigator is None:
                raise ValueError("context requires App(navigator=...)")
            task_handler = routed(
                task_handler,
                target=context,
                navigator=self.navigator,
                max_steps=navigation_max_steps,
                timeout=navigation_timeout_ms,
                yield_on_wait=yield_on_wait,
            )

        task = Task(
            name=name,
            handler=task_handler,
            priority=priority,
            timeout=timeout_ms,
            stall_timeout=stall_timeout_ms,
            retries=retries,
            retry_delay=retry_delay_ms,
            continue_recurring=continue_recurring,
        )
        logger.debug(
            "task registered task=%s priority=%d context=%r",
            name,
            priority,
            context,
        )
        handle = TaskHandle(
            scheduler=self.scheduler,
            task=task,
        )
        self._tasks[name] = handle
        return handle

    @property
    def tasks(self) -> Mapping[str, TaskHandle]:
        """Registered task handles in registration order."""
        return MappingProxyType(self._tasks)

    def chain(
        self, name: str, stages: Iterable[TaskHandle], *, repeats: int = 1,
        between_cycles: int | timedelta | Callable[[int], int | timedelta] = 0,
        stop_after: Callable[[str], bool] | None = None, timeout: int | timedelta | None = None,
    ) -> TaskChain:
        """Register a sequential chain. Zero repeats means continuous execution."""
        if name in self._chains:
            raise ValueError(f"chain name already registered: {name!r}")
        chain = TaskChain(self.scheduler, name, stages, repeats=repeats, between_cycles=between_cycles,
                          stop_after=stop_after, timeout=timeout)
        if any(self._tasks.get(stage.task.name) is not stage for stage in chain.stages):
            raise ValueError("chain stages must be registered with this app")
        self._chains[name] = chain
        return chain

    @property
    def chains(self) -> Mapping[str, TaskChain]:
        return MappingProxyType(self._chains)

    def remove_task(self, name: str) -> bool:
        """Cancel a registration's work, drop its records, and release its name for reuse."""
        handle = self._tasks.pop(name, None)
        if handle is None:
            return False
        for key, chain in tuple(self._chains.items()):
            if handle in chain.stages:
                chain.cancel()
                del self._chains[key]
        self.scheduler.forget(handle.task)
        return True

    @property
    def failures(self) -> tuple[TaskFailure, ...]:
        """Terminal task failures retained by the scheduler."""
        return self.scheduler.failures

    def raise_for_failures(self) -> None:
        """Raise when any task has a retained terminal failure."""
        failures = self.failures
        if failures:
            raise TaskFailedError(failures)

    @property
    def running(self) -> bool:
        return self.scheduler.running

    @property
    def paused(self) -> bool:
        return self.scheduler.paused

    @property
    def current(self) -> Task | None:
        return self.scheduler.current

    def run(
        self, *, interval: int | timedelta = 0, on_started: Callable[[], None] | None = None,
        raise_on_failure: bool = False,
        max_duration: int | timedelta | None = None,
    ) -> None:
        """Run work; ``on_started`` runs before the first tick for lifecycle coordination."""
        if self._closed:
            raise RuntimeError("App is closed")
        options = {} if max_duration is None else {
            "max_duration": milliseconds(max_duration, name="max_duration"),
        }
        if self._debug is not None:
            runtime = self.scheduler.runtime
            previous_debug = getattr(runtime, "debug", None)
            runtime.debug = self._debug
            try:
                self.scheduler.run(
                    interval=milliseconds(interval, name="interval"),
                    on_started=on_started,
                    **options,
                )
            finally:
                runtime.debug = previous_debug
        else:
            self.scheduler.run(
                interval=milliseconds(interval, name="interval"),
                on_started=on_started,
                **options,
            )
        if raise_on_failure:
            self.raise_for_failures()

    def watch_frozen(
        self, timeout: int | timedelta | None, *, exclude_tasks: Collection[str] = (),
    ) -> None:
        """Fail a task whose picture has not visibly changed for this long."""
        self.scheduler.watch_frozen(
            None if timeout is None else milliseconds(timeout, name="timeout", positive=True),
            exclude_tasks=exclude_tasks,
        )

    def pause(self, *, invalidate_route: bool = False) -> None:
        self.scheduler.pause(invalidate_route=invalidate_route)

    def resume(self) -> None:
        self.scheduler.resume()

    def stop(self) -> None:
        self.scheduler.stop()

    def watch_idle(self, interval: int | timedelta = 1_000) -> None:
        """Keep checking global guards while no task is active."""
        self.scheduler.watch_idle(milliseconds(interval, name="idle interval", positive=True))

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        """Stop execution and close the owned runtime."""
        if self._closed:
            return
        errors: list[BaseException] = []
        if self.running:
            try:
                self.stop()
            except BaseException as exc:
                errors.append(exc)

        for chain in tuple(self._chains.values()):
            chain.cancel()
        close = getattr(self.scheduler.runtime, "close", None)
        if self._owns_runtime and callable(close):
            try:
                close()
            except BaseException as exc:
                errors.append(exc)
        self._closed = True
        if errors:
            raise errors[0]

    def __enter__(self) -> App[ContextT]:
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        self.close()
