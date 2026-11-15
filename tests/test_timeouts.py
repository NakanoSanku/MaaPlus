from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from maaplus import (CONTINUE, DONE, YIELD, ExecutionContext, MatchResult, Scheduler,
                     Task, TaskTimeoutError)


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


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def advance(self, milliseconds: int) -> None:
        self.now += milliseconds / 1000


class TimeoutOwnershipTests(unittest.TestCase):
    def test_stop_excludes_time_until_a_later_run(self) -> None:
        clock = FakeClock()
        scheduler = Scheduler(FakeRuntime())
        seen = []

        def handler(tick):
            seen.append(tick.context)
            clock.advance(25)
            if len(seen) == 1:
                scheduler.stop()
                return CONTINUE
            return DONE

        task = Task("stopped", handler, timeout=100)
        scheduler.submit(task)
        factory = lambda **kwargs: ExecutionContext(**kwargs, started_monotonic=clock.now)
        with patch("maaplus.scheduler.monotonic", lambda: clock.now):
            with patch("maaplus.scheduler.ExecutionContext", side_effect=factory):
                scheduler.run()
                clock.advance(10_000)
                scheduler.run()
        self.assertEqual(scheduler.failures, ())
        self.assertIs(seen[0], seen[1])
        self.assertAlmostEqual(seen[0].elapsed_ms(clock.now), 50)

    def test_preemption_and_nested_pause_exclude_time_but_preserve_start(self) -> None:
        clock = FakeClock()
        scheduler = Scheduler(FakeRuntime())
        contexts = []

        def urgent(tick):
            clock.advance(100)
            scheduler.pause()
            clock.advance(300)
            scheduler.pause()
            scheduler.resume()
            clock.advance(200)
            return DONE

        high = Task("urgent", urgent, priority=10, timeout=400)

        def background(tick):
            contexts.append(tick.context)
            clock.advance(50)
            if len(contexts) == 1:
                scheduler.submit(high)
                return YIELD
            return DONE

        low = Task("background", background, timeout=200)
        scheduler.submit(low)
        factory = lambda **kwargs: ExecutionContext(**kwargs, started_monotonic=clock.now)
        with patch("maaplus.scheduler.monotonic", lambda: clock.now):
            with patch("maaplus.scheduler.ExecutionContext", side_effect=factory):
                scheduler.run()

        self.assertEqual(scheduler.failures, ())
        self.assertEqual(len(contexts), 2)
        self.assertIs(contexts[0], contexts[1])
        self.assertEqual(contexts[0].started_monotonic, 0)
        self.assertAlmostEqual(contexts[0].elapsed_ms(clock.now), 100)

    def test_pause_during_handler_and_active_timeout_are_cooperative(self) -> None:
        clock = FakeClock()
        scheduler = Scheduler(FakeRuntime())
        seen = []

        def handler(tick):
            seen.append(tick.context)
            if len(seen) == 1:
                clock.advance(75)
                scheduler.pause()
                clock.advance(300)
                scheduler.resume()
                scheduler.resume()
                return CONTINUE
            clock.advance(150)
            return DONE

        task = Task("timed", handler, timeout=200)
        scheduler.submit(task)
        factory = lambda **kwargs: ExecutionContext(**kwargs, started_monotonic=clock.now)
        with patch("maaplus.scheduler.monotonic", lambda: clock.now):
            with patch("maaplus.scheduler.ExecutionContext", side_effect=factory):
                scheduler.run()
        self.assertEqual(len(seen), 2)
        self.assertIsInstance(scheduler.failure(task).error, TaskTimeoutError)
        self.assertAlmostEqual(seen[0].elapsed_ms(clock.now), 225)

    def test_execution_context_exclusion_is_idempotent_and_freezes_elapsed(self) -> None:
        context = ExecutionContext("timed", started_monotonic=10.0)
        started_at = context.started_at
        context.suspend_timeout(10.1)
        context.suspend_timeout(10.2)
        self.assertAlmostEqual(context.elapsed_ms(11.0), 100)
        context.resume_timeout(11.0)
        context.resume_timeout(11.1)
        self.assertAlmostEqual(context.elapsed_ms(11.1), 200)
        self.assertIs(context.started_at, started_at)
        self.assertEqual(context.started_monotonic, 10.0)


