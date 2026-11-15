# Context navigation

`GraphNavigator` implements the existing `Navigator` protocol with a directed scene graph. Scenes
belong to the application; the Scheduler does not interpret them. Use hashable scene identifiers,
such as enum members or strings, and reserve `None` for unknown screens.

```python
from enum import Enum, auto
from maaplus import App, GraphNavigator

class Scene(Enum):
    HOME = auto()
    EXPLORE = auto()
    DRAW = auto()

nav = GraphNavigator[Scene]()
nav.scene(Scene.HOME, HomeUI.MARKER)
nav.scene(Scene.EXPLORE, ExploreUI.MARKER)
nav.scene(Scene.DRAW, DrawUI.MARKER)
nav.link(Scene.HOME, Scene.EXPLORE, HomeUI.EXPLORE)
nav.link(Scene.HOME, Scene.DRAW, HomeUI.DRAW)
nav.link(Scene.EXPLORE, Scene.HOME, CommonUI.BACK)
nav.link(Scene.DRAW, Scene.HOME, lambda tick: tick.click((40, 40)))

app = App.from_maa(tasker=tasker, controller=controller, resource=resource, navigator=nav)
app.task("draw", draw_handler, context=Scene.DRAW).submit()
app.run()
```

`scene()` and `link()` return the navigator for chaining. Register both endpoint scenes before
linking them. Duplicate scenes, unregistered link endpoints, and self-links raise `ValueError`.
An unregistered target raises `ValueError` when `ensure()` is called. Links are directed; register
the reverse direction explicitly when it is available.

Each scene marker is a native locator or `Callable[[Tick], bool]`. `detect(tick)` checks markers
in registration order and returns the first hit, or `None`. When several markers match, the first
registered scene wins. Detection uses the Tick's fixed screenshot and match cache. A marker
checked again by routing, another marker callable, or the task handler costs one recognition for
the same locator object on that Tick.

`ensure(target, tick)` detects again on each call; it retains no current scene or path progress:

| Observation | Result and action |
| --- | --- |
| Current scene equals target | `NavigationState.READY`; no action. |
| No scene hits | `WAITING`; optionally invoke `on_unknown(tick)`. |
| No directed path reaches target | `FAILED`; no action. |
| A path exists | Perform only its first link action, then return `WAITING`. |

Paths are shortest by number of links, found by breadth-first search. Equal-length paths use link
registration order, including when cycles are present. A locator action is matched and clicked
only when it hits; a miss still returns `WAITING`. A callable action receives the current Tick;
its return value is ignored. It should perform one navigation action and return promptly.
The next call observes a fresh Tick before deciding another step.

For loading or transition frames, waiting is usually enough. An optional unknown-screen hook can
handle a project-specific recovery condition:

```python
nav = GraphNavigator[Scene](on_unknown=lambda tick: dismiss_known_overlay(tick))
```

The hook runs only from `ensure()` on an unknown screen, never from `detect()`. It receives the
same Tick and should not loop or take another screenshot.

`App.task(..., context=...)` and `routed()` work unchanged. They route on execution activation,
then let the handler own its private substates after `READY`. A preemption invalidates that route
and restores the declared context before resuming the handler. `navigation_max_steps`,
`navigation_timeout`, and `yield_on_wait` still apply: waiting keeps ownership unless the task
explicitly permits a safe handoff while navigating. See the README's
[custom navigator example](../README.md#custom-navigator) for application-specific decisions that
do not fit a static scene graph.
