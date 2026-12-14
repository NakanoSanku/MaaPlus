from . import path, point, timing
from .app import App, TaskHandle
from .chain import ChainTimeoutError, TaskChain
from .debug import Debug
from .events import EventKind, EventListener, SchedulerEvent
from .guard import Guard, GuardAbort, GuardAbortError, GuardHandler, GuardLoopError, GuardResult
from .geometry import PathInterpolator, Point, PointResolver, Rect
from .interaction import ClickConfig, InteractionConfig, SwipeConfig
from .instances import (
    AppFactory,
    InstanceConfig,
    InstanceControlError,
    InstanceHealth,
    InstanceManager,
    InstanceSnapshot,
    InstanceState,
)
from .locator import FrameMatcher, Locator, UI, locator_name
from .log import InstanceLogFilter, current_instance, instance_context
from .routing import GraphNavigator, NavigationError, NavigationState, Navigator, RoutedTaskHandler, routed
from .runtime import MaaRuntimeError, MatchItem, MatchResult, Runtime
from .scheduler import Scheduler
from .task import (
    ExecutionContext,
    ExecutionSummary,
    PhaseState,
    Task,
    TaskFailure,
    TaskFailedError,
    TaskHandler,
    TaskResult,
    TaskStatus,
    TaskStep,
    TaskTimeoutError,
)
from .tick import Button, ClickStatus, Tick
from .timing import Timing, TimingResolver

__version__ = "1.6.0"

CONTINUE = TaskResult.CONTINUE
YIELD = TaskResult.YIELD
DONE = TaskResult.DONE

__all__ = [
    "AppFactory",
    "App",
    "Button",
    "ChainTimeoutError",
    "ClickConfig",
    "ClickStatus",
    "CONTINUE",
    "Debug",
    "Guard",
    "GuardAbort",
    "GuardAbortError",
    "GuardHandler",
    "GuardLoopError",
    "GuardResult",
    "DONE",
    "EventKind",
    "EventListener",
    "ExecutionContext",
    "ExecutionSummary",
    "FrameMatcher",
    "InteractionConfig",
    "InstanceConfig",
    "InstanceControlError",
    "InstanceHealth",
    "InstanceLogFilter",
    "InstanceManager",
    "InstanceSnapshot",
    "InstanceState",
    "Locator",
    "UI",
    "locator_name",
    "MaaRuntimeError",
    "MatchItem",
    "MatchResult",
    "NavigationError",
    "GraphNavigator",
    "NavigationState",
    "Navigator",
    "PathInterpolator",
    "PhaseState",
    "Point",
    "PointResolver",
    "Rect",
    "RoutedTaskHandler",
    "Runtime",
    "Scheduler",
    "SchedulerEvent",
    "SwipeConfig",
    "Task",
    "TaskChain",
    "TaskFailure",
    "TaskFailedError",
    "TaskHandle",
    "TaskHandler",
    "TaskResult",
    "TaskStatus",
    "TaskStep",
    "TaskTimeoutError",
    "Tick",
    "Timing",
    "TimingResolver",
    "YIELD",
    "__version__",
    "current_instance",
    "instance_context",
    "path",
    "point",
    "routed",
    "timing",
]
