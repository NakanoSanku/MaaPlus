import unittest

from maa.pipeline import JTemplateMatch

from maaplus import Button, ClickStatus
from maaplus.testing import FakeTick

BACK, HUD = (JTemplateMatch(template=[f"{name}.png"]) for name in ("back", "hud"))


class ActionKeyTests(unittest.TestCase):
    def test_locator_cooldown_restarts_after_a_blink(self):
        tick = FakeTick(hits=[BACK])
        self.assertTrue(tick.click_on(BACK, cooldown=1_800))
        tick.advance(100, hits=())
        self.assertIs(ClickStatus.MISSED, tick.click_on(BACK, cooldown=1_800))
        tick.advance(100, hits=[BACK])
        self.assertTrue(tick.click_on(BACK, cooldown=1_800))

    def test_key_survives_a_blink_and_is_shared_by_alternatives(self):
        tick = FakeTick(hits=[BACK])
        exits = (Button(BACK), Button(HUD, (1, 2, 3, 4)))
        self.assertTrue(tick.click_first(*exits, key="exit", cooldown=1_800))
        tick.advance(100, hits=())
        self.assertIs(ClickStatus.MISSED, tick.click_first(*exits, key="exit", cooldown=1_800))
        for hits in ([HUD], [BACK, HUD]):
            tick.advance(100, hits=hits)
            self.assertIs(ClickStatus.COOLING, tick.click_first(*exits, key="exit", cooldown=1_800))
        tick.advance(1_500, hits=[HUD])
        self.assertTrue(tick.click_first(*exits, key="exit", cooldown=1_800))
        tick.reset_cooldown("exit")
        self.assertTrue(tick.click_on(exits[1], key="exit", cooldown=1_800))

    def test_button_carries_its_own_key(self):
        tick = FakeTick(hits=[BACK, HUD])
        self.assertTrue(tick.click_on(Button(BACK, cooldown_ms=500, key="exit")))
        self.assertIs(ClickStatus.COOLING, tick.click_on(Button(HUD, cooldown_ms=500, key="exit")))


if __name__ == "__main__":
    unittest.main()
