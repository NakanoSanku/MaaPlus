import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from maaplus import CONTINUE, DONE, App, GuardResult, TaskFailedError, TaskTimeoutError


class StallTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.pictures = lambda index: np.zeros((720, 1280, 3), np.uint8)
        self.frames = 0
        for name in ("scheduler", "tick", "routing", "task"):
            self.enterContext(patch(f"maaplus.{name}.monotonic", side_effect=lambda: self.now))
        runtime = SimpleNamespace(screenshot=self.capture, stop=Mock(), close=Mock())
        self.app = App.from_runtime(runtime)

    def capture(self):
        self.now += 1
        self.frames += 1
        return self.pictures(self.frames)

    def run_task(self, step, *, frames=10, active=True, **options):
        calls = []

        def handler(tick):
            calls.append(tick)
            tick._mark_active(active)
            return DONE if len(calls) >= frames else step(tick)

        self.app.task("work", handler, **options).submit()
        self.app.run(raise_on_failure=True)
        return len(calls)

    def assertStalls(self, *args, **options):
        with self.assertRaises(TaskFailedError) as caught:
            self.run_task(*args, **options)
        self.assertIsInstance(caught.exception.failures[0].error, TaskTimeoutError)

    def test_stalled_step_counts_even_when_something_matched(self):
        self.assertEqual(10, self.run_task(lambda tick: CONTINUE, stall_timeout=3_000))

        self.app.remove_task("work")
        self.assertStalls(lambda tick: CONTINUE.stalled(), stall_timeout=3_000)

    def test_time_spent_since_the_snapshot_does_not_move_its_time(self):
        def step(tick):
            taken = tick.captured_ms
            self.now += .05
            self.assertEqual(taken, tick.captured_ms)
            self.assertAlmostEqual(taken + 50, tick.elapsed_ms())
            return CONTINUE

        self.run_task(step, frames=3)

    def test_progress_report_restarts_the_stall_clock(self):
        def step(tick):
            tick.report_progress(1)
            return CONTINUE.stalled()

        self.assertEqual(10, self.run_task(step, stall_timeout=3_000))

    def test_frozen_picture_fails_a_task_that_keeps_matching(self):
        self.app.watch_frozen(4_000)
        self.assertStalls(lambda tick: CONTINUE)
        self.assertEqual(5, self.frames)

    def test_changing_picture_or_legitimate_wait_is_not_frozen(self):
        self.app.watch_frozen(4_000)
        self.assertEqual(10, self.run_task(lambda tick: CONTINUE.wait()))

        self.app.remove_task("work")
        self.pictures = lambda index: np.full((720, 1280, 3), index * 10, np.uint8)
        self.assertEqual(10, self.run_task(lambda tick: CONTINUE))

    def test_excluded_task_may_sit_on_a_still_page(self):
        self.app.watch_frozen(4_000, exclude_tasks=("work",))
        self.assertEqual(10, self.run_task(lambda tick: CONTINUE))

    def test_popup_that_never_closes_is_frozen_but_a_hold_is_not(self):
        self.app.watch_frozen(4_000)
        decision = GuardResult.HOLD
        self.app.guard("popup", lambda tick: decision if self.frames <= 8 else None, max_consecutive=None)
        self.assertEqual(1, self.run_task(lambda tick: CONTINUE, frames=1))

        self.app.remove_task("work")
        self.frames = 0
        decision = GuardResult.HANDLED
        self.assertStalls(lambda tick: CONTINUE, frames=1)

    def test_step_modes_are_exclusive(self):
        with self.assertRaises(ValueError):
            DONE.stalled()
        with self.assertRaises(ValueError):
            type(CONTINUE.wait())(CONTINUE, 0, waiting=True, stalled=True)
        for bad in (0, -1, True, 1.5):
            with self.subTest(bad), self.assertRaises((TypeError, ValueError)):
                self.app.scheduler.watch_frozen(bad)


if __name__ == "__main__":
    unittest.main()
