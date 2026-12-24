import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
from maa.pipeline import JTemplateMatch

from maaplus import Button, ClickStatus, Runtime, Tick
from maaplus.runtime import MatchResult

SPOT = SimpleNamespace(match_frame=lambda image: (4, 4, 2, 2))
AREA = (1, 1, 2, 2)


class InputGateTests(unittest.TestCase):
    def setUp(self):
        self.open = False
        self.controller = Mock()
        self.runtime = Runtime(tasker=Mock(), controller=self.controller, input_gate=lambda: self.open)
        self.tick = Tick(self.runtime, np.zeros((16, 16, 3), dtype=np.uint8))

    def test_a_gated_press_is_not_a_click_and_keeps_the_cooldown_ready(self):
        for button in (Button(SPOT, cooldown_ms=10_000), Button(SPOT, AREA, 10_000, key="fixed")):
            with self.subTest(target=button.target):
                self.open = False
                self.assertFalse(button.press(self.tick, self.tick.match(SPOT)))
                self.assertIs(ClickStatus.COOLING, self.tick.click_on(button))
                self.assertIs(ClickStatus.COOLING, self.tick.click_first(button))
                self.controller.post_touch_down.assert_not_called()
                self.open = True
                self.assertIs(ClickStatus.CLICKED, self.tick.click_on(button))
                self.assertIs(ClickStatus.COOLING, self.tick.click_on(button))
                self.controller.post_touch_down.assert_called_once()
                self.controller.reset_mock()

    def test_only_a_hit_without_a_box_is_an_error(self):
        boxless = MatchResult(SimpleNamespace(hit=True, box=None), self.runtime.click_area)
        self.open = True
        self.assertFalse(boxless.click())
        with self.assertRaises(RuntimeError):
            Button(JTemplateMatch(template=["x.png"])).press(self.tick, boxless)
        self.assertTrue(Button(JTemplateMatch(template=["x.png"]), AREA).press(self.tick, boxless))

    def test_an_input_cancelled_by_a_guard_leaves_a_backoff_where_it_was(self):
        class Intercepted(Exception):
            pass

        steps = (0, 10_000)
        self.assertTrue(self.tick.paced("tap", steps, lambda: True))
        with self.assertRaises(Intercepted):
            self.tick.paced("tap", steps, Mock(side_effect=Intercepted))
        self.assertFalse(self.tick.paced("tap", steps, lambda: False))
        self.assertTrue(self.tick.paced("tap", steps, lambda: True))
        self.assertFalse(self.tick.paced("tap", steps, lambda: True))

    def test_every_raw_input_reports_whether_it_was_sent(self):
        sends = (
            lambda: self.tick.click((1, 1)), lambda: self.tick.click_area(AREA),
            lambda: self.tick.match(SPOT).click(), lambda: self.tick.swipe(((1, 1), (9, 9)), duration=20),
            lambda: self.tick.click_key(4), lambda: self.tick.input_text("a"),
        )
        self.assertEqual([False] * len(sends), [send() for send in sends])
        self.assertEqual([], self.controller.method_calls)
        self.open = True
        self.assertEqual([True] * len(sends), [send() for send in sends])

    def test_idle_time_starts_over_with_each_input_that_is_sent(self):
        self.assertEqual(float("inf"), self.tick.idle_ms)
        self.tick.click((1, 1))  # Held back by the gate.
        self.assertEqual(float("inf"), self.tick.idle_ms)
        self.open = True
        self.tick.click((1, 1))
        self.assertLess(self.tick.idle_ms, 1_000)

    def test_a_swipe_cut_short_is_not_complete_but_lets_go(self):
        self.open = True
        self.controller.post_touch_down.side_effect = lambda *_: (setattr(self, "open", False), Mock())[1]
        self.assertFalse(self.tick.swipe(((1, 1), (9, 9)), duration=20))
        self.controller.post_touch_up.assert_called_once()


if __name__ == "__main__":
    unittest.main()
