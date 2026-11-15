from types import SimpleNamespace

import pytest
from maa.pipeline import JOCR

from maaplus import App, DONE, GraphNavigator, MatchResult, NavigationState, Tick, routed


class FakeRuntime:
    def __init__(self, *hits):
        self.hits = hits
        self.matches = []
        self.clicks = []

    def screenshot(self):
        return object()

    def match(self, locator, image):
        self.matches.append(locator)
        hit = any(locator is item for item in self.hits)
        return MatchResult(SimpleNamespace(hit=hit, box=(1, 2, 3, 4)),
                           lambda box, **kw: self.clicks.append(locator) or True)

    def stop(self):
        pass


def test_scene_order_unknown_hook_ready_and_validation():
    marker = JOCR(expected=["home"])
    unknown = []
    nav = GraphNavigator[str](on_unknown=lambda tick: unknown.append(tick))
    assert nav.scene("home", marker) is nav
    nav.scene("other", lambda tick: bool(tick.match(marker)))
    tick = Tick(FakeRuntime(marker), object())
    assert nav.detect(tick) == "home"
    assert nav.ensure("home", tick) is NavigationState.READY
    assert len(tick.runtime.matches) == 1
    empty = Tick(FakeRuntime(), object())
    assert nav.detect(empty) is None
    assert unknown == []
    assert nav.ensure("home", empty) is NavigationState.WAITING
    assert unknown == [empty]
    for call in (lambda: nav.scene("home", marker),
                 lambda: nav.link("home", "missing", marker),
                 lambda: nav.link("missing", "home", marker),
                 lambda: nav.link("home", "home", marker),
                 lambda: nav.ensure("missing", tick)):
        with pytest.raises(ValueError):
            call()


def test_breadth_first_shortest_path_ties_cycles_and_one_action():
    nav = GraphNavigator[str]()
    for scene in ("a", "b", "c", "d", "e", "isolated"):
        nav.scene(scene, lambda tick, scene=scene: tick.image == scene)
    actions = []
    action = lambda name: lambda tick: actions.append(name)
    assert nav.link("a", "b", action("ab")) is nav
    nav.link("a", "c", action("ac"))
    nav.link("b", "a", action("ba"))
    nav.link("b", "d", action("bd"))
    nav.link("c", "d", action("cd"))
    nav.link("c", "e", action("ce"))
    nav.link("e", "d", action("ed"))
    runtime = FakeRuntime()
    assert nav.ensure("d", Tick(runtime, "a")) is NavigationState.WAITING
    assert actions == ["ab"]
    assert nav.ensure("d", Tick(runtime, "b")) is NavigationState.WAITING
    assert actions == ["ab", "bd"]
    assert nav.ensure("isolated", Tick(runtime, "a")) is NavigationState.FAILED
    nav.link("a", "d", action("ad"))
    nav.ensure("d", Tick(runtime, "a"))
    assert actions[-1] == "ad"


def test_locator_action_misses_wait_and_next_tick_is_redetected():
    action = JOCR(expected=["go"])
    nav = GraphNavigator[str]().scene("a", lambda tick: tick.image == "a")
    nav.scene("b", lambda tick: tick.image == "b").link("a", "b", action)
    runtime = FakeRuntime()
    assert nav.ensure("b", Tick(runtime, "a")) is NavigationState.WAITING
    assert runtime.clicks == []
    runtime.hits = (action,)
    assert nav.ensure("b", Tick(runtime, "a")) is NavigationState.WAITING
    assert runtime.clicks == [action]
    assert nav.ensure("b", Tick(runtime, "b")) is NavigationState.READY
    assert runtime.clicks == [action]


def test_routed_and_app_from_maa_reuse_the_marker_cache():
    marker = JOCR(expected=["home"])
    nav = GraphNavigator[str]().scene("home", marker)
    runtime = FakeRuntime(marker)
    tick = Tick(runtime, object())
    assert routed(lambda tick: DONE if tick.match(marker) else None,
                  target="home", navigator=nav)(tick) is DONE
    assert len(runtime.matches) == 1

    image = SimpleNamespace()
    recognition = SimpleNamespace(hit=True, box=(0, 0, 1, 1))
    calls = []

    def post_recognition(kind, param, screenshot):
        calls.append(param)
        job = SimpleNamespace(succeeded=True)
        job.wait = lambda: job
        job.get = lambda: SimpleNamespace(nodes=[SimpleNamespace(recognition=recognition)])
        return job

    screenshot_job = SimpleNamespace(succeeded=True, get=lambda: image)
    screenshot_job.wait = lambda: screenshot_job
    app = App.from_maa(
        tasker=SimpleNamespace(post_recognition=post_recognition),
        controller=SimpleNamespace(post_screencap=lambda: screenshot_job), resource=object(),
        bind=False, navigator=nav,
    )
    app.task("work", lambda tick: DONE if tick.match(marker) else None, context="home").submit()
    app.run(raise_on_failure=True)
    assert calls == [marker]


def test_complete_project_uses_the_declarative_navigator():
    from examples.complete_project.demo.navigation.navigator import YYSNavigator
    from examples.complete_project.demo.navigation.scene import Scene
    from examples.complete_project.demo.ui.common import CommonUI
    from examples.complete_project.demo.ui.explore import ExploreUI

    nav = YYSNavigator()
    assert isinstance(nav, GraphNavigator)
    runtime = FakeRuntime(ExploreUI.MARKER, CommonUI.BACK)
    assert nav.ensure(Scene.DRAW, Tick(runtime, object())) is NavigationState.WAITING
    assert runtime.clicks == [CommonUI.BACK]
