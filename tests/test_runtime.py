import unittest
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
from maa.pipeline import JDirectHit

from maaplus import Debug, MaaRuntimeError, Runtime, Tick, UI, locator_name
from maaplus.vision import PixelPattern


class TestUI(UI):
    PAIR = PixelPattern((0, 0, 12, 12), ((0, 0, 0xFF00FF), (-2, 1, 0x345678)), 0)


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tasker = Mock()
        self.controller = Mock()
        self.runtime = Runtime(tasker=self.tasker, controller=self.controller, resource=object())
        self.frame = np.zeros((16, 16, 3), dtype=np.uint8)
        self.frame[5, 6] = (255, 0, 255)
        self.frame[6, 4] = (120, 86, 52)

    def test_local_match_caches_and_records_hits_misses_and_anchor(self):
        with TemporaryDirectory() as folder:
            debug = self.runtime.debug = Debug(folder, save="on_failure")
            tick = Tick(self.runtime, self.frame)
            pattern = TestUI.PAIR
            self.assertEqual("TestUI.PAIR", locator_name(pattern))
            self.assertEqual((6, 5), pattern.locate(tick))
            hit = tick.match(pattern)
            self.assertIs(hit, tick.match(pattern))
            self.assertEqual(((4, 5, 3, 2),), hit.boxes)
            self.assertTrue(tick.active)
            self.assertEqual(1, debug.pending)
            other = Tick(self.runtime, np.zeros_like(self.frame), tick.context)
            self.assertFalse(other.match(pattern))
            self.assertFalse(other.active)
            self.assertEqual(2, len(debug.flush()))
            self.tasker.post_recognition.assert_not_called()

    def test_click_first_stops_on_cooling_hit_and_miss_resets_cooldown(self):
        tick = Tick(self.runtime, self.frame)
        target = (5, 5, 4, 4)
        self.assertTrue(tick.click_on(TestUI.PAIR, target=target, cooldown=10_000))
        self.controller.post_touch_down.assert_called_once_with(7, 7)
        other = PixelPattern((0, 0, 12, 12), ((0, 0, 0xFF00FF),), 0)
        self.assertFalse(tick.click_first(TestUI.PAIR, other))
        self.assertFalse(Tick(self.runtime, np.zeros_like(self.frame), tick.context).click_on(TestUI.PAIR))
        self.assertTrue(tick.click_first(TestUI.PAIR, other))
        self.assertEqual(2, self.controller.post_touch_down.call_count)

    def test_bad_patterns_fail_at_construction(self):
        for samples, tolerance in (((), 1), (((0, 0, -1),), 1), (((0, 0, 1),), -1), (((0, 0, 1),), 256)):
            with self.subTest(samples=samples, tolerance=tolerance), self.assertRaises(ValueError):
                PixelPattern((0, 0, 1, 1), samples, tolerance)

    def test_failed_capture_or_touch_is_distinguishable_from_a_task_error(self):
        self.assertTrue(issubclass(MaaRuntimeError, RuntimeError))
        self.controller.post_screencap.return_value.wait.return_value.succeeded = False
        with self.assertRaises(MaaRuntimeError):
            self.runtime.screenshot()
        self.controller.post_touch_down.return_value.wait.return_value.succeeded = False
        with self.assertRaises(MaaRuntimeError):
            self.runtime.click((3, 4), duration=0)
        self.controller.post_touch_up.assert_not_called()

    def test_failed_recognition_and_a_successful_miss_have_different_outcomes(self):
        job = self.tasker.post_recognition.return_value.wait.return_value
        for succeeded, detail in ((False, None), (True, None), (True, SimpleNamespace(nodes=[]))):
            with self.subTest(succeeded=succeeded, detail=detail):
                job.succeeded, job.get.return_value = succeeded, detail
                with self.assertRaises(MaaRuntimeError):
                    self.runtime.match(JDirectHit(), self.frame)
        miss = SimpleNamespace(hit=False, box=None)
        job.get.return_value = SimpleNamespace(nodes=[SimpleNamespace(recognition=miss)])
        self.assertFalse(self.runtime.match(JDirectHit(), self.frame))

    def test_replace_commits_after_bind_and_closes_previous_once(self):
        replacement = Mock()
        self.tasker.bind.side_effect = [False, True, True]
        with self.assertRaises(MaaRuntimeError):
            self.runtime.replace_controller(replacement)
        self.assertIs(self.controller, self.runtime.controller)
        self.controller.close.assert_not_called()
        self.runtime.replace_controller(replacement)
        self.runtime.replace_controller(replacement)
        self.controller.close.assert_called_once()
        replacement.close.assert_not_called()

    def test_key_and_text_input_use_runtime_and_mark_activity(self):
        tick = Tick(self.runtime, self.frame)
        tick.click_key(4)
        self.assertTrue(tick.active)
        self.controller.post_click_key.assert_called_once_with(4)
        tick = Tick(self.runtime, self.frame)
        tick.input_text("test")
        self.assertTrue(tick.active)
        self.controller.post_input_text.assert_called_once_with("test")
        self.controller.post_input_text.return_value.wait.return_value.succeeded = False
        with self.assertRaises(MaaRuntimeError) as failed:
            tick.input_text("private text")
        self.assertNotIn("private text", str(failed.exception))

    def test_app_control_exposes_jobs_and_propagates_failure(self):
        job = self.controller.post_stop_app.return_value
        self.assertIs(job, self.runtime.post_stop_app("app"))
        job.wait.return_value = SimpleNamespace(succeeded=False)
        with self.assertRaises(MaaRuntimeError):
            self.runtime.stop_app("app")
        self.runtime.start_app("app")
        self.controller.post_start_app.assert_called_once_with("app")
