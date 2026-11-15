from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from maaplus import App, CONTINUE, DONE, ExecutionContext, Scheduler, TaskStatus


def test_bounded_run_keeps_execution_and_excludes_time_between_runs():
    clock = SimpleNamespace(now=0.0)
    stopped = []
    app = App.from_runtime(SimpleNamespace(screenshot=object, stop=lambda: stopped.append(True)))
    seen = []

    def handler(tick):
        seen.append(tick.context)
        clock.now += 0.02
        return CONTINUE if len(seen) == 1 else DONE

    handle = app.task("work", handler, timeout=100).submit()
    factory = lambda **kw: ExecutionContext(**kw, started_monotonic=clock.now)
    with patch("maaplus.scheduler.monotonic", lambda: clock.now), \
            patch("maaplus.scheduler.ExecutionContext", side_effect=factory):
        app.run(max_duration=timedelta(milliseconds=10))
        assert handle.status is TaskStatus.PAUSED
        assert stopped == [True]
        clock.now += 50
        app.run(raise_on_failure=True)
    assert seen[0] is seen[1]
    assert handle.status is TaskStatus.DONE
    assert seen[0].elapsed_ms(clock.now) == pytest.approx(40)


@pytest.mark.parametrize("kind", ["idle", "recurring", "paused", "interval"])
def test_deadline_caps_every_scheduler_wait(kind):
    clock = SimpleNamespace(now=0.0)
    app = App.from_runtime(SimpleNamespace(screenshot=object, stop=lambda: None))
    calls = []
    handle = app.task("work", lambda tick: calls.append(True) or CONTINUE)
    if kind == "idle":
        app.watch_idle(10_000)
    elif kind == "recurring":
        handle.every(10_000)
    else:
        handle.submit()

    def wait(seconds=None):
        assert seconds is not None and 0 < seconds <= 0.1
        clock.now += seconds
        return False

    with patch("maaplus.scheduler.monotonic", lambda: clock.now), \
            patch.object(app.scheduler._condition, "wait", side_effect=wait):
        app.run(max_duration=100, interval=10_000,
                on_started=app.pause if kind == "paused" else None)
    assert not app.running
    assert calls == ([True] if kind == "interval" else [])
    if kind == "recurring":
        assert handle.status is TaskStatus.PENDING


def test_zero_duration_and_validation():
    app = App.from_runtime(SimpleNamespace(screenshot=object, stop=lambda: None))
    seen = []
    app.task("work", lambda tick: seen.append(True) or DONE).submit()
    app.run(max_duration=0)
    assert seen == []
    app.run()
    assert seen == [True]
    for value in (True, -1, "1", 1.5):
        with pytest.raises((TypeError, ValueError)):
            app.run(max_duration=value)
        with pytest.raises((TypeError, ValueError)):
            Scheduler(app.scheduler.runtime).run(max_duration=value)
