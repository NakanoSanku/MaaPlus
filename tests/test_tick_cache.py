from __future__ import annotations

import unittest
from dataclasses import FrozenInstanceError, fields
from types import SimpleNamespace
from unittest.mock import patch

from maa.pipeline import JOCR, JTemplateMatch
from maaplus import App, DONE, ExecutionContext, MatchResult, Tick, routed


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


class TickPolishTests(unittest.TestCase):
    def test_detached_context_state_alias_and_explicit_execution(self) -> None:
        runtime = FakeRuntime()
        first = Tick(runtime, object())
        second = Tick(runtime, object())
        self.assertIsInstance(first.context, ExecutionContext)
        self.assertEqual(first.context.task_name, "<detached>")
        first.state["visited"] = True
        self.assertIs(first.state, first.context.state)
        self.assertEqual(second.state, {})
        execution = ExecutionContext("explicit")
        self.assertIs(Tick(runtime, object(), execution=execution).context, execution)
        self.assertIsInstance(Tick(runtime, object(), execution=None).context, ExecutionContext)

    def test_routing_is_rechecked_for_each_detached_tick_and_duck_typed_tick(self) -> None:
        calls = []
        navigator = SimpleNamespace(ensure=lambda target, tick: calls.append(target) or True)
        handler = routed(lambda tick: DONE, target="scene", navigator=navigator)
        for tick in (Tick(FakeRuntime(), object()), Tick(FakeRuntime(), object()), SimpleNamespace()):
            self.assertIs(handler(tick), DONE)
        self.assertEqual(calls, ["scene"] * 3)

    def test_identity_cache_refresh_labels_and_tick_isolation(self) -> None:
        runtime = FakeRuntime()
        image = object()
        locator = JTemplateMatch(template=["marker.png"])
        equivalent = JTemplateMatch(template=["marker.png"])
        tick = Tick(runtime, image)
        first = tick.match(locator, label="first")
        self.assertIs(tick.match(locator, label="cached"), first)
        self.assertEqual(len(runtime.matches), 1)
        self.assertIsNot(tick.match(equivalent), first)
        refreshed = tick.match(locator, fresh=True, label="refresh")
        self.assertIsNot(refreshed, first)
        self.assertIs(tick.match(locator), refreshed)
        self.assertIsNot(Tick(runtime, image).match(locator), refreshed)
        self.assertEqual(len(runtime.matches), 4)
        self.assertTrue(all(call[1] is image for call in runtime.matches))
        self.assertIs(tick._matches[id(locator)][0], locator)

    def test_cache_does_not_change_dataclass_comparison_repr_or_frozen_slots(self) -> None:
        runtime = FakeRuntime()
        image = object()
        context = ExecutionContext("shared")
        first = Tick(runtime, image, context)
        second = Tick(runtime, image, context)
        original_repr = repr(first)
        first.match(JOCR(expected=["notice"]))
        self.assertEqual(first, second)
        self.assertEqual(repr(first), original_repr)
        cache = next(item for item in fields(Tick) if item.name == "_matches")
        self.assertFalse(cache.compare)
        self.assertFalse(cache.repr)
        self.assertFalse(hasattr(first, "__dict__"))
        with self.assertRaises(FrozenInstanceError):
            first.image = object()

    def test_failed_recognition_is_not_cached(self) -> None:
        runtime = FakeRuntime()
        tick = Tick(runtime, object())
        locator = JOCR(expected=["notice"])
        with patch.object(runtime, "match", side_effect=RuntimeError("failed")):
            with self.assertRaises(RuntimeError):
                tick.match(locator)
        self.assertIsInstance(tick.match(locator), MatchResult)

    def test_navigator_and_handler_reuse_a_successful_recognition(self) -> None:
        runtime = FakeRuntime()
        locator = JTemplateMatch(template=["marker.png"])
        result = MatchResult(SimpleNamespace(hit=True, box=(1, 2, 3, 4)))
        navigator = SimpleNamespace(ensure=lambda target, tick: bool(tick.match(locator)))
        app = App.from_runtime(runtime, navigator=navigator)
        seen = []
        app.task("work", lambda tick: seen.append(tick.match(locator)) or DONE, context="home").submit()
        with patch.object(runtime, "match", return_value=result) as match:
            app.run(raise_on_failure=True)
        self.assertEqual(match.call_count, 1)
        self.assertIs(seen[0], result)


