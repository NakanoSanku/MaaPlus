from __future__ import annotations

import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from maaplus import App, DONE, MatchResult, Scheduler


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


class DurationTests(unittest.TestCase):
    def test_public_duration_helper_preserves_rounding_and_validation(self) -> None:
        from maaplus import timing

        self.assertEqual(timing.milliseconds(timedelta(microseconds=1500)), 2)
        self.assertEqual(timing.milliseconds(timedelta(microseconds=499)), 0)
        self.assertEqual(timing.milliseconds(12, name="wait", positive=True), 12)
        with self.assertRaisesRegex(ValueError, "wait"):
            timing.milliseconds(timedelta(microseconds=499), name="wait", positive=True)
        for value in (True, 1.5, "1", -1, timedelta(microseconds=-1)):
            with self.assertRaises((TypeError, ValueError)):
                timing.milliseconds(value)

    def test_facade_converts_all_durations_to_integer_milliseconds(self) -> None:
        app = App.from_runtime(FakeRuntime(), navigator=SimpleNamespace(ensure=lambda target, tick: True))
        handle = app.task("work", lambda tick: DONE, context="home",
                          timeout=timedelta(seconds=2), retry_delay=timedelta(microseconds=1500),
                          navigation_timeout=timedelta(microseconds=1499))
        self.assertEqual(handle.task.timeout, 2000)
        self.assertEqual(handle.task.retry_delay, 2)
        self.assertEqual(handle.task.handler.timeout, 1)
        guard = app.guard("notice", lambda tick: False, cadence=timedelta(microseconds=500),
                          cooldown=timedelta(microseconds=499))
        self.assertEqual((guard.cadence, guard.cooldown), (1, 0))
        with patch.object(Scheduler, "after") as after:
            self.assertIs(handle.after(timedelta(microseconds=2500)), handle)
            after.assert_called_once_with(handle.task, delay=3)
        with patch.object(Scheduler, "every") as every:
            self.assertIs(handle.every(timedelta(hours=1)), handle)
            every.assert_called_once_with(handle.task, interval=3_600_000)
        with patch.object(Scheduler, "run") as run:
            app.run(interval=timedelta(microseconds=1500))
            run.assert_called_once_with(interval=2, on_started=None)
        with patch.object(Scheduler, "watch_idle") as watch:
            app.watch_idle(timedelta(seconds=1))
            watch.assert_called_once_with(1000)

    def test_invalid_durations_are_rejected_at_every_facade_entry(self) -> None:
        app = App.from_runtime(FakeRuntime())
        handle = app.task("work", lambda tick: DONE)
        operations = (
            lambda value: handle.after(value),
            lambda value: handle.every(value),
            lambda value: app.task("new", lambda tick: DONE, timeout=value),
            lambda value: app.task("new", lambda tick: DONE, retry_delay=value),
            lambda value: app.task("new", lambda tick: DONE, navigation_timeout=value),
            lambda value: app.guard("notice", lambda tick: False, cadence=value),
            lambda value: app.guard("notice", lambda tick: False, cooldown=value),
            lambda value: app.run(interval=value),
            lambda value: app.watch_idle(value),
        )
        for operation in operations:
            for value in (True, False, -1, timedelta(microseconds=-1), 1.5, "100"):
                with self.subTest(operation=operation, value=value):
                    with self.assertRaises((TypeError, ValueError)):
                        operation(value)

    def test_zero_rules_apply_after_rounding_and_optional_deadlines_remain_optional(self) -> None:
        app = App.from_runtime(FakeRuntime())
        handle = app.task("work", lambda tick: DONE, timeout=None, navigation_timeout=None,
                          retry_delay=timedelta())
        self.assertIsNone(handle.task.timeout)
        self.assertEqual(handle.task.retry_delay, 0)
        self.assertIs(handle.after(timedelta(microseconds=499)), handle)
        guard = app.guard("notice", lambda tick: False, cadence=timedelta(), cooldown=timedelta())
        self.assertEqual((guard.cadence, guard.cooldown), (0, 0))
        for value in (0, timedelta(), timedelta(microseconds=499)):
            for operation in (
                handle.every, app.watch_idle,
                lambda value: app.task("zero", lambda tick: DONE, timeout=value),
                lambda value: app.task("zero", lambda tick: DONE, navigation_timeout=value),
            ):
                with self.subTest(value=value, operation=operation):
                    with self.assertRaises(ValueError):
                        operation(value)


