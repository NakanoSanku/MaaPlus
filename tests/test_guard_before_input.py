import unittest
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np

from maaplus import CONTINUE, DONE, App, GuardAbortError, GuardResult, Runtime, TaskFailedError


def _job(value=None):
    job = SimpleNamespace(done=True, succeeded=True, get=lambda: value)
    job.wait = lambda: job
    return job


class GuardBeforeInputTests(unittest.TestCase):
    """``cadence`` may skip passive watching, never the screenshot that an input is based on."""

    def setUp(self):
        self.controller = Mock()
        self.controller.post_screencap.side_effect = lambda: _job(np.zeros((16, 16, 3), np.uint8))
        for name in ("post_touch_down", "post_touch_move", "post_touch_up"):
            getattr(self.controller, name).side_effect = lambda *_: _job()
        self.runtime = Runtime(tasker=Mock(running=False), controller=self.controller)
        self.app = App.from_runtime(self.runtime)
        self.addCleanup(self.app.close)
        self.seen = []
        self.decisions = {}

    def guard(self, name="popup", **options):
        def check(tick):
            self.seen.append((name, len(self.controller.post_screencap.mock_calls)))
            decision = self.decisions.get(len(self.controller.post_screencap.mock_calls), GuardResult.IGNORE)
            return decision(tick) if callable(decision) else decision
        options.setdefault("cadence", 60_000)
        options.setdefault("before_input", True)
        self.app.guard(name, check, **options)

    def run_frames(self, *steps):
        """Run one step per handler call; the last one finishes the task."""
        ran = []

        def handler(tick):
            step = steps[len(ran)]
            ran.append(len(self.controller.post_screencap.mock_calls))
            step(tick)
            return DONE if len(ran) == len(steps) else CONTINUE

        self.app.task("work", handler).submit()
        self.app.run(raise_on_failure=True, max_duration=5_000)
        return ran

    @property
    def touches(self):
        return self.controller.post_touch_down.call_count

    def test_passive_ticks_are_thinned_out(self):
        self.guard()
        self.run_frames(*(lambda tick: None,) * 5)
        self.assertEqual([("popup", 1)], self.seen)

    def test_skipped_guard_checks_the_frame_once_before_its_first_input(self):
        self.guard()
        self.run_frames(lambda tick: None, lambda tick: (tick.click((1, 1)), tick.click((2, 2))))
        self.assertEqual([("popup", 1), ("popup", 2)], self.seen)
        self.assertEqual(2, self.touches)

    def test_plain_cadence_keeps_its_meaning(self):
        self.guard(before_input=False)
        self.run_frames(lambda tick: None, lambda tick: tick.click((1, 1)))
        self.assertEqual([("popup", 1)], self.seen)
        self.assertEqual(1, self.touches)

    def test_popup_on_the_current_frame_drops_the_input_and_the_rest_of_the_handler(self):
        self.guard()
        self.decisions[2] = GuardResult.HANDLED
        after = []

        def tap(tick):
            tick.click_area((1, 1, 4, 4))
            after.append("reached")

        ran = self.run_frames(lambda tick: None, tap, lambda tick: None)
        self.assertEqual([1, 2, 3], ran)
        self.assertEqual([], after)
        self.assertEqual(0, self.touches)

    def test_guard_may_click_while_dropping_the_input(self):
        self.guard()
        self.decisions[2] = lambda tick: tick.click((9, 9)) and GuardResult.HANDLED
        self.run_frames(lambda tick: None, lambda tick: tick.click((1, 1)), lambda tick: None)
        self.controller.post_touch_down.assert_called_once_with(9, 9)

    def test_guard_stays_on_duty_until_it_ignores(self):
        self.guard(max_consecutive=None)
        self.decisions.update({1: GuardResult.HOLD, 2: GuardResult.HOLD, 3: GuardResult.HOLD})
        ran = self.run_frames(lambda tick: None, lambda tick: None)
        self.assertEqual([4, 5], ran)
        self.assertEqual([1, 2, 3, 4], [frame for _, frame in self.seen])

    def test_hold_from_a_dropped_input_freezes_the_task_clock(self):
        self.guard(max_consecutive=None)
        self.decisions[2] = GuardResult.HOLD
        self.run_frames(lambda tick: None, lambda tick: tick.click((1, 1)),
                        lambda tick: self.assertFalse(tick.context._guard_held))

    def test_hold_interval_paces_only_held_ticks(self):
        self.guard(max_consecutive=None, hold_interval=40)
        self.decisions.update({1: GuardResult.HOLD, 2: GuardResult.HOLD, 3: GuardResult.HANDLED})
        started = monotonic()
        self.assertEqual([4, 5], self.run_frames(lambda tick: None, lambda tick: None))
        self.assertGreaterEqual(monotonic() - started, 0.08)
        self.assertEqual([1, 2, 3, 4], [frame for _, frame in self.seen])

    def test_lower_guard_input_waits_for_a_skipped_higher_guard(self):
        self.guard("connection", priority=100)
        self.app.guard("dismiss", lambda tick: tick.click((5, 5)) and GuardResult.IGNORE, priority=1)
        self.decisions[2] = GuardResult.HANDLED
        self.run_frames(lambda tick: None, lambda tick: None)
        self.assertEqual([1, 2, 3], [frame for _, frame in self.seen])
        self.assertEqual(2, self.touches)  # Frames 1 and 3; the higher guard claimed frame 2.

    def test_abort_before_input_fails_the_task_without_touching(self):
        self.guard()
        self.decisions[2] = GuardResult.abort("full")
        with self.assertRaises(TaskFailedError) as caught:
            self.run_frames(lambda tick: None, lambda tick: tick.click((1, 1)))
        self.assertIsInstance(caught.exception.failures[0].error, GuardAbortError)
        self.assertEqual(0, self.touches)
        self.assertIsNone(self.runtime._before_input)

    def test_runtime_reports_the_time_since_the_last_input(self):
        self.assertIsNone(self.runtime.seconds_since_input())
        self.runtime.click((1, 1))
        self.assertLess(self.runtime.seconds_since_input(), 1)

    def test_blocked_input_does_not_consult_guards(self):
        self.guard()
        self.runtime.input_gate = lambda: False
        self.run_frames(lambda tick: None, lambda tick: self.assertFalse(tick.click((1, 1))))
        self.assertEqual([("popup", 1)], self.seen)


if __name__ == "__main__":
    unittest.main()
