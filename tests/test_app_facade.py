from __future__ import annotations

import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from maaplus import (App, CONTINUE, DONE, Guard, GuardResult, MatchResult, Scheduler, Task,
                     TaskFailedError, TaskHandle, TaskStatus)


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


class AppFailureTests(unittest.TestCase):
    def test_opt_in_raises_aggregate_after_independent_tasks_finish(self) -> None:
        app = App.from_runtime(FakeRuntime())
        first_error = ValueError("first problem")
        second_error = RuntimeError("second problem")

        def fail(error):
            def handler(tick):
                raise error
            return handler

        first = app.task("first", fail(first_error)).submit()
        second = app.task("second", fail(second_error), retries=1).submit()
        good = app.task("good", lambda tick: DONE).submit()
        with self.assertRaises(TaskFailedError) as caught:
            app.run(raise_on_failure=True)
        error = caught.exception
        self.assertEqual(error.failures, app.failures)
        self.assertEqual(error.failures, (first.failure, second.failure))
        self.assertIs(error.__cause__, first_error)
        self.assertIn("first", str(error))
        self.assertIn("second problem", str(error))
        self.assertEqual(second.failure.attempts, 2)
        self.assertEqual(good.status, TaskStatus.DONE)
        self.assertEqual(good.last_execution.result, DONE)
        self.assertFalse(app.running)
        self.assertIs(good.raise_for_failure(), good)
        with self.assertRaises(TaskFailedError) as caught:
            second.raise_for_failure()
        self.assertEqual(caught.exception.failures, (second.failure,))
        self.assertIs(caught.exception.__cause__, second_error)

    def test_default_run_retains_failure_until_resume_and_success(self) -> None:
        app = App.from_runtime(FakeRuntime())
        calls = 0

        def flaky(tick):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ValueError("bad")
            return DONE

        handle = app.task("flaky", flaky).submit()
        self.assertIsNone(app.run())
        with self.assertRaises(TaskFailedError):
            app.raise_for_failures()
        handle.resume()
        app.run(raise_on_failure=True)
        self.assertEqual(app.failures, ())
        self.assertIsNone(app.raise_for_failures())
        self.assertIs(handle.raise_for_failure(), handle)

    def test_recovered_retry_is_not_a_terminal_failure(self) -> None:
        app = App.from_runtime(FakeRuntime())
        calls = 0

        def flaky(tick):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ValueError("temporary")
            return DONE

        handle = app.task("retry", flaky, retries=1).submit()
        app.run(raise_on_failure=True)
        self.assertEqual(app.failures, ())
        self.assertIs(handle.raise_for_failure(), handle)
        self.assertEqual(handle.last_execution.attempts, 2)


class AppRegistrationTests(unittest.TestCase):
    def test_remove_cancels_work_and_releases_the_name(self) -> None:
        app = App.from_runtime(FakeRuntime())
        called = []
        handle = app.task("temporary", lambda tick: called.append("old") or DONE).submit().every(100)
        registry = app.tasks
        self.assertTrue(app.remove_task("temporary"))
        self.assertNotIn("temporary", registry)
        self.assertIs(handle.status, TaskStatus.CANCELLED)
        self.assertFalse(app.remove_task("temporary"))
        app.task("temporary", lambda tick: called.append("new") or DONE).submit()
        app.run(raise_on_failure=True)
        self.assertEqual(called, ["new"])

    def test_remove_current_task_is_cooperative(self) -> None:
        app = App.from_runtime(FakeRuntime())
        called = []

        def handler(tick):
            self.assertTrue(app.remove_task("temporary"))
            called.append("finished tick")
            return CONTINUE

        handle = app.task("temporary", handler).submit()
        app.run()
        self.assertEqual(called, ["finished tick"])
        self.assertEqual(dict(app.tasks), {})
        self.assertIs(handle.status, TaskStatus.CANCELLED)

    def test_registry_is_read_only_live_and_ordered_and_rejects_duplicates(self) -> None:
        app = App.from_runtime(FakeRuntime())
        registry = app.tasks
        first = app.task("first", lambda tick: DONE)
        second = app.task("second", lambda tick: DONE)
        self.assertEqual(list(registry), ["first", "second"])
        self.assertIs(registry["first"], first)
        self.assertIs(registry["second"], second)
        with self.assertRaises(TypeError):
            registry["third"] = first
        with self.assertRaises(AttributeError):
            app.tasks = {}
        first.cancel()
        with self.assertRaisesRegex(ValueError, "already registered"):
            app.task("first", lambda tick: DONE)
        self.assertIs(app.tasks["first"], first)

    def test_failed_registration_does_not_reserve_name_and_core_names_are_unrestricted(self) -> None:
        app = App.from_runtime(FakeRuntime())
        with self.assertRaises(ValueError):
            app.task("work", lambda tick: DONE, context="missing-navigator")
        self.assertEqual(dict(app.tasks), {})
        app.task("work", lambda tick: DONE)
        scheduler = Scheduler(FakeRuntime())
        tasks = [Task("same", lambda tick: DONE) for _ in range(2)]
        for task in tasks:
            scheduler.submit(task)
        scheduler.run()
        self.assertTrue(all(scheduler.status(task) is TaskStatus.DONE for task in tasks))

    def test_task_and_guard_decorators_keep_options_and_return_registered_objects(self) -> None:
        navigator = SimpleNamespace(ensure=lambda target, tick: True)
        app = App.from_runtime(FakeRuntime(), navigator=navigator)
        called = []

        @app.guard("notice", priority=100, max_consecutive=5,
                   cadence=timedelta(milliseconds=2), cooldown=timedelta(milliseconds=3))
        def notice(tick):
            called.append("guard")
            return GuardResult.IGNORE

        @app.task("login", priority=10, context="home", timeout=timedelta(seconds=1),
                  retries=2, retry_delay=timedelta(milliseconds=3), continue_recurring=True,
                  navigation_max_steps=5, navigation_timeout=timedelta(milliseconds=100),
                  yield_on_wait=True)
        def login(tick):
            called.append("task")
            return DONE

        self.assertIsInstance(login, TaskHandle)
        self.assertIsInstance(notice, Guard)
        self.assertIs(app.tasks["login"], login)
        self.assertIn(notice, app.scheduler.guards)
        self.assertEqual((notice.priority, notice.cadence, notice.cooldown, notice.max_consecutive),
                         (100, 2, 3, 5))
        task = login.task
        self.assertEqual((task.priority, task.timeout, task.retries, task.retry_delay), (10, 1000, 2, 3))
        self.assertTrue(task.continue_recurring)
        self.assertEqual((task.handler.target, task.handler.max_steps, task.handler.timeout),
                         ("home", 5, 100))
        self.assertTrue(task.handler.yield_on_wait)
        login.submit()
        app.run(raise_on_failure=True)
        self.assertEqual(called, ["guard", "task"])

    def test_deferred_decorators_check_duplicates_at_registration(self) -> None:
        app = App.from_runtime(FakeRuntime())
        task_decorator = app.task("same")
        app.task("same", lambda tick: DONE)
        with self.assertRaises(ValueError):
            task_decorator(lambda tick: DONE)
        guard_decorator = app.guard("notice")
        app.guard("notice", lambda tick: False)
        with self.assertRaises(ValueError):
            guard_decorator(lambda tick: False)


