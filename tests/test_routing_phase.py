import unittest
from dataclasses import dataclass
from enum import Enum, auto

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
