"""Linear, non-blocking task scripts driven by ordinary scheduler ticks."""
from __future__ import annotations

import inspect
import logging
from collections.abc import Callable, Generator
from datetime import timedelta
from functools import wraps
from pathlib import Path
from time import monotonic
from typing import Any, overload

from .locator import Locator, locator_name, recognition_type
from .runtime import MatchResult
from .task import ExecutionContext, TaskHandler, TaskResult
from .tick import Tick
from .timing import milliseconds

logger = logging.getLogger(__name__)


class _DefaultTimeout:
    pass


_DEFAULT = _DefaultTimeout()
_Timeout = int | timedelta | None | _DefaultTimeout


class ScriptTimeoutError(TimeoutError):
    """A script's visual expectation did not become true within its deadline."""

    def __init__(
        self, locator: Locator | tuple[Locator, ...], elapsed_ms: float,
        task_name: str, debug_path: Path | None = None, *, gone: bool = False,
    ) -> None:
        self.locator = locator
        self.elapsed_ms = elapsed_ms
        self.debug_path = debug_path
        locators = locator if isinstance(locator, tuple) else (locator,)
        names = ", ".join(
            locator_name(item) or recognition_type(item).name for item in locators
        )
        super().__init__(
            f"Task {task_name!r} timed out waiting for {names}"
            f"{' to disappear' if gone else ''} after {elapsed_ms:.1f} ms"
        )


class Script:
    """The current Tick and generator helpers for one execution of a script."""

    def __init__(self, tick: Tick, *, default_timeout: int | timedelta | None = 30_000) -> None:
        self.tick = tick
        self.default_timeout = (
            None if default_timeout is None else milliseconds(default_timeout, name="default_timeout")
        )

    @property
    def context(self) -> ExecutionContext:
        return self.tick.context

    @property
    def state(self) -> dict[object, Any]:
        return self.context.state

    def _now(self) -> float:
        return self.context.elapsed_ms(monotonic())

    def _timeout(self, timeout: _Timeout) -> int | None:
        if isinstance(timeout, _DefaultTimeout):
            return self.default_timeout
        return None if timeout is None else milliseconds(timeout, name="timeout")

    def _wait(
        self, locators: tuple[Locator, ...], *, gone: bool = False,
        timeout: _Timeout = _DEFAULT, preemptible: bool = False,
    ) -> Generator[TaskResult, None, tuple[Locator, MatchResult]]:
        limit = self._timeout(timeout)
        started = self._now()
        debug_path = None
        while True:
            for locator in locators:
                result = self.tick.match(locator)
                if result.debug_path is not None:
                    debug_path = result.debug_path
                if bool(result) != gone:
                    return locator, result
            elapsed = self._now() - started
            if limit is not None and elapsed >= limit:
                raise ScriptTimeoutError(
                    locators[0] if len(locators) == 1 else locators,
                    elapsed, self.context.task_name, debug_path, gone=gone,
                )
            yield TaskResult.YIELD if preemptible else TaskResult.CONTINUE

    def wait(
        self, locator: Locator, *, timeout: _Timeout = _DEFAULT, preemptible: bool = False,
    ) -> Generator[TaskResult, None, MatchResult]:
        """Return the first hit, yielding between unsuccessful observations."""
        _, result = yield from self._wait((locator,), timeout=timeout, preemptible=preemptible)
        return result

    def wait_gone(
        self, locator: Locator, *, timeout: _Timeout = _DEFAULT, preemptible: bool = False,
    ) -> Generator[TaskResult, None, None]:
        """Wait until the locator misses on a later observation."""
        yield from self._wait((locator,), gone=True, timeout=timeout, preemptible=preemptible)

    def wait_any(
        self, *locators: Locator, timeout: _Timeout = _DEFAULT,
    ) -> Generator[TaskResult, None, tuple[Locator, MatchResult]]:
        """Return the first hit in argument order."""
        if not locators:
            raise ValueError("wait_any requires at least one locator")
        return (yield from self._wait(locators, timeout=timeout))

    def click(
        self, locator: Locator, *, timeout: _Timeout = _DEFAULT, **click_options: Any,
    ) -> Generator[TaskResult, None, MatchResult]:
        """Wait, click, and end this tick before returning the result."""
        result = yield from self.wait(locator, timeout=timeout)
        result.click(**click_options)
        yield TaskResult.CONTINUE
        return result

    def sleep(self, duration: int | timedelta) -> Generator[TaskResult, None, None]:
        """Wait without blocking the scheduler or declaring a safe point."""
        duration_ms = milliseconds(duration, name="duration")
        started = self._now()
        while self._now() - started < duration_ms:
            yield TaskResult.CONTINUE


class _ScriptRun:
    def __init__(self, script: Script, generator: Generator, key: object) -> None:
        self.script = script
        self.generator: Generator | None = generator
        self.context = script.context
        self.key = key

    def close(self) -> None:
        self.context.state.pop(self.key, None)
        if self.close in self.context._cleanups:
            self.context._cleanups.remove(self.close)
        generator, self.generator = self.generator, None
        if generator is not None:
            generator.close()


@overload
def script(
    fn: Callable[[Script], Generator], *, default_timeout: int | timedelta | None = 30_000,
) -> TaskHandler: ...


@overload
def script(
    fn: None = None, *, default_timeout: int | timedelta | None = 30_000,
) -> Callable[[Callable[[Script], Generator]], TaskHandler]: ...


def script(
    fn: Callable[[Script], Generator] | None = None, *,
    default_timeout: int | timedelta | None = 30_000,
) -> TaskHandler | Callable[[Callable[[Script], Generator]], TaskHandler]:
    """Adapt a generator function to an ordinary, execution-local TaskHandler."""
    timeout_ms = (
        None if default_timeout is None else milliseconds(default_timeout, name="default_timeout")
    )
    if fn is None:
        return lambda function: script(function, default_timeout=timeout_ms)
    if not inspect.isgeneratorfunction(fn):
        raise TypeError("script requires a generator function")
    key = object()

    @wraps(fn)
    def handler(tick: Tick) -> TaskResult:
        run = tick.state.get(key)
        if run is None:
            current = Script(tick, default_timeout=timeout_ms)
            run = _ScriptRun(current, fn(current), key)
            tick.state[key] = run
            tick.context._cleanups.append(run.close)
        run.script.tick = tick
        try:
            yielded = next(run.generator)
            if yielded is None or yielded is TaskResult.CONTINUE:
                return TaskResult.CONTINUE
            if yielded is TaskResult.YIELD:
                return TaskResult.YIELD
            if yielded is TaskResult.DONE:
                run.close()
                return TaskResult.DONE
            raise TypeError(
                f"Task {tick.context.task_name!r} script yielded invalid value {yielded!r}"
            )
        except StopIteration:
            run.close()
            return TaskResult.DONE
        except BaseException:
            try:
                run.close()
            except Exception:
                logger.warning("script cleanup failed task=%s", tick.context.task_name, exc_info=True)
            raise

    return handler
