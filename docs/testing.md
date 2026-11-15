# Using MaaPlus from pytest

Use `raise_on_failure=True` so a terminal task failure fails the test after the scheduler finishes
independent work. The exception is `TaskFailedError`; its `failures` tuple includes task names,
original exceptions, and attempt counts, and its cause is the first original exception.

This complete example tests execution state with a small runtime that supplies fixed observations:

```python
from maaplus import App, CONTINUE, DONE, TaskStatus, Tick


class FakeRuntime:
    def screenshot(self):
        return object()

    def stop(self):
        pass


def test_collect():
    def collect(tick: Tick):
        tick.state["seen"] = tick.state.get("seen", 0) + 1
        return DONE if tick.state["seen"] == 2 else CONTINUE

    with App.from_runtime(FakeRuntime()) as app:
        handle = app.task("collect", collect, timeout=1000).submit()
        app.run(raise_on_failure=True)

        assert handle.status is TaskStatus.DONE
        summary = handle.last_execution
        assert summary is not None
        assert summary.result is DONE
        assert summary.attempts == 1
```

For recognition tests, provide a runtime backed by known fixture screenshots, or build an app with
prepared MaaFramework objects through `App.from_maa()`. Keep recognition parameters native to
`maa.pipeline`. Each Tick uses one fixed screenshot and caches recognition by locator identity.

`App.run()` keeps its default failure-isolating behavior. Call `app.raise_for_failures()` afterward
to check all retained failures, or `handle.raise_for_failure()` to check one task and return its
handle for fluent use. `app.failures` provides a read-only tuple of failures. Failures recovered by
retry are excluded; `handle.resume()` clears a retained failure and requests a fresh execution.

One-shot tasks let the scheduler exit naturally. Bound recurring tasks and idle watching with
`max_duration` (integer milliseconds or `timedelta`):

```python
from datetime import timedelta

app.task("heartbeat", heartbeat).every(100)
app.watch_idle(50)
app.run(max_duration=timedelta(seconds=2), raise_on_failure=True)
assert app.scheduler.idle_error is None
```

The limit measures wall time for this call to `run`, including paused time. It stops cooperatively
at the next tick boundary or scheduler wait, including a long interval, future trigger, or pause.
A running native call or handler cannot be forcibly interrupted. Zero stops before the first tick;
`None` preserves the unbounded default. Unfinished work remains resumable by another `app.run()`;
time between runs does not count against execution or script deadlines. The core
`Scheduler.run(max_duration=...)` takes integer milliseconds.

`raise_on_failure=True` checks after the run loop returns. Idle-watch failures are exposed separately
through `app.scheduler.idle_error`. See [scripts](scripts.md) for linear test cases and the runnable
fake-screenshot purchase test in `tests/test_scripts.py` (run with `uv run pytest -q tests/test_scripts.py`).
