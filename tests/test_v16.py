import threading
import unittest
from enum import Enum, auto
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
import numpy as np
from maa.pipeline import JDirectHit, JTemplateMatch

from maaplus import (
    App,
    Button,
    ClickStatus,
    CONTINUE,
    Debug,
    DONE,
    EventKind,
    GraphNavigator,
    GuardResult,
    MaaRuntimeError,
    MatchItem,
    NavigationError,
    NavigationState,
    PhaseState,
    Runtime,
    Tick,
    UI,
    current_instance,
    instance_context,
    locator_name,
)
from maaplus.testing import FakeTick, fake_match, verify_frame
from maaplus.vision import TemplatePresence, template_absent


class _SampleUI(UI):
    START = Button(JTemplateMatch(template=["start.png"], roi=(10, 20, 30, 40)), cooldown_ms=(200, 500))
    THEMES = (
        JTemplateMatch(template=["a.png"]),
        Button(JTemplateMatch(template=["b.png"])),
    )


class _Scene(Enum):
    HOME = auto()
    HUB = auto()
    MAP = auto()
    DEAD = auto()


class V16FeatureTests(unittest.TestCase):
    def test_ui_registers_buttons_and_containers(self):
        self.assertEqual("_SampleUI.START", locator_name(_SampleUI.START.locator))
        self.assertEqual("_SampleUI.THEMES[0]", locator_name(_SampleUI.THEMES[0]))
        self.assertEqual("_SampleUI.THEMES[1]", locator_name(_SampleUI.THEMES[1].locator))

    def test_click_status_tri_state_with_buttons_and_stepped_backoff(self):
        tick = FakeTick(hits=[(_SampleUI.START.locator, (10, 20, 30, 40))])
        first = tick.click_on(_SampleUI.START)
        self.assertIs(ClickStatus.CLICKED, first)
        self.assertTrue(first)
        self.assertTrue(first.matched)
        self.assertTrue(first.clicked)
        self.assertFalse(first.cooling)
        self.assertEqual(1, len(tick.clicks))

        # Cooling blocks lower-priority items in click_first and is falsy while matched=True.
        second = tick.click_first(_SampleUI.START, _SampleUI.THEMES[0])
        self.assertIs(ClickStatus.COOLING, second)
        self.assertFalse(second)
        self.assertTrue(second.matched)
        self.assertTrue(second.cooling)
        self.assertEqual(1, len(tick.clicks))

        # Advance past first step (200 ms) -> fires second step (500 ms).
        tick.advance(250)
        self.assertIs(ClickStatus.CLICKED, tick.click_on(_SampleUI.START))
        self.assertEqual(2, len(tick.clicks))

        tick.advance(300)
        self.assertIs(ClickStatus.COOLING, tick.click_on(_SampleUI.START))
        tick.advance(250)
        self.assertIs(ClickStatus.CLICKED, tick.click_on(_SampleUI.START))

        # Miss resets stepped backoff back to immediate click on next appearance.
        tick.advance(10, hits=())
        self.assertIs(ClickStatus.MISSED, tick.click_on(_SampleUI.START))
        tick.advance(10, hits=[(_SampleUI.START.locator, (10, 20, 30, 40))])
        self.assertIs(ClickStatus.CLICKED, tick.click_on(_SampleUI.START))

    def test_wall_cooldown_works_while_execution_clock_is_frozen(self):
        tick = FakeTick()
        self.assertTrue(tick.cooldown("reconnect", 80, clock="wall"))
        self.assertFalse(tick.cooldown("reconnect", 80, clock="wall"))
        sleep(0.09)
        self.assertTrue(tick.cooldown("reconnect", 80, clock="wall"))

    def test_sustained_starts_over_after_a_long_silence_only_with_max_gap(self):
        for max_gap, silence, expected in ((None, 5_000, True), (300, 300, True), (300, 301, False)):
            with self.subTest(max_gap=max_gap, silence=silence):
                tick = FakeTick()
                for _ in range(3):
                    self.assertFalse(tick.sustained("ready", True, 500, max_gap=max_gap))
                    tick.advance(100)
                tick.advance(silence - 100)
                self.assertEqual(expected, tick.sustained("ready", True, 500, max_gap=max_gap))
                tick.advance(300)
                self.assertEqual(expected, tick.sustained("ready", True, 500, max_gap=max_gap))
                tick.advance(200)
                self.assertTrue(tick.sustained("ready", True, 500, max_gap=max_gap))

    def test_steady_resets_strictly_on_none_and_sustained_tracks_elapsed_ms(self):
        tick = FakeTick()
        self.assertIsNone(tick.steady("val", "A", frames=2))
        self.assertIsNone(tick.steady("val", None, frames=2))
        self.assertIsNone(tick.steady("val", "A", frames=2))
        self.assertEqual("A", tick.steady("val", "A", frames=2))

        self.assertFalse(tick.sustained("ready", True, 500))
        tick.advance(300)
        self.assertFalse(tick.sustained("ready", True, 500))
        tick.advance(200)
        self.assertTrue(tick.sustained("ready", True, 500))
        tick.advance(100)
        self.assertFalse(tick.sustained("ready", False, 500))
        self.assertFalse(tick.sustained("ready", True, 500))

    def test_phase_state_and_fake_tick_verify_frame(self):
        tick = FakeTick(hits=[_SampleUI.THEMES[0]])
        state = tick.state_of(PhaseState)
        state.enter("scan", tick)
        tick.advance(400)
        self.assertEqual(400, state.elapsed_ms(tick))
        self.assertEqual(400, state.idle_ms(tick))
        state.progressed(tick)
        tick.advance(150)
        self.assertEqual(550, state.elapsed_ms(tick))
        self.assertEqual(150, state.idle_ms(tick))
        self.assertFalse(state.timed_out(tick, 200))
        self.assertTrue(state.timed_out(tick, 150))

        self.assertEqual([], verify_frame(tick, expect=[_SampleUI.THEMES[0]], reject=[_SampleUI.START.locator]))
        self.assertEqual(2, len(verify_frame(tick, expect=[_SampleUI.START.locator], reject=[_SampleUI.THEMES[0]])))

    def test_pause_during_capture_skips_handler_and_invalidate_route_works(self):
        events = []
        entered_capture = threading.Event()
        release_capture = threading.Event()
        calls = []

        def capture():
            if not calls:
                entered_capture.set()
                release_capture.wait(timeout=2)
            return np.zeros((16, 16, 3), dtype=np.uint8)

        runtime = SimpleNamespace(screenshot=capture, stop=Mock(), close=Mock())
        app = App.from_runtime(runtime, on_event=events.append)

        @app.task("work")
        def work(tick: Tick):
            calls.append(tick.preemption_pending)
            tick.report_progress(1, 5, "step 1")
            return DONE

        work.submit()
        worker = threading.Thread(target=app.run, kwargs={"raise_on_failure": True})
        worker.start()
        self.assertTrue(entered_capture.wait(timeout=2))
        app.pause(invalidate_route=True)
        release_capture.set()
        sleep(0.05)
        self.assertEqual([], calls)
        app.resume()
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertEqual([False], calls)
        kinds = [e.kind for e in events]
        self.assertIn(EventKind.SCHEDULER_PAUSED, kinds)
        self.assertIn(EventKind.SCHEDULER_RESUMED, kinds)
        progress_events = [e for e in events if e.kind is EventKind.TASK_PROGRESS]
        self.assertEqual(1, len(progress_events))
        self.assertEqual((1, 5, "step 1"), (progress_events[0].completed, progress_events[0].total, progress_events[0].message))

    def test_continue_wait_suppresses_stall_timeout(self):
        runtime = SimpleNamespace(screenshot=lambda: None, stop=Mock(), close=Mock())
        app = App.from_runtime(runtime)
        ticks = 0

        @app.task("waiter", stall_timeout=25)
        def waiter(tick: Tick):
            nonlocal ticks
            ticks += 1
            return DONE if ticks >= 5 else CONTINUE.wait(10)

        waiter.submit()
        app.run(raise_on_failure=True, max_duration=2_000)
        self.assertEqual(5, ticks)

    def test_runtime_on_frame_timeout_validation_and_input_gate(self):
        tasker = Mock()
        controller = Mock()
        seen = []
        allowed = True
        runtime = Runtime(
            tasker=tasker,
            controller=controller,
            resource=object(),
            screencap_timeout=50,
            on_frame=seen.append,
            input_gate=lambda: allowed,
        )
        frame = np.zeros((16, 16, 3), dtype=np.uint8)
        controller.post_screencap.return_value = SimpleNamespace(done=True, succeeded=True, get=lambda: frame)
        self.assertIs(frame, runtime.screenshot())
        self.assertEqual(1, len(seen))

        # Invalid frame shape triggers MaaRuntimeError.
        controller.post_screencap.return_value = SimpleNamespace(
            done=True, succeeded=True, get=lambda: np.zeros((0, 0, 3), dtype=np.uint8)
        )
        with self.assertRaises(MaaRuntimeError):
            runtime.screenshot()

        # Stalled screencap triggers timeout MaaRuntimeError.
        controller.post_screencap.return_value = SimpleNamespace(done=False, succeeded=False, get=lambda: frame)
        with self.assertRaises(MaaRuntimeError):
            runtime.screenshot()

        # Input gate blocks touches cleanly without calling controller.
        allowed = False
        self.assertFalse(runtime.click((5, 5), duration=10))
        controller.post_touch_down.assert_not_called()

    def test_match_result_items_and_template_presence(self):
        hit = fake_match(boxes=[(1, 2, 3, 4), (5, 6, 7, 8)], texts=["foo", "bar"], score=0.95)
        self.assertEqual(
            (MatchItem((1, 2, 3, 4), "foo", 0.95), MatchItem((5, 6, 7, 8), "bar", 0.95)),
            hit.items,
        )
        with TemporaryDirectory() as folder:
            tpl = np.zeros((12, 12, 3), dtype=np.uint8)
            tpl[2:10, 2:10] = (30, 180, 220)
            tpl[4:8, 4:8] = (200, 40, 20)
            path = Path(folder) / "btn.png"
            ok, encoded = cv2.imencode(".png", tpl)
            self.assertTrue(ok)
            path.write_bytes(encoded.tobytes())
            frame = np.zeros((64, 64, 3), dtype=np.uint8)
            frame[20:32, 30:42] = tpl
            matcher = TemplatePresence(("btn.png",), 0.9, roi=(0, 0, 64, 64), root=Path(folder))
            self.assertEqual((30, 20, 12, 12), matcher.match_frame(frame))

    def test_sure_template_misses_never_reach_maaframework(self):
        with TemporaryDirectory() as folder:
            tpl = np.random.default_rng(5).integers(0, 256, (12, 12, 3), dtype=np.uint8)
            (Path(folder) / "btn.png").write_bytes(cv2.imencode(".png", tpl)[1].tobytes())
            empty = np.zeros((240, 320, 3), dtype=np.uint8)
            shown = empty.copy()
            shown[20:32, 30:42] = tpl
            tasker = Mock()
            tasker.post_recognition.side_effect = RuntimeError("asked MaaFramework")
            runtime = Runtime(tasker=tasker, controller=Mock(), template_root=folder)
            button = JTemplateMatch(template=["btn.png"], threshold=[0.8])
            missed = runtime.match(button, empty)
            self.assertFalse(missed)
            self.assertEqual(((), None), (missed.boxes, missed.score))
            with self.assertRaisesRegex(RuntimeError, "asked MaaFramework"):
                runtime.match(button, shown)
            # The region decides as well, and an unsupported parameter is never answered here.
            self.assertFalse(runtime.match(JTemplateMatch(["btn.png"], roi=(100, 100, 90, 90), threshold=[0.8]), shown))
            for other in (JTemplateMatch(["btn.png"], threshold=[0.8], green_mask=True),
                          JTemplateMatch(["btn.png"], threshold=[0.8], method=3),
                          JTemplateMatch(["btn.png"], threshold=[0.8], roi="Previous"),
                          JTemplateMatch(["btn.png"], threshold=[0.8], roi=(-90, 0, 90, 90)),
                          JTemplateMatch(["btn.png"], threshold=[0.8], roi=(0, 0, 8, 8)),
                          JTemplateMatch(["none.png"], threshold=[0.8]),
                          JTemplateMatch(["btn.png", "btn.png"], threshold=[0.8])):
                with self.subTest(other=other):
                    self.assertFalse(template_absent(other, empty, Path(folder)))
            runtime.template_root = None
            with self.assertRaisesRegex(RuntimeError, "asked MaaFramework"):
                runtime.match(button, empty)

    def test_graph_navigator_topology_cache_and_settle(self):
        probes = []
        nav = (
            GraphNavigator[_Scene](settle_ms=100, scene_stall_timeout=500)
            .scene(_Scene.HOME, lambda t: probes.append("home") or bool(t.match(_SampleUI.THEMES[0])))
            .scene(_Scene.HUB, lambda t: probes.append("hub") or bool(t.match(_SampleUI.START.locator)))
            .scene(_Scene.MAP, lambda t: False)
            .scene(_Scene.DEAD, lambda t: False)
            .link(_Scene.HOME, _Scene.HUB, _SampleUI.THEMES[0])
            .link(_Scene.HUB, _Scene.HOME, _SampleUI.START.locator)
            .link(_Scene.HUB, _Scene.MAP, _SampleUI.START.locator)
        )
        self.assertEqual((_Scene.HOME, _Scene.MAP), nav.outgoing(_Scene.HUB))
        self.assertEqual((_Scene.HOME, _Scene.HUB, _Scene.MAP), nav.path(_Scene.HOME, _Scene.MAP))
        self.assertTrue(nav.can_reach(_Scene.HOME, _Scene.MAP))
        self.assertFalse(nav.can_reach(_Scene.DEAD, _Scene.HOME))

        tick = FakeTick(hits=[(_SampleUI.THEMES[0], (10, 10, 20, 20))])
        self.assertEqual(_Scene.HOME, nav.detect(tick))
        # Calling ensure() on the same Tick reuses cached detect() instead of re-probing.
        before = len(probes)
        self.assertEqual(NavigationState.WAITING, nav.ensure(_Scene.HUB, tick))
        self.assertEqual(before, len(probes))
        self.assertEqual(0, len(tick.clicks))  # settle_ms=100 holds click on frame 0
        tick.advance(120)
        self.assertEqual(NavigationState.WAITING, nav.ensure(_Scene.HUB, tick))
        self.assertEqual(1, len(tick.clicks))
        tick.advance(600)
        with self.assertRaises(NavigationError):
            nav.ensure(_Scene.HUB, tick)

    def test_instance_context_and_app_from_runtime_debug_scope(self):
        self.assertIsNone(current_instance())
        with instance_context("emu-1"):
            self.assertEqual("emu-1", current_instance())
        self.assertIsNone(current_instance())

        with TemporaryDirectory() as folder:
            runtime = SimpleNamespace(screenshot=lambda: None, stop=Mock(), close=Mock(), debug=None)
            scoped = Debug(folder, save="on_failure")
            seen = []
            app = App.from_runtime(runtime, owns_runtime=False, debug=scoped)
            app.task("check", lambda t: seen.append(runtime.debug) or DONE).submit()
            app.run(raise_on_failure=True)
            self.assertEqual([scoped], seen)
            self.assertIsNone(runtime.debug)
