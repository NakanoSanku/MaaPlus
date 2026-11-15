# Linear task scripts

Use a script for a finite test case with ordered actions and visual expectations. It is an ordinary
`TaskHandler` driven by a Scheduler, using one fixed screenshot per Tick:

```python
from maaplus import Script, YIELD, script

@script
def buy_item(s: Script):
    start = yield from s.wait(LoginUI.START, timeout=10_000)
    start.click()
    yield  # end this tick before observing the result of the click
    yield from s.click(LobbyUI.SHOP)
    price = yield from s.wait(ShopUI.PRICE)
    assert price.text == "100", price.text
    yield from s.wait_gone(ShopUI.LOADING)
    yield YIELD

app.task("buy", buy_item, context=Scene.LOBBY).submit()
app.run(max_duration=60_000, raise_on_failure=True)
```

`script(fn, default_timeout=...)` and `@script(default_timeout=...)` are also supported. `fn` must
be a synchronous generator function; other functions raise `TypeError` at decoration time. The
generator and its `Script` are created lazily on the execution's first handler tick. Nothing is
captured from a device at decoration time.

`s.tick` is updated before every generator resume. `s.context` and `s.state` pass through to the
current Tick's execution context and mutable state. Local Python variables survive ticks, while
each scheduled execution receives a fresh generator and state, as specified by
[ADR 0002](adr/0002-isolate-task-failures-and-reset-execution-state.md).

## Advancing between observations

| Generator decision | Task result |
| --- | --- |
| Bare `yield` or `yield CONTINUE` | Keep ownership; resume on a later Tick. |
| `yield YIELD` | Declare a safe point where higher-priority work may preempt. |
| Return, reach the end, or `yield DONE` | Complete and release the generator. |
| Any other yielded value | Raise `TypeError` naming the scheduled task. |

After an action, **yield before matching again**. A click does not update the current screenshot;
matching immediately afterward still observes the old image, even with `fresh=True`.
`s.click()` already adds this boundary. Returning a value from a generator completes the task;
the return value itself is ignored. Code after `yield DONE` does not run, though cleanup in
`finally` does run when the generator closes.

Use state-machine handlers for long-running loop tasks that need fine-grained safe points.
Script code must also return control promptly: no blocking sleep, busy waits, or screenshot loops.

## Helpers

Use every helper with `yield from`; each yields between observations without blocking the scheduler.

| Helper | Result |
| --- | --- |
| `s.wait(locator, timeout=..., preemptible=False)` | First successful `MatchResult`. |
| `s.wait_gone(locator, timeout=..., preemptible=False)` | `None` once the locator misses. |
| `s.wait_any(*locators, timeout=...)` | `(locator, MatchResult)` for the first hit in argument order. At least one locator is required. |
| `s.click(locator, timeout=..., **click_options)` | Wait, forward options to `MatchResult.click()`, yield once, then return that result. |
| `s.sleep(duration)` | `None` after the duration elapses; yields `CONTINUE` while waiting. |

`wait` and `wait_gone` yield `YIELD` while unsuccessful when `preemptible=True`; otherwise helpers
yield `CONTINUE`. Only enable this option where the application UI is safe for another task to take
over. `wait_any` and `click` keep ownership while waiting. Helpers may complete immediately on the
current screenshot; only `click` guarantees a Tick boundary after its action.

Durations accept integer milliseconds or `timedelta`, using
[`timing.milliseconds()`](development.md#durations). An omitted timeout uses the script's
`default_timeout` (30,000 ms). Explicit `timeout=None` waits without a deadline; a script may also
set `default_timeout=None`. Zero permits one immediate observation, then fails on an unsuccessful
expectation. Sleep permits zero and does not capture or recognize by itself.

## Deadlines and failures

Wait deadlines use the execution's UI-ownership clock. Time suspended by preemption, scheduler
pauses, or between `stop()` and a later `run()` does not count. Time spent in guards, routing,
screenshots, actions, and intervals while this task owns the UI does count. Each helper measures
from when it first starts; deadlines are checked after an unsuccessful observation. A successful
observation returns immediately, including at the deadline. Native calls cannot be forcibly interrupted.

A deadline raises `ScriptTimeoutError`, a `TimeoutError` subclass. Its message contains the task
name, waited time, and registered locator names (recognition types for unnamed objects).
`error.locator` is the original locator, or a tuple for a multi-locator wait;
`error.elapsed_ms` records the waited time, and `error.debug_path` holds the last available
`MatchResult.debug_path`. `AssertionError` and other exceptions propagate as ordinary task failures.
Use `raise_on_failure=True` to surface terminal failures to pytest.

The generator is removed from its private, non-string execution-state key on completion, failure,
or cancellation. Cancellation is cooperative: the current tick finishes, then the generator closes.
Cleanup in `finally` should release local resources without performing UI actions. A task timeout,
guard abort, or screenshot failure also closes the execution's suspended script. Stopping preserves
unfinished scripts for another `run()`; a retry, recurring execution, or `handle.resume()` uses a
fresh execution context and starts from the beginning.

Routing runs before the script, including after preemption. A `HANDLED` guard tick does not resume
the generator. Decorated handlers store no per-run state themselves, so the same handler can be
registered on several apps or used with `InstanceManager` without sharing generator progress.

For an offline runnable example against a finite sequence of fake screenshots, see
[`test_offline_purchase_observes_fresh_screenshots_after_actions`](../tests/test_scripts.py):

```bash
uv run pytest -q tests/test_scripts.py
```
