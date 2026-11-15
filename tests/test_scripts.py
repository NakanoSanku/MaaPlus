from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from maa.pipeline import JOCR, JTemplateMatch

from maaplus import (
    App, CONTINUE, DONE, YIELD, ExecutionContext, GraphNavigator, GuardResult,
    InstanceManager, MatchResult, Script, ScriptTimeoutError, TaskStatus, Tick, UI, script,
)


class Screenshots:
    """A finite sequence of fixed observations, with no Maa or device calls."""

    def __init__(self, *frames):
        self.frames = iter(frames)
        self.captures = 0
        self.matches = []
        self.clicks = []

    def screenshot(self):
        self.captures += 1
        return next(self.frames)

    def match(self, locator, image):
        self.matches.append((locator, image))
        value = image.get(id(locator), False)
        detail = SimpleNamespace(
            hit=bool(value), box=(1, 2, 3, 4),
            best_result=SimpleNamespace(text=value if isinstance(value, str) else None),
        )
        return MatchResult(
            detail, lambda box, **kw: self.clicks.append((image, kw)) or True,
            debug_path=Path("last.png"),
        )

    def stop(self):
        pass


def step(handler, runtime, context):
    return handler(Tick(runtime, runtime.screenshot(), context))


def test_offline_purchase_observes_fresh_screenshots_after_actions():
    class ShopUI(UI):
        START = JTemplateMatch(template=["start.png"])
        SHOP = JTemplateMatch(template=["shop.png"])
        PRICE = JOCR(expected=["100"])
        LOADING = JTemplateMatch(template=["loading.png"])

    frames = [
        {}, {id(ShopUI.START): True}, {id(ShopUI.SHOP): True},
        {id(ShopUI.PRICE): "100", id(ShopUI.LOADING): True}, {}, {},
    ]
    runtime = Screenshots(*frames)
    observed = []

    @script
    def buy(s: Script):
        assert s.context is s.tick.context and s.state is s.tick.state
        start = yield from s.wait(ShopUI.START, timeout=timedelta(seconds=1))
        start.click()
        yield
        yield from s.click(ShopUI.SHOP, duration=12)
        price = yield from s.wait(ShopUI.PRICE)
        assert price.text == "100", price.text
        observed.append(s.tick.image)
        yield from s.wait_gone(ShopUI.LOADING)
        yield YIELD

    app = App.from_runtime(runtime)
    handle = app.task("buy", buy).submit()
    app.run(raise_on_failure=True)
    assert handle.status is TaskStatus.DONE
    assert runtime.captures == 6
    assert observed == [frames[3]]
    assert [image for image, _ in runtime.clicks] == frames[1:3]
    assert runtime.clicks[1][1]["duration"] == 12


def test_driver_is_lazy_maps_yields_and_releases_on_done():
    seen = []

    def body(s):
        try:
            seen.append(s.tick)
            yield
            seen.append(s.tick)
            yield CONTINUE
            yield YIELD
            yield DONE
            pytest.fail("code after DONE ran")
        finally:
            seen.append("closed")

    handler = script(body, default_timeout=timedelta(seconds=2))
    assert seen == []
    context = ExecutionContext("driver")
    context.state["project"] = 42
    runtime = Screenshots({}, {}, {}, {})
    assert step(handler, runtime, context) is CONTINUE
    assert len([key for key in context.state if not isinstance(key, str)]) == 1
    assert step(handler, runtime, context) is CONTINUE
    assert seen[0] is not seen[1]
    assert step(handler, runtime, context) is YIELD
    assert step(handler, runtime, context) is DONE
    assert seen[-1] == "closed"
    assert context.state == {"project": 42}
    assert context._cleanups == []


@pytest.mark.parametrize("value", [False, 0, "done", object()])
def test_invalid_yield_names_task_and_discards_generator(value):
    closed = []

    @script
    def body(s):
        try:
            yield value
        finally:
            closed.append(True)

    context = ExecutionContext("invalid-task")
    with pytest.raises(TypeError, match="invalid-task"):
        step(body, Screenshots({}), context)
    assert context.state == {}
    assert closed == [True]


def test_decoration_requires_a_generator_function():
    with pytest.raises(TypeError, match="generator function"):
        script(lambda s: DONE)

    async def asynchronous(s):
        yield

    with pytest.raises(TypeError, match="generator function"):
        script(asynchronous)


@pytest.mark.parametrize("helper", ["wait", "wait_gone", "wait_any"])
def test_helper_timeouts_name_locators_task_elapsed_and_last_evidence(helper, monkeypatch):
    class TestUI(UI):
        FIRST = JOCR(expected=["first"])

    other = JTemplateMatch(template=["other.png"])
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr("maaplus.scripts.monotonic", lambda: clock.now)
    frame = {id(TestUI.FIRST): True} if helper == "wait_gone" else {}
    runtime = Screenshots(frame, frame)
    context = ExecutionContext("price-test", started_monotonic=0)

    @script(default_timeout=timedelta(milliseconds=100))
    def body(s):
        if helper == "wait_any":
            yield from s.wait_any(TestUI.FIRST, other)
        else:
            yield from getattr(s, helper)(TestUI.FIRST)

    assert step(body, runtime, context) is CONTINUE
    clock.now = 0.125
    with pytest.raises(ScriptTimeoutError) as caught:
        step(body, runtime, context)
    error = caught.value
    assert isinstance(error, TimeoutError)
    assert error.elapsed_ms == pytest.approx(125)
    assert error.debug_path == Path("last.png")
    assert "TestUI.FIRST" in str(error) and "price-test" in str(error) and "125.0 ms" in str(error)
    if helper == "wait_any":
        assert error.locator == (TestUI.FIRST, other)
        assert "TemplateMatch" in str(error)
    else:
        assert error.locator is TestUI.FIRST
    assert context.state == {}


def test_wait_any_order_timeout_override_unlimited_and_preemptible_waits(monkeypatch):
    first, second = JOCR(expected=["first"]), JOCR(expected=["second"])
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr("maaplus.scripts.monotonic", lambda: clock.now)
    frames = [{}, {id(first): True}, {id(first): True, id(second): True}, {}]
    runtime = Screenshots(*frames)
    context = ExecutionContext("waits", started_monotonic=0)
    found = []

    @script(default_timeout=1)
    def body(s):
        yield from s.wait(first, timeout=None, preemptible=True)
        yield
        found.append((yield from s.wait_any(second, first, timeout=100)))
        yield from s.wait_gone(first, preemptible=True, timeout=None)

    assert step(body, runtime, context) is YIELD
    clock.now = 1000
    assert step(body, runtime, context) is CONTINUE
    assert step(body, runtime, context) is YIELD
    assert found[0][0] is second
    assert step(body, runtime, context) is DONE


def test_sleep_and_wait_exclude_preemption_pause_and_stopped_time(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr("maaplus.scripts.monotonic", lambda: clock.now)
    context = ExecutionContext("sleep", started_monotonic=0)
    runtime = Screenshots({}, {}, {}, {}, {})
    marker = JOCR(expected=["ready"])

    @script
    def body(s):
        yield from s.sleep(timedelta(milliseconds=100))
        yield from s.wait(marker, timeout=50)

    assert step(body, runtime, context) is CONTINUE
    clock.now = 0.05
    context.suspend_timeout(clock.now)
    clock.now += 100
    context.resume_timeout(clock.now)
    assert step(body, runtime, context) is CONTINUE
    clock.now += 0.06
    assert step(body, runtime, context) is CONTINUE  # sleep finished; visual wait begins
    clock.now += 0.025
    context.suspend_timeout(clock.now)
    clock.now += 100
    context.resume_timeout(clock.now)
    assert step(body, runtime, context) is CONTINUE
    clock.now += 0.03
    with pytest.raises(ScriptTimeoutError):
        step(body, runtime, context)


def test_zero_timeout_success_empty_wait_any_and_duration_validation():
    marker = JOCR(expected=["ready"])
    tick = Tick(Screenshots(), {id(marker): True})
    helper = Script(tick)
    with pytest.raises(StopIteration) as done:
        next(helper.wait(marker, timeout=0))
    assert done.value.value.hit
    with pytest.raises(StopIteration):
        next(helper.sleep(0))
    with pytest.raises(ValueError, match="at least one"):
        next(helper.wait_any())
    for value in (True, -1, 1.5):
        with pytest.raises((TypeError, ValueError)):
            next(helper.wait(marker, timeout=value))
        with pytest.raises((TypeError, ValueError)):
            next(helper.sleep(value))
        with pytest.raises((TypeError, ValueError)):
            script(default_timeout=value)


def test_retries_resume_and_recurring_runs_have_fresh_generators(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr("maaplus.scheduler.monotonic", lambda: clock.now)
    runtime = Screenshots(*({} for _ in range(20)))
    app = App.from_runtime(runtime)
    contexts = []
    closed = []

    @script
    def body(s):
        contexts.append(s.context)
        try:
            s.state["local"] = 1
            yield
            if len(contexts) == 1:
                raise AssertionError("first attempt")
        finally:
            closed.append(s.context)

    handle = app.task("repeat", body, retries=1).submit()
    app.run(raise_on_failure=True)
    assert [context.attempt for context in contexts] == [0, 1]
    handle.resume()
    app.run(raise_on_failure=True)
    assert len(contexts) == 3
    handle.every(10)

    def wait(seconds=None):
        clock.now += seconds
        return False

    monkeypatch.setattr(app.scheduler._condition, "wait", wait)
    app.run(max_duration=25, raise_on_failure=True)
    handle.cancel()
    assert len(contexts) == 5
    assert all(context is not other for i, context in enumerate(contexts) for other in contexts[i + 1:])
    assert closed == contexts
    assert all(context.state == {"local": 1} for context in contexts)


def test_resume_replaces_a_stopped_script_with_one_fresh_execution():
    app = App.from_runtime(Screenshots({}, {}, {}))
    contexts = []
    closed = []

    @script
    def body(s):
        contexts.append(s.context)
        try:
            if len(contexts) == 1:
                app.stop()
            yield
        finally:
            closed.append(s.context)

    handle = app.task("restart", body).submit()
    app.run()
    assert closed == []
    handle.resume()
    assert closed == [contexts[0]]
    app.run(raise_on_failure=True)
    assert len(contexts) == 2 and contexts[0] is not contexts[1]
    assert closed == contexts
    assert handle.status is TaskStatus.DONE


@pytest.mark.parametrize("mode", ["current", "stopped", "suspended", "screenshot_failure"])
def test_terminal_execution_cleanup_closes_generator(mode):
    runtime = Screenshots({})
    app = App.from_runtime(runtime)
    closed = []

    @script
    def body(s):
        try:
            if mode == "current":
                handle.cancel()
            elif mode == "stopped":
                app.stop()
            elif mode == "suspended":
                app.task("urgent", lambda tick: (handle.cancel(), DONE)[1], priority=10).submit()
            yield YIELD
        finally:
            closed.append(True)

    # The urgent task needs its own screenshot; the failure case deliberately runs out.
    if mode == "suspended":
        runtime = Screenshots({}, {})
        app = App.from_runtime(runtime)
    handle = app.task("cleanup", body).submit()
    app.run()
    if mode == "stopped":
        assert closed == []
        handle.cancel()
    assert closed == [True]
    assert handle.status is (TaskStatus.FAILED if mode == "screenshot_failure" else TaskStatus.CANCELLED)


def test_guards_routing_and_safe_points_keep_script_progress():
    marker = JOCR(expected=["home"])
    runtime = Screenshots({"popup": True}, {id(marker): True}, {}, {}, {})
    routes = []
    nav = GraphNavigator[str]().scene("home", lambda tick: routes.append(tick.image) or True)
    app = App.from_runtime(runtime, navigator=nav)
    app.guard("popup", lambda tick: GuardResult.HANDLED if tick.image.get("popup") else False)
    events = []

    @script
    def body(s):
        events.append("start")
        app.task("urgent", lambda tick: events.append("urgent") or DONE, priority=10).submit()
        yield CONTINUE
        events.append("still owns UI")
        yield YIELD
        events.append("resumed")

    handle = app.task("routed", body, context="home").submit()
    app.run(raise_on_failure=True)
    assert events == ["start", "still owns UI", "urgent", "resumed"]
    assert len(routes) == 2  # activation and reactivation after preemption
    assert runtime.captures == 5
    assert handle.status is TaskStatus.DONE


@pytest.mark.parametrize("failure", ["assertion", "task_timeout", "guard_abort"])
def test_task_failures_close_suspended_scripts_and_remain_observable(failure, monkeypatch):
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr("maaplus.scheduler.monotonic", lambda: clock.now)
    monkeypatch.setattr("maaplus.scheduler.ExecutionContext",
                        lambda **kw: ExecutionContext(**kw, started_monotonic=clock.now))
    runtime = Screenshots({}, {}, {})
    app = App.from_runtime(runtime)
    closed = []
    if failure == "guard_abort":
        app.guard("fatal", lambda tick: GuardResult.ABORT if runtime.captures > 1 else False)

    @script
    def body(s):
        try:
            if failure == "task_timeout":
                clock.now += 0.2
            yield
            raise AssertionError("wrong price")
        finally:
            closed.append(True)

    handle = app.task("failed-script", body, timeout=100 if failure == "task_timeout" else None).submit()
    app.run()
    assert handle.status is TaskStatus.FAILED
    assert closed == [True]
    assert handle.failure is not None
    if failure == "assertion":
        assert isinstance(handle.failure.error, AssertionError)
        assert str(handle.failure.error) == "wrong price"


def test_one_decorated_handler_runs_independently_across_instances(tmp_path):
    seen = []

    @script
    def body(s):
        s.state["seen"] = [s.tick.image]
        yield
        s.state["seen"].append(s.tick.image)
        seen.append(s.context)

    with InstanceManager(lambda config: App.from_runtime(Screenshots({}, {})),
                         root_dir=tmp_path, max_workers=2) as fleet:
        apps = fleet.create_many({"alpha": "script-device-a", "beta": "script-device-b"})
        handles = [app.task("same", body).submit() for app in apps]
        for future in fleet.start_all().values():
            future.result(timeout=3)
        assert all(handle.status is TaskStatus.DONE for handle in handles)
    assert len(seen) == 2 and seen[0] is not seen[1]
    assert seen[0].state["seen"] is not seen[1].state["seen"]
    assert all(len(context.state["seen"]) == 2 for context in seen)
