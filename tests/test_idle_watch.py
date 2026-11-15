from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from maaplus import (DONE, Guard, GuardAbortError, GuardLoopError, GuardResult,
                     MatchResult, Scheduler, Task)


class FakeRuntime:
    def __init__(self) -> None:
        self.frames = 0
        self.matches: list[tuple[object, object, str | None]] = []
        self.screenshot_error: Exception | None = None

    def screenshot(self):
        self.frames += 1
        if self.screenshot_error is not None:
            raise self.screenshot_error
        return object()

    def match(self, locator, image, *, label=None):
        self.matches.append((locator, image, label))
        return MatchResult(SimpleNamespace(hit=False, box=None))

    def stop(self) -> None:
        pass


class FakeTrace:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def write(self, event, **fields):
        self.events.append((event, fields))


class IdleFailureTests(unittest.TestCase):
    def test_mutating_a_reused_exception_message_is_a_new_error(self) -> None:
        runtime = FakeRuntime()
        scheduler = Scheduler(runtime)
        scheduler.add_guard(Guard("notice", lambda tick: False))
        error = ValueError("first")
        runtime.screenshot_error = error
        with self.assertLogs("maaplus.scheduler", level="ERROR") as logs:
            scheduler._run_idle_watch()
            error.args = ("changed",)
            scheduler._run_idle_watch()
        self.assertEqual(len(logs.records), 2)
        self.assertTrue(all(record.exc_info for record in logs.records))

    def test_repeated_errors_only_log_a_traceback_when_signature_changes(self) -> None:
        runtime = FakeRuntime()
        trace = FakeTrace()
        scheduler = Scheduler(runtime, trace=trace)
        scheduler.add_guard(Guard("notice", lambda tick: False))
        with self.assertLogs("maaplus.scheduler", level="DEBUG") as logs:
            for error in (ValueError("a"), ValueError("a"), ValueError("b"), RuntimeError("b")):
                runtime.screenshot_error = error
                scheduler._run_idle_watch()
            runtime.screenshot_error = None
            scheduler._run_idle_watch()
            runtime.screenshot_error = RuntimeError("b")
            scheduler._run_idle_watch()
        self.assertEqual([record.levelname for record in logs.records],
                         ["ERROR", "DEBUG", "ERROR", "ERROR", "ERROR"])
        self.assertFalse(logs.records[1].exc_info)
        self.assertTrue(all(record.exc_info for record in logs.records if record.levelname == "ERROR"))
        self.assertEqual(len([e for e, _ in trace.events if e == "guard.idle_failed"]), 5)

    def test_idle_failures_are_isolated_traced_and_cleared_by_next_pass(self) -> None:
        for kind in ("abort", "loop", "handler", "screenshot"):
            with self.subTest(kind=kind):
                runtime = FakeRuntime()
                trace = FakeTrace()
                scheduler = Scheduler(runtime, trace=trace)
                error = RuntimeError("idle failure")
                calls = 0
                observed: list[Exception | None] = []
                ran_task = []

                def guard_handler(tick):
                    nonlocal calls
                    calls += 1
                    if ran_task:
                        scheduler.stop()
                    if calls == 1:
                        if kind == "abort":
                            return GuardResult.ABORT
                        if kind == "loop":
                            return GuardResult.HANDLED
                        if kind == "handler":
                            raise error
                    return GuardResult.IGNORE

                guard = scheduler.add_guard(Guard("notice", guard_handler, max_consecutive=1))
                if kind == "loop":
                    scheduler._guard_streaks[guard] = 1
                if kind == "screenshot":
                    runtime.screenshot_error = error
                scheduler.watch_idle(1)
                passes = 0
                idle_watch = scheduler._run_idle_watch

                def observe_pass():
                    nonlocal passes
                    idle_watch()
                    passes += 1
                    observed.append(scheduler.idle_error)
                    if passes == 1:
                        self.assertEqual(scheduler._guard_streaks[guard], 0)
                        runtime.screenshot_error = None
                    elif passes == 2:
                        scheduler.submit(Task("after-idle", lambda tick: ran_task.append(True) or DONE))
                    if passes >= 4:
                        scheduler.stop()

                # End after the submitted task runs and the next successful idle pass.
                with patch.object(Scheduler, "_run_idle_watch", lambda self: observe_pass()):
                    with self.assertLogs("maaplus.scheduler", level="ERROR"):
                        scheduler.run()

                expected = {"abort": GuardAbortError, "loop": GuardLoopError}.get(kind, RuntimeError)
                self.assertIsInstance(observed[0], expected)
                self.assertTrue(all(item is None for item in observed[1:]))
                self.assertEqual(ran_task, [True])
                self.assertEqual(scheduler.failures, ())
                events = [fields for event, fields in trace.events if event == "guard.idle_failed"]
                self.assertEqual(len(events), 1)
                self.assertIs(events[0]["error"], observed[0])
                with self.assertRaises(AttributeError):
                    scheduler.idle_error = error

    def test_idle_loop_streak_restarts_instead_of_failing_every_pass(self) -> None:
        scheduler = Scheduler(FakeRuntime())
        scheduler.add_guard(Guard("stuck", lambda tick: True, max_consecutive=1))
        scheduler._run_idle_watch()
        self.assertIsNone(scheduler.idle_error)
        with self.assertLogs("maaplus.scheduler", level="ERROR"):
            scheduler._run_idle_watch()
        self.assertIsInstance(scheduler.idle_error, GuardLoopError)
        scheduler._run_idle_watch()
        self.assertIsNone(scheduler.idle_error)


