# MaaPlus

**MaaPlus** 是构建在 [MaaFramework](https://github.com/MaaXYZ/MaaFramework) 之上的轻量级、代码优先（code-first）应用框架。

它的目标只有一句话：**消除写长跑自动化脚本时的工程样板代码，但绝不重造 MaaFramework 本身。**

- **它负责**：Tick 调度、优先级抢占、无状态场景导航、全局/作用域弹窗守卫、拟人化点击与滑动、截屏容错、多实例管理、结构化事件与失败现场取证。
- 主要使用 `maa.pipeline` 原生识别参数。项目可按需导入 `maaplus.vision` 多点找色和 `maaplus.adb` 设备工具，业务配置、设备策略和控制台由应用管理。

---

## 1. 核心心智模型（读懂这三点就能写对代码）

### 心智一：一帧一决策（Tick 驱动，严禁阻塞循环）

在 MaaPlus 里，**任务函数 `handler(tick)` 不是一个从头跑到尾的脚本，而是“看着当前这一张截图做一次决策”的纯步骤函数**。

每次调度器触发一帧（Tick）：
1. 截取一张新图（并自动清理 MaaFramework 原生识别缓存，防止 7×24 内存泄漏）；
2. 依次检查匹配当前任务作用域的 `Guard`；
3. 若任务绑定了目标场景且尚未就位，由 `Navigator` 执行一步导航；
4. 调用 `handler(tick)`，你只做**当前画面该做的一次操作**，然后立刻返回状态。

### 心智二：用返回值控制“所有权”与“节拍”

`handler(tick)` 必须返回以下三种状态之一（可链式附加 `.after(delay)`）：

| 返回值 | 含义 | 是否允许高优任务抢占 | 典型场景 |
| :--- | :--- | :--- | :--- |
| `CONTINUE` | 任务继续执行，保持界面所有权 | **不允许**（防打断战斗/弹窗） | 战斗中、领奖中、副本内部 |
| `YIELD` | 任务未结束，但当前处于安全边界 | **允许**（若有更高优任务或暂停/停止请求，立刻让出） | 回合结束、回到主界面/大厅 |
| `DONE` | 本次执行彻底完成，释放所有权 | 已结束 | 达到目标次数、体力/门票耗尽 |
| `CONTINUE.after(ms)` / `YIELD.after(ms)` | 覆写本次到下一次 Tick 的等待间隔 | 同上 | 战斗中降频 `CONTINUE.after(1200)`；狂点领奖提频 `CONTINUE.after(200)` |

> **关键设计**：不要盲目到处返回 `YIELD`。在安全边界检查 `if tick.preemption_pending: return YIELD`，只有在真有更高优先级任务就绪、或外部请求暂停/停止时才让出，避免无意义的上下文切换。

### 心智三：识别参数零封装，直接用 MaaFramework 原生对象

MaaPlus 不发明自己的模板/OCR DSL。直接用 `maa.pipeline.JTemplateMatch`、`JOCR`、`JColorMatch` 等原生对象；继承 `maaplus.UI` 只是为了给它们自动注册可读名称（用于日志和 Debug 标注），不会改变对象本身。

---

## 2. 一次 Tick 的完整执行管线

```text
Scheduler.run(interval=...)
  └─ Runtime.screenshot()
       ├─ tasker.clear_cache()              # 每帧自动清原生缓存，防长跑内存泄漏
       └─ controller.post_screencap()       # 失败时可触发 on_screencap_error 热切控制器并重试 1 次
  └─ 构造 Tick(image, execution, preemption_pending)
  └─ 依次运行符合作用域(tasks / exclude_tasks)的 Guard
       ├─ GuardResult.HANDLED    -> 本帧结束，不进业务 handler
       ├─ GuardResult.HOLD       -> 挂起业务计时，下一帧继续检查守卫
       ├─ GuardResult.INVALIDATE -> 标记路由失效，下帧重新导航
       └─ GuardResult.abort(reason, data=...) -> 抛出 GuardAbortError 终止本次任务（不重试）
  └─ RoutedTaskHandler（若任务声明了 context=Scene.XXX）
       ├─ route_ready == False -> Navigator.ensure(target, tick)
       │    ├─ WAITING -> 返回 CONTINUE/YIELD（不进业务）
       │    ├─ FAILED  -> 抛出 NavigationError
       │    └─ READY   -> 置 route_ready = True，进入业务
       └─ route_ready == True  -> 直接进入业务 handler(tick)
  └─ 业务 handler(tick) -> CONTINUE / YIELD / DONE（或带 .after(ms)）
  └─ 释放锁后派发 SchedulerEvent 给 on_event 监听器
```

---

## 3. 安装与要求

- **Python**：3.10+
- **MaaFramework**：`maafw>=5.13.0`

```bash
uv add maaplus
# 需要自动画框/失败截图取证时：
uv add "maaplus[debug]"
```

---

## 4. 最小完整示例

```python
from dataclasses import dataclass, replace
from datetime import timedelta
from enum import Enum, auto

from maa.pipeline import JOCR, JTemplateMatch
from maaplus import (
    App,
    CONTINUE,
    DONE,
    Debug,
    GraphNavigator,
    GuardResult,
    InteractionConfig,
    SwipeConfig,
    Tick,
    UI,
    YIELD,
    path,
    timing,
)


# 1. 定义 UI（直接使用 MaaFramework 原生参数）
class GameUI(UI):
    YARD = JTemplateMatch(template=["nav/yard.png"])
    BATTLE_MAP = JTemplateMatch(template=["nav/battle_map.png"])
    BTN_TO_MAP = JTemplateMatch(template=["nav/btn_map.png"])
    BTN_BACK = JTemplateMatch(template=["common/back.png"])
    POPUP_DISCONNECT = JTemplateMatch(template=["common/disconnect.png"])
    POPUP_CONFIRM = JTemplateMatch(template=["common/confirm.png"])
    FIGHT_BTN = JOCR(expected=["挑战"])
    REWARD = JTemplateMatch(template=["common/reward.png"])
    IN_BATTLE = JTemplateMatch(template=["common/auto_battle.png"])


# 2. 定义场景导航图（带跳转冷却，防止动画期间连点）
class Scene(Enum):
    YARD = auto()
    BATTLE_MAP = auto()


nav = (
    GraphNavigator(action_cooldown=1200)
    .scene(Scene.YARD, GameUI.YARD)
    .scene(Scene.BATTLE_MAP, GameUI.BATTLE_MAP)
    .link(Scene.YARD, Scene.BATTLE_MAP, GameUI.BTN_TO_MAP)
    .link(Scene.BATTLE_MAP, Scene.YARD, GameUI.BTN_BACK)
)

# 3. 拟人化交互配置（含 Fitts 定律：滑动时长与点击间隔随屏幕距离自适应）
human = replace(
    InteractionConfig.human(),
    swipe=SwipeConfig(
        duration=timing.fitts(base_ms=180, scale_ms=95, min_ms=160, max_ms=850),
        interpolation=path.bezier(samples=24, curve=0.12, jitter=1.5),
    ),
    action_interval=timing.fitts(base_ms=90, scale_ms=60, min_ms=70, max_ms=320),
)

# 4. 装配 App（支持失败时自动落盘去重截图 + 生命周期事件订阅）
app = App.from_maa(
    tasker=tasker,
    controller=controller,
    resource=resource,
    navigator=nav,
    interaction=human,
    debug=Debug("debug_out", save="on_failure", buffer=40, dedupe=True),
    on_event=lambda ev: print(f"[{ev.instance}] {ev.kind.name} task={ev.task_name}"),
)


# 5. 注册 Guard（支持按任务作用域过滤 + 结构化中止负载）
@app.guard("disconnect", priority=100)
def guard_disconnect(tick: Tick):
    if tick.match(GameUI.POPUP_DISCONNECT):
        tick.mark("disconnect")
        return GuardResult.abort("disconnected", data={"action": "relogin"})
    return GuardResult.IGNORE


@app.guard("generic_confirm", priority=30, exclude_tasks=("shop",))
def guard_confirm(tick: Tick):
    if btn := tick.match(GameUI.POPUP_CONFIRM):
        btn.click()
        return GuardResult.HANDLED
    return GuardResult.IGNORE


# 6. 注册业务任务（绑定目标场景 context=Scene.BATTLE_MAP）
@dataclass
class FarmState:
    rounds: int = 0
    battle_start: float | None = None


@app.task(
    "farm", context=Scene.BATTLE_MAP, priority=1,
    timeout=timedelta(minutes=30),
    stall_timeout=timedelta(seconds=60),    # 连续 60 秒既没识别到任何东西也没操作 -> 判定卡死
)
def farm_handler(tick: Tick):
    state = tick.state_of(FarmState)        # 本次执行独享；重试/重新提交/下一轮周期自动重建

    # 战斗与结算：绝不让出，按状态动态调节下一帧间隔
    if hit := tick.match_any(GameUI.REWARD, GameUI.IN_BATTLE):
        loc, res = hit
        if loc is GameUI.IN_BATTLE:
            if state.battle_start is None:
                state.battle_start = tick.elapsed_ms()
            if tick.elapsed_ms() - state.battle_start > 120_000:
                raise TimeoutError("战斗超时")
            return CONTINUE.after(1200)
        state.battle_start = None
        if tick.cooldown(loc, (250, 500, 1000)):
            tick.mark("last_input", label="reward")
            res.click()
            state.rounds += 1
        return CONTINUE.after(250)

    # 回合安全边界：检查完成或高优抢占
    if state.rounds >= 5:
        return DONE
    if tick.preemption_pending:
        return YIELD

    if btn := tick.match(GameUI.FIGHT_BTN):
        if tick.cooldown(btn_key := GameUI.FIGHT_BTN, (400, 800)):
            btn.click()
        return CONTINUE.after(400)

    return CONTINUE.after(500)


# 7. 提交并运行
app.tasks["farm"].submit()
app.run(interval=300)
```

---

## 5. 核心机制速查

### 5.1 识别与单帧缓存（`Tick`）
- `tick.match(locator)`：同一帧内按 locator 身份缓存结果，多次调用不会重复识别；传入 `fresh=True` 可强制重跑。
- `tick.match_any(a, b, c)`：按顺序短路匹配，返回第一个命中的 `(locator, MatchResult)` 或 `None`。
- `tick.match_all(a, b)`：全部命中时返回 `tuple[MatchResult, ...]`，否则短路返回 `None`。
- `MatchResult` 可直接作为布尔值判断（`if res := tick.match(...): res.click()`）。
- `tick.click_on(button_or_locator, cooldown=..., target=...)` 与 `tick.click_first(a, b, ...)` 同时支持 `Locator` 和 `Button`（`Button.cooldown_ms` 也支持阶梯退避序列），返回三态 `ClickStatus`（`MISSED` / `COOLING` / `CLICKED`）：布尔值仅在实际点击（`CLICKED`）时为真；若需要区分“命中但在冷却中（拦截后续分支但不推进业务状态）”和“未命中”，检查 `.matched` / `.cooling` / `.clicked`。
- 所有输入（`click` / `click_area` / `swipe` / `click_key` / `input_text` / `MatchResult.click`）都返回是否真的发出。`input_gate` 拦下时返回 `False`；`before_input` 守卫接管时抛出 `GuardIntercept`，同样没有发出。`click_on` / `click_first` 对被拦下的命中返回 `COOLING`，且不消耗冷却。命中却没有可点区域才抛 `RuntimeError`。`swipe` 中途被拦下会松手并返回 `False`。
- `MatchResult.items` 提供按项配对的 `(box, text, score)` 元组。
- 自定义 `FrameMatcher` 实现 `match_frame(image)`，返回绝对坐标 `(x, y, width, height)` 或 `None`。与原生定位器共享缓存、活跃度、冷却和 Debug 取证，声明 `roi` 后也会绘制搜索区域。`maaplus.vision` 提供多点找色 `PixelPattern` 与灰度预剪枝单命中模板 `TemplatePresence`。`UI` 子类同时自动注册 `Button` 与元组/列表容器中的定位器。

### 5.2 冷却、状态与执行时钟
- `tick.state_of(StateClass)`：返回本次任务执行独享的状态对象；内置通用 `PhaseState` 可直接按 `tick.elapsed_ms()` 跟踪阶段耗时与无进展时长，嵌套流程用 `MyState.start(tick)` 从当前时刻起算。
- `tick.still()`：画面与上一帧相比已停稳。`tick.outdated()`：识别太慢、这张截图已经过旧，应换一帧再点（不会连续两帧为真）。
- `tick.idle_ms`：距上一次向设备发出输入多久，从未发出时为无穷大。
- `tick.captured_ms`：这张截图取得的时刻，与 `elapsed_ms()` 同一时钟。守卫和识别会占掉几十毫秒，瞄准移动的目标时用它算速度和提前量。
- `tick.steady(key, value, frames=2, equals=...)` 与 `tick.sustained(key, active, duration, max_gap=None)`：执行作用域防抖与持续时长确认（`value is None` 严格清零计数；两次调用相隔超过 `max_gap` 毫秒时重新计时）。
- `stall_timeout`（`app.task(..., stall_timeout=...)`）：业务 `handler` 连续这么久**既没有任何 `match` 命中、也没有点击/滑动**就抛 `TaskTimeoutError`。合法等待服务器冷却时返回 `CONTINUE.wait(ms)` 可显式免除本次停滞累计。反过来，奖励弹窗一直点不掉时每帧都有命中，返回 `CONTINUE.stalled(ms)` 可把这一帧计入停滞。`tick.report_progress(...)` 会重新计时。
- `app.watch_frozen(timeout, exclude_tasks=...)`：客户端卡死时画面不动，但图标仍能命中，`stall_timeout` 发现不了。画面连续这么久没有可见变化时，同样抛 `TaskTimeoutError`，免除规则与 `stall_timeout` 一致；会长时间停在静止房间的任务用 `exclude_tasks` 排除。
- `tick.cooldown(key, delay, clock="execution")`：支持固定间隔或阶梯退避 `(300, 600, 1200)`；`locator` 作 key 时未命中自动重置；按钮会在动画中闪烁，或几个按钮是同一动作的不同外观时，用 `click_on(..., key="exit")` / `click_first(a, b, key="exit")` 按动作共用冷却，未命中不重置。在 `GuardResult.HOLD` 冻结业务时钟的守卫内可传 `clock="wall"` 使用单调墙钟。
- `tick.paced(key, delay, send)`：冷却到期才执行 `send()`，并且只有输入真的发出才开始计冷却。自己拼点击坐标时用它代替 `tick.cooldown(...)` 加 `tick.click(...)`。
- `tick.elapsed_ms()`：当前任务的**纯执行毫秒数**，自动扣除调度器暂停、被抢占和 `GuardResult.HOLD` 时间。
- `tick.preemption_pending`：布尔值，仅在有更高优先级任务就绪时为 `True`；截屏期间收到 `pause()` / `stop()` 会直接跳过本帧业务 `handler`，不会误触发抢占让出。`app.pause(invalidate_route=True)` 可在手动接管时自动失效路由。

### 5.3 守卫（`Guard`）
- 加载或恢复连接时返回 `GuardResult.HOLD`，业务时钟从该帧截图开始冻结，直到守卫放行。暂停和抢占与此重叠时只扣一次。长时间等待可配置 `max_consecutive=None` 并在守卫内用独立时钟限制恢复时长。`HANDLED` 继续消耗业务预算。
- **优先级**：数值越大越先执行。
- **频率控制**：`cadence` 限制评估频率（如每 500ms 查一次），`cooldown` 限制触发后的冷却时间，`max_consecutive` 防止死循环（连续命中超限抛 `GuardLoopError`，不会触发任务重试）。
- **长时间挂起**：等待可能持续几分钟时设 `hold_interval=1_000`，该守卫返回 `HOLD` 后隔这么久才截下一帧。
- **点击前补查**：`cadence` 跳过的那一帧，守卫没有看过画面，业务可能点到已被弹窗盖住的按钮。保护性守卫应写 `cadence=500, before_input=True`：平时按频率旁观，本帧第一次输入之前必定用当前截图补查，返回 `IGNORE` 以外的结果时取消这次输入并结束本帧（内部以 `GuardIntercept` 展开调用栈，业务代码不要捕获）。守卫接管画面后逐帧执行，直到自己返回 `IGNORE`，因此 `HOLD` 不会因降频而中断。
- **作用域**：
  - `tasks=("explore", "soul")`：仅在这些任务运行期间生效（`watch_idle` 空闲巡检时不生效；传空集合 `tasks=()` 表示不匹配任何任务）。
  - `exclude_tasks=("raid", "foster")`：跳过这些任务（其余任务及空闲巡检均生效）。
  - `tasks` 与 `exclude_tasks` 不可同时指定。
- **结构化中止**：返回 `GuardResult.abort("stamina_empty", data={"policy": "skip"})` 会抛出 `GuardAbortError`，其 `.reason` 和 `.data` 可直接从 `app.failures` 中读取，无需靠自定义异常绕开框架。

### 5.4 无状态场景导航（`GraphNavigator`）
- 只需声明“如何识别每个场景（`.scene()`）”和“相邻场景怎么跳（`.link()`）”，框架内部自动做 BFS 最短路径导航，每帧只执行一步。
- 到达目标后 `execution.route_ready` 变为 `True`，后续帧直接交给业务 `handler`（允许任务自由进入战斗、结算等私有子状态）；一旦任务被抢占或 Guard 返回 `GuardResult.INVALIDATE`，`route_ready` 自动清零，恢复时重新导航回目标场景。
- 设置 `GraphNavigator(action_cooldown=1000, settle_ms=250, scene_stall_timeout=10_000)` 可防止切屏动画期间误点并检测单场景停滞：画面与上一帧相比停稳就点，最多等 `settle_ms`；`retry_ms=1200` 让丢掉的点击提前补点，条件是画面仍和点击时一样、且不是整屏卡住；场景很多时设 `nearby_misses=2`：先查上一场景和有连线的相邻场景，连续几帧都没有才全量查找。为此要在 `.scene()` 上声明原来只靠注册顺序保证的关系：能盖住任何页面的弹窗、战斗写 `overlay=True`（永远最先查），标志会出现在别的页面上的场景写 `shared=True`（只由全量查找接受）。`unknown_delay=(100, 200, 400, 1000)` 在连续认不出画面时逐步降低检测频率，避免每帧把全部场景标志跑一遍。`ensure(target, tick, accept=(...))` 让几个场景都算就绪，导航仍只走向 `target`；`act=False` 只观察不操作，用于等待用户或游戏离开当前场景。提供 `outgoing(scene)`、`path(src, dst)`、`can_reach(src, dst)` 拓扑查询，`detect(tick)` 在同一帧内自动缓存。

### 5.5 拟人化与截屏容错
- `InteractionConfig.human()`：开箱即用的拟人预设（高斯落点分布、正态按压时长、贝塞尔滑动轨迹）。
- `timing.fitts(...)`：距离感知计时器。`Runtime.swipe()` 自动传入滑动路径长度；`Runtime.click()` / `swipe()` 的 `action_interval` 自动传入“上一次动作终点 → 本次动作起点”的屏幕距离。
- `on_screencap_error(runtime, exc) -> bool`：当硬件截屏失败时触发一次，可在回调里调用 `runtime.replace_controller(fallback_controller)` 热切换并重新 `tasker.bind()`，返回 `True` 立即重试本次截屏。
- `maaplus.adb` 提供 `discover_devices()`、`select_device(devices, serial)`、`connect_device(device, short_side=720)` 和 `reconnect_device(runtime, serial, short_side=720)`。重连会重新发现指定地址。替换成功后默认调用旧控制器可用的 `close()`，共享控制器可传 `close_previous=False`。
- `runtime.seconds_since_input()` 返回距上次输入的秒数（没有输入过为 `None`），可用来区分“点击引起的画面变化”和“画面自己变了”。
- `runtime.start_app(package)` 和 `runtime.stop_app(package)` 等待操作完成。`post_start_app` 和 `post_stop_app` 直接返回可跨帧查询的 Job。
- `tick.click_key(key)` 发送平台按键码，`tick.input_text(text)` 在当前焦点输入文字。两者都遵循交互间隔、标记当前帧活跃。
- 当 MaaFramework 报告截图、输入、应用控制或识别任务失败时，`Runtime` 抛出 `MaaRuntimeError`。它继承 `RuntimeError`，原有异常处理仍然有效。编排多项任务时，可用这一类型区分设备或运行时故障与业务错误。识别正常完成但未命中时仍返回未命中的 `MatchResult`。
- `Runtime.from_maa(...)` 支持上下文管理，并可配置 `screencap_timeout`（含 3 通道有效帧校验）、`on_frame`（只读帧旁路）、`input_gate`（可中断输入门控）与 `template_root`（资源包 `image` 目录：普通模板先在本地判定，肯定不命中时不再调用 MaaFramework，其余仍由它给出结果）；`App.from_runtime(runtime, owns_runtime=False, debug=...)` 支持按步骤切换 Debug 实例。
- `maaplus.log.instance_context(name)` 可在自定义线程中绑定 `InstanceLogFilter`；`tick.report_progress(completed, total, message)` 通过 `EventKind.TASK_PROGRESS` 派发结构化进度；`maaplus.testing` 提供忠实还原 `MatchResult(hit=False)` 与冷却语义的 `FakeTick` 和 `verify_frame`。

### 5.6 多实例、事件与调试取证
- **多实例**：`InstanceManager` 在独立线程池中运行多个 `App`，支持 `start / pause / resume / stop / remove` 与 `snapshot()` 健康快照。
- **日志上下文**：所有 MaaPlus logger 自动通过 `InstanceLogFilter` 写入 `record.instance`（当前实例名或 `"-"`），也可通过 `current_instance()` 读取，多开日志分流无需额外黑魔法。
- **生命周期事件**：通过 `App(..., on_event=...)` 或 `app.add_listener(cb)` 订阅强类型 `SchedulerEvent`（`TASK_STARTED` / `TASK_RESUMED` / `TASK_PREEMPTED` / `TASK_COMPLETED` / `TASK_FAILED` / `TASK_CANCELLED` / `GUARD_HANDLED` / `GUARD_ABORTED`）。回调在调度锁之外执行，可安全读取状态且异常不会中断主循环。
- **失败取证**：`Debug(output_dir, save="on_failure", buffer=50, dedupe=True)` 在内存中保留最近 N 帧（默认自动跳过静态重复帧），配合 `tick.mark("last_hit")` 保留关键锚点帧，任务永久失败时自动 `flush()` 落盘。

### 5.7 任务链

```python
chain = app.chain("daily", [prepare, battle, prepare, rewards],
                  repeats=2, between_cycles=1000, timeout=timedelta(minutes=45))
chain.submit()
app.run(raise_on_failure=True)
print(chain.status, chain.completed_cycles)
```

阶段使用同一 App 注册的 TaskHandle，保留各自的优先级、守卫和重试。一个句柄可以出现多次，每次执行有新的状态。执行期间整链独占阶段句柄，调用 `chain.cancel()` 可取消当前阶段和后续安排。调度器停止后可接着运行，关闭 App 会取消未完成的链。

`repeats=0` 持续循环。`between_cycles` 可传毫秒、时间差或接收已结束轮数的函数。`stop_after(stage_name)` 返回真时提前结束。超时按各阶段及重试的业务时间累计，预约等待、轮间休息、调度暂停、抢占和守卫挂起期间不计时。通过 `chain.current` 和 `chain.failure` 查看当前阶段和失败原因。阶段事件带有 `chain_name`、从 1 开始的 `cycle` 和从 0 开始的 `stage_index`，另有 `CHAIN_STARTED`、`CHAIN_CYCLE_COMPLETED`、`CHAIN_COMPLETED`、`CHAIN_CANCELLED`、`CHAIN_FAILED`。

---

## 6. 给 AI 编码助手的硬性规则（必读）

如果你是正在基于 MaaPlus 生成或修改代码的 AI，请严格遵守以下约束：

| 类别 | 正确做法（DO） | 禁止做法（DON'T） |
| :--- | :--- | :--- |
| **控制流** | 每次 `handler(tick)` 只做 1 步决策并立即返回 `CONTINUE / YIELD / DONE` | 在 `handler` 里写 `while True:` 循环或 `time.sleep()` 死等 |
| **时间单位** | 所有整数时间参数均为**毫秒（ms）**，或传 `datetime.timedelta` | 把秒当成浮点数传给 `interval` / `after` / `cooldown`（如 `after(0.5)` 会报错） |
| **滑动签名** | `tick.swipe([(x1, y1), (x2, y2)])`（传入单个点序列） | 传两个位置参数 `tick.swipe((x1, y1), (x2, y2))` |
| **抢占让出** | 仅在安全边界写 `if tick.preemption_pending: return YIELD` | 战斗中返回 `YIELD`，或自己用全局变量/ContextVar 传抢占信号 |
| **阶段计时** | 使用 `tick.elapsed_ms()` 记录起点并计算差值 | 使用 `time.monotonic()` 或 `time.time()`（会被暂停和抢占污染） |
| **守卫作用域** | 使用 `@app.guard(..., tasks=(...))` 或 `exclude_tasks=(...)` | 在 Guard 函数里手写大段 `if tick.context.task_name in ...` 白黑名单 |
| **终止信号** | 返回 `GuardResult.abort("reason", data=...)` | 在 Guard 里抛自定义异常绕开 `GuardAbortError` |
| **原生缓存** | 信任 `Runtime.screenshot()` 已自动调用 `tasker.clear_cache()` | 为了清缓存或做截屏降级去覆写 `Runtime.screenshot()`（改用 `on_screencap_error`） |
| **任务状态** | 定义 `@dataclass` 状态类并用 `tick.state_of(MyState)` 取用 | 使用已移除的 `tick.state[...]` / `tick.context.state`，或用模块级全局变量存执行状态 |
| **卡死检测** | 给长跑任务配 `stall_timeout=timedelta(seconds=60)` | 自己在 `handler` 或守卫里维护“多久没识别到东西”“画面多久没变”的计时器 |
| **先点击后推进** | `if tick.click_on(BTN): state.enter(...)`，返回真之后才切换阶段、计数或标记已提交 | 先改状态再点击，或忽略返回值：被弹窗守卫或暂停拦下时，点击没有发出，状态却已推进 |
| **属性与哈希** | `app.failures` 是属性（tuple），不是方法；MaaFramework Locator 含 `list` 字段不可哈希，勿直接当 `dict` key | 写成 `app.failures()` 或 `{GameUI.BTN: ...}` |

---

## 7. 架构边界（什么时候不该改 MaaPlus）

MaaPlus 刻意保持小巧。以下需求属于**应用层**而非框架核心，请在业务项目中实现：
- 多账号排班队列、设备租约、游戏停服维护探测；
- Web 控制台、前端面板、消息推送（通过 `on_event` 与 `InstanceLogFilter` 接入）；
- 特定游戏专属的复杂图色/OCR 启发式算法（直接注册为 MaaFramework CustomRecognition 或写在业务模块中）。
