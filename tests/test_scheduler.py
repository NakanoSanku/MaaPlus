import unittest
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import Mock, patch

from maaplus import (
    App, ChainTimeoutError, CONTINUE, DONE, EventKind, ExecutionContext, GuardResult, TaskFailedError,
    TaskStatus, TaskTimeoutError, YIELD,
)


class SchedulingTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.runtime = SimpleNamespace(screenshot=lambda: None, stop=Mock(), close=Mock())
        self.app = App.from_runtime(self.runtime, on_event=self.events.append)
        self.addCleanup(self.app.close)

    def test_hold_excludes_capture_guards_and_intervals_from_both_clocks(self):
        def slow_capture():
            sleep(0.025)

        self.runtime.screenshot = slow_capture
        observations = []
        decisions = iter([GuardResult.HOLD] * 4 + [GuardResult.IGNORE])

        @self.app.guard("loading", max_consecutive=None)
        def guard(tick):
            sleep(0.01)
            return next(decisions)

        stage = self.app.task("work", lambda t: observations.append(t.elapsed_ms()) or DONE, timeout=90)
        chain = self.app.chain("job", [stage], timeout=100).submit()
        self.app.run(interval=5, raise_on_failure=True, max_duration=2_000)
        self.assertEqual(TaskStatus.DONE, chain.status)
        self.assertLess(observations[0], 90)
        self.assertGreaterEqual(observations[0], 0)

    def test_hold_defers_resume_until_after_slow_release_frame(self):
        delay = 0
        elapsed = []

        def clock():
            return monotonic() + delay

        def capture():
            nonlocal delay
            if elapsed:
                delay += 60  # A reconnect during the screenshot that clears the guard.

        self.runtime.screenshot = capture
        with (
            patch("maaplus.scheduler.monotonic", clock),
            patch("maaplus.tick.monotonic", clock),
            patch.object(ExecutionContext, "resume_timeout", autospec=True,
                         side_effect=ExecutionContext.resume_timeout) as resume,
        ):
            @self.app.guard("loading")
            def guard(tick):
                if not elapsed:
                    elapsed.append(tick.elapsed_ms())
                    resume.reset_mock()
                    return GuardResult.HOLD
                resume.assert_not_called()
                return GuardResult.IGNORE

            stage = self.app.task("work", lambda t: elapsed.append(t.elapsed_ms()) or DONE, timeout=2_000)
            chain = self.app.chain("job", [stage], timeout=2_000).submit()
            self.app.run(raise_on_failure=True)
            resume.assert_called_once()
        self.assertEqual(TaskStatus.DONE, chain.status)
        self.assertLess(elapsed[-1], 2_000)

    def test_handled_still_consumes_time(self):
        self.app.guard("dialog", lambda _: GuardResult.HANDLED, max_consecutive=None)
        task = self.app.task("work", lambda _: DONE, timeout=20).submit()
        self.app.run(interval=10, max_duration=1_000)
        self.assertIsInstance(task.failure.error, TaskTimeoutError)

    def test_shared_stage_reentry_and_repeated_chain_use_fresh_executions(self):
        seen = []
        delays = []
        a = self.app.task("a", lambda t: seen.append(t.context) or DONE)
        b = self.app.task("b", lambda t: seen.append(t.context) or DONE)
        chain = self.app.chain("job", (a, b, a), repeats=2, between_cycles=lambda n: delays.append(n) or 2)
        for _ in range(2):
            chain.submit()
            with self.assertRaises(RuntimeError):
                chain.submit()
            with self.assertRaises(RuntimeError):
                b.after(1)
            self.app.run(raise_on_failure=True)
            self.assertIsNone(chain.current)
            self.assertEqual(TaskStatus.DONE, chain.status)
            self.assertEqual(2, chain.completed_cycles)
        self.assertEqual(["a", "b", "a"] * 4, [ctx.task_name for ctx in seen])
        self.assertEqual(12, len(set(map(id, seen))))
        self.assertEqual([1, 1], delays)
        self.assertEqual([0, 1, 2] * 4, [e.stage_index for e in self.events if e.kind == EventKind.TASK_STARTED])
        self.assertEqual([1, 2] * 2, [e.cycle for e in self.events if e.kind == EventKind.CHAIN_CYCLE_COMPLETED])

    def test_cancel_during_delay_and_during_handler_releases_reservations(self):
        calls = []
        first = self.app.task("first", lambda _: calls.append(chain.cancel()) or DONE)
        last = self.app.task("last", lambda _: calls.append("last") or DONE)
        chain = self.app.chain("job", [first, last]).after(5_000)
        self.assertTrue(chain.cancel())
        self.assertFalse(chain.cancel())
        self.assertEqual(TaskStatus.CANCELLED, chain.status)
        chain.submit()
        self.app.run(raise_on_failure=True)
        self.assertEqual(TaskStatus.CANCELLED, chain.status)
        last.submit()
        self.app.run(raise_on_failure=True)
        self.assertEqual([True, "last"], calls)

    def test_cancel_at_stage_start_prevents_input_even_if_also_stopped(self):
        handler = Mock(return_value=DONE)
        task = self.app.task("a", handler)
        chain = self.app.chain("job", [task]).submit()

        @self.app.add_listener
        def cancel(event):
            if event.kind == EventKind.TASK_STARTED:
                chain.cancel()
                self.app.stop()

        self.app.run()
        self.assertEqual(TaskStatus.CANCELLED, chain.status)
        handler.assert_not_called()

    def test_timeout_spans_stages_and_bounds_long_handler_delay(self):
        first = self.app.task("a", lambda _: sleep(0.03) or DONE)
        second = self.app.task("b", lambda _: CONTINUE.after(60_000), retries=2)
        chain = self.app.chain("job", (first, second), timeout=100).submit()
        self.app.run(max_duration=1_000)
        self.assertEqual(TaskStatus.FAILED, chain.status)
        self.assertEqual(1, chain.failure.attempts)
        self.assertIsInstance(chain.failure.error, ChainTimeoutError)
        self.assertIs(chain.failure, second.failure)
        with self.assertRaises(TaskFailedError):
            chain.raise_for_failure()

    def test_preemption_and_stop_preserve_chain_and_its_budget(self):
        steps = []
        urgent = self.app.task("urgent", lambda _: sleep(0.15) or DONE, priority=10)

        @self.app.task("work")
        def work(tick):
            steps.append(tick.context)
            if len(steps) == 1:
                urgent.submit()
                return YIELD
            if len(steps) == 2:
                self.app.stop()
                return CONTINUE
            return DONE

        chain = self.app.chain("job", [work], timeout=100).submit()
        self.app.run(raise_on_failure=True)
        self.assertEqual(TaskStatus.PAUSED, chain.status)
        self.app.run(raise_on_failure=True)
        self.assertEqual(TaskStatus.DONE, chain.status)
        self.assertEqual(3, len(steps))
        self.assertIs(steps[0], steps[2])

    def test_failure_retry_early_stop_and_callback_failure(self):
        calls = []

        def flaky(tick):
            calls.append(tick.context.attempt)
            if len(calls) == 1:
                raise RuntimeError("retry")
            return DONE

        first = self.app.task("a", flaky, retries=1)
        last = self.app.task("b", lambda _: calls.append("b") or DONE)
        chain = self.app.chain("job", [first, last], repeats=0, stop_after=lambda name: name == "a").submit()
        self.app.run(raise_on_failure=True, max_duration=1_000)
        self.assertEqual([0, 1], calls)
        self.assertEqual(TaskStatus.DONE, chain.status)
        bad = self.app.chain("bad", (first,), repeats=2, between_cycles=lambda _: -1).submit()
        self.app.run(max_duration=1_000)
        self.assertEqual(TaskStatus.FAILED, bad.status)
        self.assertIsInstance(bad.failure.error, ValueError)
        self.assertEqual([0, 1, 0], calls)

    def test_app_close_releases_a_stopped_chain_without_closing_borrowed_runtime(self):
        with App.from_runtime(self.runtime, owns_runtime=False) as app:
            stage = app.task("work", lambda _: CONTINUE)
            chain = app.chain("job", [stage]).submit()
            app.run(max_duration=0)
        self.assertEqual(TaskStatus.CANCELLED, chain.status)
        self.runtime.close.assert_not_called()
