# MaaPlus

MaaPlus is a small code-first application layer on top of [MaaFramework](https://github.com/MaaXYZ/MaaFramework).

For normal application development, start with these concepts:

- `maa.pipeline.JTemplateMatch` / `JOCR` — describe what UI elements look like.
- `Task` — one schedulable piece of work.
- `TaskHandler` — the business logic executed for that task.
- `Tick` — one handler invocation over one fixed screenshot.
- `CONTINUE` / `YIELD` / `DONE` — tell MaaPlus what should happen after the handler returns.
- `App` — register, schedule, route, and run tasks.

The core relationship is intentionally small:

```text
Task
 ├── name
 ├── priority
 └── handler(tick)
          ↓
   CONTINUE / YIELD / DONE
```

The lower-level `Runtime` and `Scheduler` APIs remain available when direct control is useful, but they are not required for a first project.

## Installation

MaaPlus 1.4 targets Python 3.10+ and MaaFramework 5.13.0+.

```bash
uv add maaplus
# Or, with pip:
pip install maaplus
```

The optional `debug` extra provides bounding-box images:

```bash
uv add "maaplus[debug]"
# pip install "maaplus[debug]" also works.
```

**Working on MaaPlus itself:** clone this repository and run `uv sync --dev` to install its
development environment. The package ships a `py.typed` marker for type checkers.

To build a wheel and source archive:

```bash
uv build
```

## Quick start

Define UI elements with normal MaaFramework recognition parameters:

```python
from maa.pipeline import JOCR, JTemplateMatch
from maaplus import UI


class LoginUI(UI):
    START = JTemplateMatch(
        template=["login/start.png"],
        threshold=[0.85],
    )
    CLOSE = JOCR(expected=["关闭", "跳过"])
    CONFIRM = JOCR(expected=["确认"])
```

Write a task handler:

```python
from maaplus import CONTINUE, DONE, Tick


def login_handler(tick: Tick):
    if close := tick.match(LoginUI.CLOSE):
        close.click()
        return CONTINUE

    if start := tick.match(LoginUI.START):
        start.click()
        return CONTINUE

    if confirm := tick.match(LoginUI.CONFIRM):
        confirm.click()
        return CONTINUE

    return DONE
```

### Connect and run

Create and connect the controller with MaaFramework's native API: `AdbController` for Android or
`Win32Controller` for Windows. The application also creates the `Tasker` and loads the `Resource`.
`App.from_maa()` binds these prepared objects and adds MaaPlus task scheduling.

Register and run the task:

```python
from maaplus import App


with App.from_maa(
    tasker=tasker,
    controller=controller,
    resource=resource,
) as app:
    app.task("login", login_handler).submit()
    app.run(interval=100)
```

That is enough for a basic MaaPlus application.

The optional `UI` base gives locators names such as `LoginUI.START` in debug captions and logs.
Plain classes still work.

## Multiple device instances

Use `InstanceManager` when the same application should run independently on more than one device.
The factory receives the device identifier and must create fresh MaaFramework objects, navigators,
guards, and debug writers for each instance:

```python
from maaplus import InstanceManager


def build_app(config):
    return create_app(
        serial=config.device,
        debug_dir=config.debug_dir,
        configure_global_options=False,
    )


with InstanceManager(build_app, max_workers=2) as fleet:
    # Configure MaaFramework's process-wide options once before creating the fleet.
    fleet.create("phone-a", "emulator-5554")
    fleet.create("phone-b", "emulator-5556")
    for name in ("phone-a", "phone-b"):
        fleet.get(name).task("daily", daily_handler).submit()
    futures = fleet.start_all(interval=100)
    for future in futures.values():
        future.result()
```

The manager rejects duplicate instance names and device identifiers, keeps per-instance artifact
directories, and exposes lifecycle state and health through `fleet.instances` or
`fleet.snapshot(name)` (`health`, `failed_tasks`, and `current_task`). It uses a bounded thread
executor in the current release.

Every MaaPlus log record carries `record.instance`: the name of the managed instance whose thread
produced it, or `"-"` outside `InstanceManager`. Put it in a format string to tell devices apart:

```python
import logging

logging.basicConfig(format="%(asctime)s [%(instance)s] %(name)s: %(message)s")
```

That format works for MaaPlus loggers. To stamp records from your own loggers as well, add
`InstanceLogFilter()` to the handler. `current_instance()` returns the same name, or `None`.

## Bounding-box debugging

Debug images are opt-in. Install the small image extra and pass a `Debug` sink while creating the
application:

```bash
uv add "maaplus[debug]"
```

```python
from maaplus import App, Debug

app = App.from_maa(
    tasker=tasker,
    controller=controller,
    resource=resource,
    debug=Debug(".debug", max_images=200),
)
```

Every `tick.match()` then writes a PNG containing the original screenshot, the static recognition
ROI, and the returned hit box. `MatchResult.debug_path` points to that file. Green means a hit,
blue means the search ROI, and red means a miss. The original screenshot coordinates stay unchanged;
the caption is appended below the image. For an ad-hoc probe, draw any areas without another
recognition call:

```python
path = tick.draw((100, 200, 80, 40), label="battle probe")
```

The PNG also stores the full coordinates and label as `maaplus` metadata. Draw failures are logged
and do not stop a recognition tick; explicit `tick.draw()` validation errors are raised.

Rendering every recognition is slow. `Debug(save="hits")` writes hits only, and
`Debug(save="on_failure")` writes nothing while tasks succeed. The recognitions that were not
written stay in memory (newest `buffer=50`) and are written automatically when a task fails
terminally; call `debug.flush()` to write them at any other time. The buffer keeps the tick
screenshots alive, so lower `buffer` when memory is tight.

With the default `dedupe=True`, a recognition is not buffered again while its locator, outcome, and
screenshot are unchanged. A task stuck on a frozen screen therefore cannot push earlier evidence
out of the buffer. To keep specific moments regardless of how much follows, mark them:

```python
def handler(tick):
    if button := tick.match(UI.START):
        tick.mark("last_hit", label="start button")
        button.click()
        return CONTINUE.after(500)
    return CONTINUE
```

`tick.mark(tag)` keeps the latest snapshot per tag outside the buffer, and the next flush writes
it next to the buffered recognitions. It does nothing when debug is disabled.

## Task and TaskHandler

A `Task` is only a schedulable identity:

```text
Task
 ├── name
 ├── handler
 └── priority
```

Its handler follows one standard signature everywhere in MaaPlus:

```python
handler(tick: Tick) -> TaskResult | TaskStep
```

There is no second low-level `(runtime, image)` handler signature. Scheduler itself creates the `Tick` and invokes `Task.handler` directly.

Simple handlers can be functions:

```python
def claim_reward(tick):
    if reward := tick.match(UI.REWARD):
        reward.click()
        return CONTINUE

    return DONE
```

Stateful handlers can be callable objects:

```python
class ExploreHandler:
    def __init__(self) -> None:
        self.killed = 0

    def __call__(self, tick):
        if result := tick.match(ExploreUI.BATTLE_RESULT):
            result.click()
            self.killed += 1
            return CONTINUE

        if self.killed >= 10:
            return DONE

        return YIELD
```

The same handler object survives multiple ticks and scheduler preemption. Use `tick.context.state`
for state that must reset at the start of each scheduled execution.

Scheduled executions now expose a fresh `tick.context` with a mutable `state` dictionary and attempt
number. Periodic runs do not reuse the previous execution context:

```python
def collect(tick):
    state = tick.context.state
    state["seen"] = state.get("seen", 0) + 1
    return DONE if state["seen"] >= 3 else CONTINUE

app.task("collect", collect, timeout=60_000, retries=2, retry_delay=500)
```

Task failures are isolated from independent work. Inspect `handle.failure`, `handle.status`, and
`handle.last_execution`, or restart with fresh execution state using `handle.resume()`. Timeouts
count time owning the UI.

Use `app.run(raise_on_failure=True)` to raise `TaskFailedError` after the scheduler loop returns
when terminal failures remain. Use `max_duration=5_000` to bound recurring or idle-watch tests.

Periodic tasks pause after a terminal failure by default. Opt into continued periodic attempts only
when the task is safe to repeat:

```python
app.task("heartbeat", heartbeat, continue_recurring=True).every(60_000)
```

## Tick

Each handler invocation receives one `Tick`:

```text
fresh screenshot
      ↓
     Tick
      ↓
TaskHandler
      ↓
 TaskResult
```

Every `tick.match(...)` during that invocation uses the same screenshot automatically:

```python
if tick.match(UI.A):
    ...

if tick.match(UI.B):
    ...
```

You do not need to pass `runtime` and `image` through application code.

Every Tick has an execution context; `tick.state` is a shortcut for its state. Repeated matches of
the same locator reuse that Tick's result.

Actions do not replace the current tick image. After a click or swipe, return from the handler and observe the resulting UI from a fresh screenshot on a later tick.

`Tick` exposes direct actions when needed:

```python
tick.click((500, 300), duration=100)

tick.swipe(
    [(200, 800), (220, 650), (260, 500), (300, 350)],
    duration=400,
)
```

Recognition results still support action sugar:

```python
if button := tick.match(UI.BUTTON):
    button.click()
```

Read OCR text with `result.text` or inspect `result.best`, `score`, `boxes`, and `texts`.

Click and swipe options describe the physical input only (`duration`, the point `resolver`, the
path `interpolation`). To wait for the UI to react, return `CONTINUE.after(...)` instead of
sleeping inside the action.

### Matching several locators

`tick.match_any()` returns the first locator that hits together with its result, trying them in
order and stopping at the first hit. `tick.match_all()` returns every result only when all of
them hit, stopping at the first miss. Both return `None` otherwise and reuse the tick's cache:

```python
def dismiss(tick):
    if found := tick.match_any(UI.CLOSE, UI.SKIP, UI.CONFIRM):
        locator, result = found
        result.click()
        return CONTINUE.after(300)

    if results := tick.match_all(UI.LOBBY_TITLE, UI.START):
        results[-1].click()          # START, known to be on the lobby screen
        return CONTINUE.after(500)

    return CONTINUE
```

### Action cooldown and backoff

`tick.cooldown(key, delay)` answers "may this action run now?" and starts the wait when it says
yes. Use it to avoid tapping the same control on every tick while the game is still responding:

```python
def confirm(tick):
    if button := tick.match(UI.CONFIRM):
        if tick.cooldown(UI.CONFIRM, (400, 800, 1_500)):
            button.click()
        return CONTINUE.after(100)
    return DONE
```

A single delay such as `500`, a `timedelta`, or `timing.random(400, 600)` gives a fixed cooldown.
A sequence gives stepped backoff: the first tap is immediate, the next waits 400 ms, then 800 ms,
then 1 500 ms for every tap after that. When the key is a locator, a miss in `tick.match()`
resets it, so the sequence starts over the next time the element appears. Any other hashable key
works too; clear it yourself with `tick.reset_cooldown(key)`.

Cooldowns are measured on the execution clock, which excludes scheduler pauses and time spent
preempted. They are cleared when the task is preempted, the scheduler stops, or a guard returns
`INVALIDATE`, because the screen may have changed in the meantime.

### Human-like input

By default every tap hits the exact center of its target for a fixed 50 ms. Pass
`InteractionConfig.human()` to vary taps, swipes, and the gap between actions:

```python
from maaplus import App, InteractionConfig

app = App.from_maa(
    tasker=tasker,
    controller=controller,
    resource=resource,
    interaction=InteractionConfig.human(),
)
```

The preset is built from three strategies that use only the standard library, and each can be
used on its own in a `ClickConfig`, a `SwipeConfig`, or a single call:

| Strategy | Effect |
| --- | --- |
| `point.gaussian(sigma=0.25, padding=0.0)` | Tap points cluster around the center and never leave the box. |
| `path.bezier(samples=20, curve=0.15, jitter=0.0)` | Swipes bow slightly to one side and ease in and out; start and end stay exact. |
| `timing.gaussian(mean_ms, std_ms, min_ms=0, max_ms=None)` | Durations vary around a mean within fixed limits. |
| `timing.fitts(base_ms=180, scale_ms=95, min_ms=150, max_ms=900, jitter=0.08)` | Swipe duration grows with the swipe's length. |

A timing strategy normally takes no argument. One with a single required positional parameter is
distance-aware: `swipe()` passes it the length of the path in pixels, and anything without a
distance passes `0`. `timing.fitts()` is the built-in example, and `SwipeConfig(duration=timing.fitts())`
makes short flicks quick and long drags slower.

`action_interval` receives a distance too: how far the finger travels from where the previous
action ended to where the next one starts. With `InteractionConfig(action_interval=timing.fitts())`
two taps on opposite sides of the screen are spaced further apart than two taps side by side.

```python
from maaplus import path, point, timing

button.click(point.gaussian(sigma=0.15), timing.gaussian(70, 15, min_ms=40))
tick.swipe([(200, 800), (300, 350)], interpolation=path.bezier(curve=0.2, jitter=2))
return CONTINUE.after(timing.gaussian(900, 200, min_ms=500, max_ms=1_500))
```

## TaskResult: CONTINUE, YIELD, DONE

`CONTINUE`, `YIELD`, and `DONE` are short aliases for `TaskResult` values.

| Result | Meaning |
| --- | --- |
| `CONTINUE` | This execution is unfinished and still owns the current UI. Do not preempt it. |
| `YIELD` | This execution is unfinished, but the current UI is safe for another task to take over. |
| `DONE` | This execution is complete and releases the UI. |

A battle-oriented handler commonly looks like this:

```python
from maaplus import CONTINUE, DONE, YIELD


def explore_handler(tick):
    if tick.match(ExploreUI.BATTLE_RUNNING):
        return CONTINUE

    if result := tick.match(ExploreUI.BATTLE_RESULT):
        result.click()
        return CONTINUE

    if tick.match(ExploreUI.EXPLORE_READY):
        if explore_finished():
            return DONE
        return YIELD

    return CONTINUE
```

The important rule is:

```text
handler invocation ends
        !=
safe task-switch boundary
```

Only `YIELD` explicitly makes an unfinished task preemptible.

A handler can ask whether yielding would achieve anything. `tick.preemption_pending` is `True`
when, at the start of the tick, a higher-priority task was ready or a pause or stop had been
requested:

```python
def farm(tick):
    if tick.match(FarmUI.LOBBY) and tick.preemption_pending:
        return YIELD            # a safe screen, and someone is waiting
    ...
    return CONTINUE
```

To time a phase, use the execution clock rather than the wall clock. `tick.elapsed_ms()` excludes
scheduler pauses and time spent preempted, so neither can make a phase look timed out:

```python
def battle(tick):
    start = tick.state.setdefault("battle_start", tick.elapsed_ms())
    if tick.elapsed_ms() - start >= 15_000:
        raise RuntimeError("battle did not finish")
    return CONTINUE
```

### Pacing the next tick

`app.run(interval=...)` sets the default delay between two ticks of the same task. A handler
overrides it for one tick with `.after()`:

```python
from datetime import timedelta
from maaplus import CONTINUE, YIELD, timing


def handler(tick):
    if tick.match(UI.TAP_FAST):
        tick.click((640, 360))
        return CONTINUE.after(30)                      # shorter than interval: rapid tapping

    if button := tick.match(UI.OPEN_CHEST):
        button.click()
        return CONTINUE.after(timing.random(800, 1_200))  # let the animation play

    return YIELD.after(timedelta(seconds=5))           # idle check; others may take over
```

The delay replaces `interval` in either direction. `CONTINUE.after(...)` keeps ownership of the UI
for the whole wait, while `YIELD.after(...)` lets a higher-priority task start during it. `.after()`
returns a `TaskStep`; `DONE.after(...)` raises `ValueError` because a finished task has no next tick.

## Tasks and scheduling

`App.task()` returns a `TaskHandle` with fluent scheduling methods:

```python
explore = app.task(
    "explore",
    ExploreHandler(),
    priority=10,
)

draw = app.task(
    "draw",
    DrawHandler(),
    priority=100,
)

explore.submit()
draw.after(30_000)
draw.every(3_600_000)
```

`app.tasks` is a read-only mapping of names to handles in registration order. Registering a task
name twice raises `ValueError`. `app.remove_task(name)` cancels its work and unregisters the name
so it can be reused; it returns `False` for an unknown name. Task and guard registration also support decorators:

```python
@app.task("login", priority=10)
def login(tick):
    return DONE

@app.guard("notice", priority=100)
def notice(tick):
    return False

login.submit()  # login is a TaskHandle; notice is a Guard.
```

App-level scheduling durations accept integer milliseconds or `datetime.timedelta`:

```python
from datetime import timedelta

draw.every(timedelta(hours=1))
draw.after(timedelta(seconds=30))
```

The same duration format works across App timing options.

You can also schedule a wall-clock datetime:

```python
draw.at(target_datetime)
```

Cancel a one-shot or recurring handle when it is no longer needed:

```python
draw.every(3_600_000)
draw.cancel()
```

Cancellation is cooperative. If the handler is already running, its current tick finishes and
the scheduler discards the task before taking another screenshot.

Higher numeric priority wins, but a high-priority task cannot interrupt an unfinished current task until that task returns `YIELD`.

The same `Task` object has at most one active execution plus one pending execution request. Repeated triggers coalesce instead of building an unbounded backlog.

## Lifecycle events

Pass `on_event` to `App.from_maa()` (or call `app.add_listener()`) to observe what the scheduler
does without parsing logs:

```python
from maaplus import EventKind, SchedulerEvent


def on_event(event: SchedulerEvent) -> None:
    if event.kind is EventKind.TASK_PREEMPTED:
        print(f"{event.task_name} was preempted by {event.by_task}")
    elif event.kind is EventKind.GUARD_ABORTED:
        print(f"{event.guard_name} aborted {event.task_name}: {event.reason}")


app = App.from_maa(tasker=tasker, controller=controller, resource=resource, on_event=on_event)
```

| Kind | When | Extra fields |
| --- | --- | --- |
| `TASK_STARTED` | A fresh execution takes the UI. | |
| `TASK_RESUMED` | A preempted execution takes the UI back. | |
| `TASK_PREEMPTED` | A higher-priority task takes over at a `YIELD`. | `by_task` |
| `TASK_COMPLETED` | The handler returned `DONE`. | |
| `TASK_FAILED` | The task failed for good; a retried attempt emits nothing. | `error` |
| `TASK_CANCELLED` | Queued, scheduled, or running work was cancelled. | |
| `GUARD_HANDLED` | A guard handled the tick. | `guard_name` |
| `GUARD_ABORTED` | A guard aborted the task. | `guard_name`, `reason`, `error` |

Every event has `kind`, `occurred_at`, `task_name`, `priority`, and `instance` (the managed
instance name, when there is one). Guard events during idle watch have no `task_name`.

Listeners run outside the scheduler lock, so they may read `app.tasks[name].status` and similar
state. They run on the scheduler's thread, so keep them quick. An exception raised by a listener
is logged and does not affect the run.

## Context navigation

Tasks often need different UI contexts. For example, an exploration task may require the explore screen while a timed draw task requires the summon screen.

Use `GraphNavigator` for a declarative scene map:

```python
from enum import Enum, auto
from maaplus import GraphNavigator

class Scene(Enum):
    HOME = auto()
    EXPLORE = auto()
    DRAW = auto()

nav = GraphNavigator[Scene](action_cooldown=1_500)
nav.scene(Scene.HOME, HomeUI.MARKER)
nav.scene(Scene.EXPLORE, ExploreUI.MARKER)
nav.scene(Scene.DRAW, DrawUI.MARKER)
nav.link(Scene.HOME, Scene.EXPLORE, HomeUI.EXPLORE)
nav.link(Scene.HOME, Scene.DRAW, HomeUI.DRAW)
nav.link(Scene.EXPLORE, Scene.HOME, CommonUI.BACK)
nav.link(Scene.DRAW, Scene.HOME, CommonUI.BACK)
# Pass navigator=nav to App.from_maa().
```

It detects the current scene on each navigation tick and takes one step along a shortest path.

Set `action_cooldown` to at least the length of your slowest scene transition. While a transition
plays, the source scene usually still matches; without a cooldown the navigator taps the link
again on every tick and can tap straight through the next screen. With one, it taps once and then
only watches until the scene changes or the cooldown passes. The default is `0` (no cooldown).

### Custom navigator

For custom navigation decisions, implement the existing protocol yourself:

```python
from enum import Enum, auto

from maaplus import Tick


class Scene(Enum):
    HOME = auto()
    EXPLORE = auto()
    DRAW = auto()


class GameNavigator:
    def ensure(self, target: Scene, tick: Tick) -> bool:
        if target is Scene.EXPLORE and tick.match(ExploreUI.MARKER):
            return True

        if target is Scene.DRAW and tick.match(DrawUI.MARKER):
            return True

        if tick.match(ExploreUI.MARKER):
            if back := tick.match(ExploreUI.BACK):
                back.click()
            return False

        if tick.match(DrawUI.MARKER):
            if back := tick.match(DrawUI.BACK):
                back.click()
            return False

        if tick.match(HomeUI.MARKER):
            if target is Scene.EXPLORE:
                if button := tick.match(HomeUI.EXPLORE):
                    button.click()
                return False

            if target is Scene.DRAW:
                if button := tick.match(HomeUI.DRAW):
                    button.click()
                return False

        return False
```

`ensure()` returns `True` only when the current tick snapshot already satisfies the target. If navigation performs an action, return `False` and let the next tick observe the result.

Give the navigator to `App` and declare contexts on tasks:

```python
app = App.from_maa(
    tasker=tasker,
    controller=controller,
    resource=resource,
    navigator=GameNavigator(),
)

explore = app.task(
    "explore",
    ExploreHandler(),
    context=Scene.EXPLORE,
    priority=10,
)

draw = app.task(
    "draw",
    DrawHandler(),
    context=Scene.DRAW,
    priority=100,
)

explore.submit()
draw.every(3_600_000)
app.run(interval=100)
```

`App` automatically wraps the handler with context restoration. Routing runs when an execution first
becomes active. After the navigator returns `READY`, later ticks call the task handler directly so
the handler can own private substates such as battles and result dialogs. If a higher-priority task
preempts it, the scheduler invalidates the route; the navigator runs again before the suspended
handler resumes. Pausing the scheduler does not invalidate the route because no other task can take
over the UI.

A preemption can therefore look like:

```text
ExploreHandler: battle running
        ↓
     CONTINUE
        ↓
Draw task becomes ready
        ↓
ExploreHandler keeps running
        ↓
battle finishes, stable explore screen
        ↓
      YIELD
        ↓
Draw gets control
        ↓
Navigator: EXPLORE -> ... -> DRAW
        ↓
DrawHandler
        ↓
      DONE
        ↓
Explore task resumes
        ↓
Navigator: DRAW -> ... -> EXPLORE
        ↓
original ExploreHandler continues
```

The suspended handler object keeps its Python state. The navigator restores the external UI context
before that handler is called again after preemption. The navigator does not need to recognize every
internal state owned by the handler.

A safe handoff point does not have to be one universal home screen. It only needs to be a state from which the navigator can safely take control.

## State ownership

Different kinds of state have different owners:

```text
Business progress
    -> TaskHandler object

Current UI scene
    -> Navigator recognition when a task activates or resumes; handler-owned state between activations

Safe handoff permission
    -> TaskResult.YIELD / DONE

Current / ready / suspended execution
    -> Scheduler
```

MaaPlus deliberately does not add a global game-state manager.

Recurring tasks reuse the same handler object. If a field represents execution-local state, reset it before returning `DONE` so the next recurring execution starts cleanly.

## Recommended project layout

For a small application:

```text
my_project/
├── app.py
├── ui.py
├── navigation.py
├── handlers.py
└── resource/
```

As the project grows:

```text
my_project/
├── ui/
├── navigation/
├── handlers/
├── tasks/
├── config/
└── bootstrap.py
```

Keep the boundaries simple:

- UI definitions describe recognition only.
- Navigator handles context movement only.
- Task handlers own business decisions and task-local state.
- Task registration owns priorities and trigger policy.
- Scheduler stays unaware of application scenes.

## Advanced API

The high-level API is a facade over a small core, not a second execution engine.

Conceptually:

```text
App.task(handler, context, priority)
              ↓
     optional routing wrapper
              ↓
             Task
              ↓
          Scheduler
              ↓
       fresh screenshot
              ↓
             Tick
              ↓
       Task.handler(tick)
              ↓
          TaskResult
              ↓
           Runtime
              ↓
        MaaFramework
```

### Task

The core task model is directly usable:

```python
from maaplus import DONE, Scheduler, Task


task = Task(
    "direct",
    lambda tick: DONE,
    priority=10,
)

scheduler.submit(task)
scheduler.run()
```

There is no separate task-handler protocol for advanced use. Direct `Task` construction and `App.task()` use the same `handler(tick)` contract.

### Runtime

`Runtime` is a thin synchronous facade over MaaFramework. It exposes screenshot, recognition, click, swipe, and stop primitives. It does not own screenshot caching, application scenes, handler state, or scheduling decisions.

Before every screenshot it calls the tasker's `clear_cache()`. MaaFramework keeps each recognition
queryable until told otherwise, and that history would otherwise grow for as long as the process
runs.

A lost device connection can be repaired without restarting the app. Set a hook that is called
once when a screenshot fails; return `True` after repairing to retry the capture once, or `False`
to let the failure propagate:

```python
def reconnect(runtime, error):
    controller = AdbController(...)          # build and connect a fresh controller
    if not controller.post_connection().wait().succeeded:
        return False
    runtime.replace_controller(controller)   # rebinds it to the tasker
    return True


app = App.from_maa(
    tasker=tasker, controller=controller, resource=resource, on_screencap_error=reconnect,
)
```

### Scheduler

Scheduler owns ready work, timed and recurring triggers, priority selection, safe-point cooperative preemption, the suspended stack, coalescing, and pause/resume/stop lifecycle. It does not understand application scenes.

### RoutedTaskHandler

`RoutedTaskHandler` and `routed()` remain available for explicit composition:

```python
from maaplus import Task, routed


handler = routed(
    DrawHandler(),
    target=Scene.DRAW,
    navigator=navigator,
)

task = Task("draw", handler, priority=100)
```

Normal `App.task(..., context=...)` usage performs this wiring automatically. The route is checked on
activation and after preemption, then skipped while the task retains UI ownership.

Navigation can return `NavigationState.READY`, `WAITING`, or `FAILED`. Routed tasks enforce a
navigation step limit and timeout, so a loading or unknown screen cannot silently hold higher-
priority work forever.

`App.task(..., context=...)` accepts `navigation_max_steps`, `navigation_timeout`, and
`yield_on_wait`. Waiting keeps UI ownership by default; `yield_on_wait=True` explicitly permits a
safe navigation task to yield while its context is loading.

## Global guards

Use a global guard for UI conditions that may appear over any task, such as notification dialogs or
connection prompts. Guards run after one screenshot is captured and before context routing or the
task handler, so they can handle a popup even while the current task returns `CONTINUE`:

```python
from maa.pipeline import JOCR
from maaplus import GuardResult, Tick


def notice_guard(tick: Tick):
    if notice := tick.match(JOCR(expected=["知道了", "关闭"])):
        notice.click()
        return GuardResult.HANDLED
    return GuardResult.IGNORE


app.guard("notice", notice_guard, priority=100)
```

A guard applies to every task by default. Limit it with `tasks` or skip it with `exclude_tasks`
(give at most one). A guard limited by `tasks` does not run during idle watch, and an empty
`tasks` matches no task at all:

```python
app.guard("stamina", stamina_guard, tasks=["explore", "raid"])
app.guard("notice", notice_guard, priority=100, exclude_tasks=["login"])
```

`HANDLED` skips the current task handler and takes a fresh screenshot on the next tick. Return
`INVALIDATE` when recovery changes the scene and routing must run again. Return `ABORT` for a fatal
condition: it fails the current task without retrying it, and does not stop the app or other tasks.
To say why, return `GuardResult.abort("stamina_empty", data={"policy": "skip"})` instead; the
reason and data are available as `handle.failure.error.reason` and `.data`.
Guards run in descending priority order and stop after the first non-`IGNORE` result. A
guard that handles too many consecutive ticks raises `GuardLoopError` by default; configure
`max_consecutive=None` only when repeated handling is intentional.

Enable `app.watch_idle(interval)` to keep checking guards between tasks. No task is running during
an idle pass, so `ABORT` and guard errors there do not stop anything: the latest one is kept in
`app.scheduler.idle_error` until an idle pass succeeds. Call `app.stop()` from the guard when a
condition should end the run.

## Architecture

```text
                    Application
                        │
                App / TaskHandle
                        │
                       Task
                   /          \
                  /            \
             priority        handler
                                │
                  optional context routing
                                │
                              Tick
                                │
                  CONTINUE / YIELD / DONE
                                │
                            Scheduler
                                │
                             Runtime
                                │
                          MaaFramework
```

The core rule remains: remove application boilerplate without rebuilding MaaFramework itself.
