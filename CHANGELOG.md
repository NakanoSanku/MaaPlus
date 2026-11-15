# Changelog

## Unreleased

- Added `Debug(save="all" | "hits" | "on_failure", buffer=50)`. Lighter policies keep
  unrendered recognitions in a bounded in-memory buffer; `Debug.flush()` writes them, and
  `TraceSession.failure_report()` flushes them into the failure bundle. Rendering every recognition
  measured ~5x the cost of the match itself. The default stays `"all"`.
- Added opt-in `UI` definitions, `locator_name()`, and inherited `UI.locators()` inspection without
  changing native recognition parameters. Named captions, recognition logs, and trace events make
  failed runs readable; explicit labels still win. Converted examples and the init scaffold.
- Added `GraphNavigator` with ordered scene detection, deterministic shortest paths, and one action
  per navigation tick. The complete project now uses it; custom navigators remain supported.
- Added opt-in `script`, `Script`, and `ScriptTimeoutError` for linear test tasks, with cooperative
  waits, clicks, sleep, explicit safe points, execution-owned generators, and UI-ownership deadlines.
- Fixed stopped executions counting time before a later run. Added cooperative `run(max_duration=...)`
  for bounded recurring and idle-watch tests, preserving unfinished executions. Resuming a stopped
  task explicitly starts one fresh execution rather than queuing a duplicate behind it.
- Persistent idle errors now log a traceback only when first seen or changed, with short debug
  lines for repeats; traces remain per occurrence. Added `App.remove_task()` to release task names.
- Exposed shared duration conversion as `timing.milliseconds()`, organized tests by subject, and
  moved detailed README reference rules to the guides.
- Idle-watch screenshot and guard failures are isolated, logged, and traced as `guard.idle_failed`.
  `Scheduler.idle_error` exposes the latest error, cleared by a successful pass; failures reset
  guard streaks so loop protection does not fail every subsequent interval.
- Task timeouts exclude time suspended by preemption and scheduler pauses. Cooperative timeout
  checks still run at tick boundaries and retain original timestamps.
- Shipped the PEP 561 `maaplus/py.typed` marker in wheels for downstream type checking.
- Every Tick now has an execution context (fresh and detached when constructed directly), with a
  `tick.state` shortcut. The existing `execution` field remains supported.
- Added read-only `MatchResult.best`, `text`, `score`, `boxes`, and `texts` accessors over native
  recognition details, including safe handling of missing fields.
- Repeated recognition of the same locator object within a Tick reuses its MatchResult.
  `tick.match(locator, fresh=True)` reruns recognition and refreshes the cache on the same snapshot.
- Added exported `TaskFailedError`, `TaskHandle.raise_for_failure()`, `App.failures`,
  `App.raise_for_failures()`, and opt-in `App.run(raise_on_failure=True)` for test scripts.
  Added a pytest guide and corrected installation instructions to lead with package installation.
- **Behavior change:** App rejects duplicate task names with `ValueError`. The read-only `App.tasks`
  mapping exposes registered handles in registration order. Direct Task/Scheduler use is unchanged.
- App scheduling, timeout, retry, navigation, guard, and idle-watch durations accept `timedelta`
  alongside integer milliseconds, rounded to the nearest millisecond with half milliseconds up.
  Booleans and negative durations are rejected; core APIs retain integer milliseconds.
- `App.task` and `App.guard` support decorator registration with typed overloads while preserving
  the existing positional registration forms.

- Studio can test every exported locator on a UI page against one fixed screenshot, with progress,
  per-item results, errors, timings, and selectable match details. Failures do not stop later items;
  users can stop after the active item. Draft edits and new screenshots invalidate old results.
- Removed the `Template`, `OCR`, `FirstOf`, and `AllOf` exports. Define recognition with
  `maa.pipeline.JTemplateMatch`, `JOCR`, `JOr`, and `JAnd` directly. Studio generates only native
  recognition types, including inline nested combinations. AST import accepts current native
  definitions only. Examples, project scaffolding, and documentation use the same native API.
- Studio locators now support separate display names, and template fields provide a searchable
  multi-select image browser with thumbnails while preserving Python attribute names and resource paths.
- Added the independent `maaplus-studio` package for local visual UI authoring: ADB/Win32 screenshots,
  ROI and PNG cropping, native recognition validation, safe AST import, versioned project configuration,
  and deterministic Python generation with file conflict detection and rollback. The built web UI ships
  inside the Studio wheel; MaaPlus core does not gain web dependencies.
- Removed `maaplus.dev.create_adb_controller`, `find_adb_devices`, and `DiscoveredDevice`. Use
  `maa.controller.AdbController` and `maa.toolkit.Toolkit.find_adb_devices()` directly, matching
  native Win32 controller setup. Application code owns device selection and connection.
- Updated ADB examples, instance documentation, and device diagnostics to use native MaaFramework
  APIs. Example startup reports an undiscovered explicit address instead of using fallback methods.

## 1.4.0 — 2026-09-09

- Added offline `inspect` and read-only `doctor` CLI commands with fixture assertions.
- Added a runnable offline `maaplus init` scaffold and fixture inspection batch API.
- Added isolated trace sessions, run IDs, failure reports, traceback files, and evidence paths.
- Added task lifecycle status, execution summaries, resumable tasks, and recurring-failure pausing.
- Added explicit ndarray image formats and configurable navigation wait behavior.
- Improved ADB example selection and device capability diagnostics.
- Added `InstanceManager` for isolated per-device app instances with batch lifecycle controls.
- Instance lifecycle now exposes health and retained task-failure counts, closes owned trace/runtime
  resources, coordinates device leases across managers in one process, and handles worker self-stop
  and concurrent batch-stop requests without self-joins or manager-lock stalls.
- Global guards support cadence/cooldown controls and optional idle watching for popups that appear
  between tasks.

## 1.3.0 — 2026-09-09

- Added `maaplus.dev` inspection, fixture, JSONL trace, and MaaFramework controller adapters.
- Added `maaplus init` project scaffolding and the `maaplus[dev]` optional extra.
- Added task execution contexts, bounded retries, terminal failure inspection, and task timeouts.
- Added structured navigation states with step and timeout limits.
- Periodic triggers now replace an existing recurring trigger for the same task.

## 1.2.0 — 2026-09-09

- Added opt-in PNG bounding-box debugging through `Debug`, `Runtime`, and `Tick.draw()`.
- Automatic recognition snapshots expose `MatchResult.debug_path`, keep original coordinates, and
  retain only the newest configured number of images.
- Added the `maaplus[debug]` Pillow extra and a complete-project configuration example.

## 1.1.0 — 2026-09-09

- Expanded the complete project with an example-owned NumPy multi-point color recognizer,
  guide, and tests for RGB/BGR conversion, ROI, and tolerance overrides.
- The example registers callbacks through MaaFramework's `Resource` and uses its native
  `JCustomRecognition` parameters with the existing `Tick.match()` API.

## 1.0.0 — 2026-09-09

MaaPlus is ready for its first public release.

- Added a compact `App` facade for task registration, routing, and scheduling.
- Added cooperative priority scheduling with safe preemption, pause/resume, recurring triggers,
  and task cancellation through `TaskHandle.cancel()`.
- Added fixed-snapshot `Tick` handlers and synchronous MaaFramework recognition and input helpers.
- Added composable `FirstOf` and `AllOf` locators, configurable click/swipe behavior, and timing
  and geometry strategies.
- Updated the supported MaaFramework baseline to 5.13.0 and added standard build metadata.
