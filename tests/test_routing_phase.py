import unittest
from dataclasses import dataclass
from enum import Enum, auto

import numpy as np
from maa.pipeline import JTemplateMatch

from maaplus import CONTINUE, GraphNavigator, NavigationError, NavigationState, PhaseState
from maaplus.routing import routed
from maaplus.testing import FakeTick

HOME, HUB, STAGE, BATTLE, GO, ENTER = (
    JTemplateMatch(template=[f"{name}.png"]) for name in ("home", "hub", "stage", "battle", "go", "enter")
)
WAITING, READY = NavigationState.WAITING, NavigationState.READY


class Phase(Enum):
    IDLE = auto()
    WORK = auto()


@dataclass(slots=True)
class Work(PhaseState[Phase]):
    phase: Phase = Phase.IDLE
    entered: tuple = ()

    def on_enter(self, phase, tick):
        self.entered += ((phase, tick.elapsed_ms()),)


class RoutingPhaseTests(unittest.TestCase):
    def setUp(self):
        self.nav = (
            GraphNavigator[str](settle_ms=100, scene_stall_timeout=1_000)
            .scene("home", HOME).scene("hub", HUB).scene("stage", STAGE).scene("battle", BATTLE)
            .link("home", "hub", GO).link("hub", "stage", ENTER)
        )
        self.tick = FakeTick()

    def show(self, *hits, after=0):
        self.tick.advance(after, hits=hits)
        return self.tick

    def test_an_action_that_did_nothing_looks_again_without_a_cooldown(self):
        calls, results = [], [False, False, True, None]

        def look(tick):
            calls.append(tick.elapsed_ms())
            return results[len(calls) - 1]

        nav = (GraphNavigator[str](action_cooldown=1_000).scene("home", HOME).scene("hub", HUB)
               .link("home", "hub", look))
        for _ in range(16):
            nav.ensure("hub", self.show(HOME, after=100))
        self.assertEqual([100, 200, 300, 1_300], calls)

    def test_a_page_at_rest_is_acted_on_before_the_settle_time(self):
        def page(level):
            return np.full((720, 1280, 3), level, np.uint8)

        nav = GraphNavigator[str](settle_ms=250).scene("home", HOME).scene("hub", HUB).link("home", "hub", GO)
        for levels, taps in (((90,), 0), ((90, 90), 1), ((40, 90), 0), ((40, 90, 90), 1)):
            with self.subTest(levels=levels):
                tick = FakeTick(hits=[HOME, GO])
                for level in levels:
                    nav.ensure("hub", tick.advance(60, image=page(level)))
                self.assertEqual(taps, len(tick.clicks))

    def test_a_tap_aimed_at_an_old_snapshot_is_withheld_once(self):
        slow = 0

        def look(tick):
            tick._now_ms += slow
            return True

        nav = GraphNavigator[str]().scene("home", look).scene("hub", HUB).link("home", "hub", GO)
        for slow, taps in ((500, [1, 2, 3]), (700, [0, 1, 1])):
            with self.subTest(slow=slow):
                tick, seen = FakeTick(), []
                for step in range(3):
                    nav.ensure("hub", tick.advance(50, hits=[GO], image=np.full((720, 1280, 3), step, np.uint8)))
                    seen.append(len(tick.clicks))
                self.assertEqual(taps, seen)

    def test_a_lost_tap_is_repeated_early_only_on_a_live_unchanged_page(self):
        nav = (GraphNavigator[str](action_cooldown=1_800, retry_ms=1_200)
               .scene("home", HOME).scene("hub", HUB).link("home", "hub", GO))
        for name, change, taps in (("alive", 80, [100, 1_300]), ("answered", 1_280, [100, 1_900]), ("frozen", 0, [100, 1_900])):
            with self.subTest(name):
                tick, seen = FakeTick(hits=[HOME, GO]), []
                for step in range(20):
                    image = np.full((720, 1280, 3), 90, np.uint8)
                    image[:, :change] += min(step, 1) * 20
                    nav.ensure("hub", tick.advance(100, image=image))
                    if len(tick.clicks) > len(seen):
                        seen.append(tick.elapsed_ms())
                self.assertEqual(taps, seen)

    def test_accepted_scene_is_ready_without_becoming_the_destination(self):
        self.assertIs(READY, self.nav.ensure("hub", self.show(STAGE), accept=("stage",)))
        self.assertIs(NavigationState.FAILED, self.nav.ensure("hub", self.settled(STAGE)))
        self.assertIs(WAITING, self.nav.ensure("hub", self.settled(HOME, GO), accept=("stage",)))
        self.assertEqual(1, len(self.tick.clicks))

    def settled(self, *hits):
        self.nav.ensure("hub", self.show(*hits), act=False)
        return self.show(*hits, after=100)

    def test_observing_neither_acts_nor_counts_towards_the_stall(self):
        for _ in range(5):
            self.assertIs(WAITING, self.nav.ensure("stage", self.show(BATTLE, after=900), act=False))
        for _ in range(5):
            self.assertIs(WAITING, self.nav.ensure("hub", self.show(HOME, GO, after=900), act=False))
        self.assertEqual([], self.tick.clicks)
        self.assertIs(READY, self.nav.ensure("hub", self.show(HUB), act=False))

    def test_new_route_does_not_inherit_the_previous_dwell_time(self):
        self.nav.ensure("hub", self.show(HOME, GO))
        self.tick.context.invalidate_route()
        self.assertIs(WAITING, self.nav.ensure("hub", self.show(HOME, GO, after=5_000)))
        with self.assertRaises(NavigationError):
            self.nav.ensure("hub", self.show(HOME, GO, after=1_001))

    def test_route_finished_by_the_application_clears_the_dwell_time(self):
        class Adapter:
            skip = False

            def ensure(adapter, target, tick):
                return READY if adapter.skip else self.nav.ensure(target, tick)

        adapter = Adapter()
        handler = routed(lambda tick: CONTINUE, target="hub", navigator=adapter)
        handler(self.show(HOME, GO))
        self.assertIsNotNone(self.tick.context.route_scene)
        adapter.skip = True
        handler(self.show(HOME, GO, after=10))
        self.assertIsNone(self.tick.context.route_scene)

    def test_unknown_pages_are_probed_less_and_less_until_one_is_recognized(self):
        nav = GraphNavigator[str](unknown_delay=(100, 400)).scene("home", HOME).scene("hub", HUB)
        nav.link("home", "hub", GO)
        handler = routed(lambda tick: CONTINUE, target="hub", navigator=nav)
        self.assertEqual([100, 400, 400], [handler(self.show(after=50)).delay_ms for _ in range(3)])
        self.assertIs(CONTINUE, handler(self.show(HOME)))
        self.assertEqual(100, handler(self.show()).delay_ms)

    def nearby(self):
        nav = GraphNavigator[str](nearby_misses=2)
        nav.scene("dialog", GO, overlay=True)
        nav.scene("stage", STAGE).scene("home", HOME).scene("hub", HUB).scene("far", BATTLE)
        nav.scene("lobby", ENTER, shared=True)
        nav.link("home", "hub", GO).link("hub", "stage", GO).link("stage", "hub", GO)
        return nav

    def test_nearby_search_checks_neighbors_then_everything_once_the_picture_rests(self):
        nav, matched = self.nearby(), []
        self.assertEqual("home", nav.detect(self.show(HOME)))
        original = self.tick._resolve_match
        self.tick._resolve_match = lambda locator, image: matched.append(locator) or original(locator, image)
        self.assertEqual("home", nav.detect(self.show(HOME)))
        self.assertNotIn(id(BATTLE), [id(item) for item in matched])
        self.assertEqual([None, "far"], [nav.detect(self.show(BATTLE)) for _ in range(2)])
        searched = []
        for _ in range(6):
            matched.clear()
            nav.detect(self.show())
            searched.append(any(item is HOME for item in matched))
        self.assertEqual([False, True, False, True, False, True], searched)

    def test_an_unknown_picture_is_searched_once_until_it_changes(self):
        nav, tick = self.nearby(), FakeTick(hits=[])
        nav.detect(tick)
        for level, after, found in ((0, 100, None), (0, 100, None), (90, 100, "far"), (90, 100, "far")):
            image = np.full((720, 1280, 3), level, np.uint8)
            self.assertEqual(found, nav.detect(tick.advance(after, hits=[BATTLE], image=image)))
        tick = FakeTick(hits=[])
        nav.detect(tick)
        self.assertEqual("far", nav.detect(tick.advance(1_000, hits=[BATTLE], image=np.zeros((720, 1280, 3), np.uint8))))

    def test_nearby_search_prefers_overlays_and_pages_registered_ahead(self):
        nav = self.nearby()
        self.assertEqual("home", nav.detect(self.show(HOME)))
        self.assertEqual("dialog", nav.detect(self.show(HOME, GO)))
        # "stage" is no neighbor of "home", but it is one of "hub" and shows the hub's marker.
        self.assertEqual("stage", nav.detect(self.show(HUB, STAGE)))
        self.assertEqual("hub", nav.detect(self.show(HUB)))

    def test_shared_marker_is_only_accepted_by_a_full_search(self):
        nav = self.nearby()
        self.assertEqual("home", nav.detect(self.show(HOME)))
        self.assertEqual([None, "lobby", "lobby", "lobby"], [nav.detect(self.show(ENTER)) for _ in range(4)])
        self.assertEqual("far", nav.detect(self.show(ENTER, BATTLE)))

    def test_nested_phase_starts_and_restarts_on_the_execution_clock(self):
        self.tick.advance(5_000)
        state = Work.start(self.tick)
        self.assertEqual(((Phase.IDLE, 5_000),), state.entered)
        self.assertEqual(0, state.elapsed_ms(self.tick))
        self.tick.advance(400)
        state.restart_clock(self.tick, since_ms=5_100)
        self.assertEqual((300, 300), (state.elapsed_ms(self.tick), state.idle_ms(self.tick)))
        self.assertEqual(1, len(state.entered))


if __name__ == "__main__":
    unittest.main()
