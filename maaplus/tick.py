from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from enum import Enum
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, TypeVar, cast

from .geometry import PathInterpolator, Point, PointResolver, Rect
from .locator import _LOCATOR_TYPES, Locator
from .runtime import MatchResult, Runtime
from .timing import Timing, resolve as resolve_timing
from .vision import STILL_AREA, changed_area

if TYPE_CHECKING:
    import numpy

    from .task import ExecutionContext

StateT = TypeVar("StateT")
ValueT = TypeVar("ValueT")
CooldownDelay: TypeAlias = Timing | timedelta | Sequence[Timing | timedelta]
# Namespace for cooldown keys derived from an object's identity.
_BY_IDENTITY = object()


class ClickStatus(Enum):
    """Tri-state outcome of ``Tick.click_on()`` and ``Tick.click_first()``.

    Truthy only when input was actually sent (``CLICKED``), so ``if tick.click_on(...):`` stays
    backwards-compatible while callers that need to stop fallthrough during cooldown can inspect
    ``.matched`` or ``.cooling``. ``COOLING`` also covers a hit whose tap ``input_gate`` held back.
    """

    MISSED = "missed"
    COOLING = "cooling"
    CLICKED = "clicked"

    @property
    def matched(self) -> bool:
        return self is not ClickStatus.MISSED

    @property
    def cooling(self) -> bool:
        return self is ClickStatus.COOLING

    @property
    def clicked(self) -> bool:
        return self is ClickStatus.CLICKED

    def __bool__(self) -> bool:
        return self is ClickStatus.CLICKED


def _cooldown_key(key: object) -> object:
    """Index locators by identity so ``match()`` can reset them; keep other keys as given."""
    if isinstance(key, _LOCATOR_TYPES):
        return (_BY_IDENTITY, id(key))
    try:
        hash(key)
    except TypeError:
        return (_BY_IDENTITY, id(key))
    return key


@dataclass(frozen=True, slots=True)
class Tick:
    """One task-handler decision over one fixed screenshot.

    Every ``match()`` call uses the same image captured for this scheduler tick, while actions are
    forwarded to ``Runtime``. Task handlers receive a ``Tick`` directly; application code never
    needs to pass ``runtime`` and ``image`` separately.
    """

    runtime: Runtime
    image: numpy.ndarray
    execution: ExecutionContext | None = None
    # Whether, when this tick began, a higher-priority task was ready to preempt this task.
    # Returning ``YIELD`` at a safe point lets the scheduler hand off to it.
    preemption_pending: bool = False
    _on_progress: Callable[[int, int | None, str], None] | None = field(
        default=None, repr=False, compare=False,
    )
    _matches: dict[int, tuple[Locator, MatchResult]] = field(
        default_factory=dict, init=False, repr=False, compare=False,
    )
    _route_cache: dict[int, Any] = field(
        default_factory=dict, init=False, repr=False, compare=False,
    )
    # Set by a hit or an input; the scheduler clears it before the task handler runs so that
    # guard activity is not mistaken for the task's own progress.
    _active: bool = field(default=False, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.execution is None:
            from .task import ExecutionContext

            object.__setattr__(self, "execution", ExecutionContext(task_name="<detached>"))
        if self.image is not self.context._image:
            self.context._previous_image, self.context._image = self.context._image, self.image
            self.context._image_ms = self.elapsed_ms()

    @property
    def context(self) -> ExecutionContext:
        """State for this task execution, fresh for each scheduled run."""
        return cast("ExecutionContext", self.execution)

    @property
    def captured_ms(self) -> float:
        """When this snapshot was taken, on the clock of ``elapsed_ms()``.

        Guards and earlier matches have already spent time by the moment a handler asks for the
        time. Aim at anything that moves by this instead.
        """
        return self.context._image_ms

    @property
    def idle_ms(self) -> float:
        """How long nothing has been sent to the device. Infinite before the first input."""
        return self.runtime.idle_ms()

    def still(self) -> bool:
        """Whether the screen has come to rest since the previous snapshot.

        A page that fades or slides in changes nearly everywhere, an animated page at rest only in
        places. False on the first snapshot, which has nothing to be compared with.
        """
        before = self.context._previous_image
        return before is not None and changed_area(before, self.image) < STILL_AREA

    def outdated(self, limit_ms: float = 600) -> bool:
        """Whether recognition took so long that this snapshot is no longer safe to aim by.

        The first OCR of a process takes seconds, and the page may be gone by then. Take another
        snapshot. Never true for two in a row, because some pages are always this slow.
        """
        context = self.context
        if context._outdated is self.image:
            return True
        if self.elapsed_ms() - context._image_ms <= limit_ms or (
                context._outdated is not None and context._outdated is context._previous_image):
            return False
        context._outdated = self.image
        return True

    def state_of(self, factory: type[StateT] | Callable[[], StateT]) -> StateT:
        """Return this execution's state object for ``factory``, creating it on first use.

        Define the state as a class, usually a dataclass with defaults, and pass the class::

            @dataclass
            class FarmState:
                rounds: int = 0

            state = tick.state_of(FarmState)

        The same object comes back on every tick of this execution. A retry, a new submission,
        or the next periodic run starts from a fresh one. ``factory`` must be callable without
        arguments and hashable.
        """
        return self.context.state_of(factory)

    @property
    def active(self) -> bool:
        """Whether this tick has matched a locator or sent input since the handler began."""
        return self._active

    def _mark_active(self, active: bool = True) -> None:
        object.__setattr__(self, "_active", active)

    def elapsed_ms(self) -> float:
        """Milliseconds this execution has run, excluding pauses, preemption and guard holds.

        Record ``start = tick.elapsed_ms()`` and compare later readings against it to time a
        phase without counting time the task did not own the UI.
        """
        return self.context.elapsed_ms(monotonic())

    def match(
        self, locator: Locator, *, label: str | None = None, fresh: bool = False,
    ) -> MatchResult:
        """Recognize once per locator identity; ``fresh`` refreshes this tick's cache.

        A miss also resets the locator's ``cooldown()``, so pacing restarts from the first step
        the next time the element appears.
        """
        cached = self._matches.get(id(locator))
        if cached is not None and not fresh:
            result = cached[1]
        else:
            if label is None:
                result = self.runtime.match(locator, self.image)
            else:
                result = self.runtime.match(locator, self.image, label=label)
            self._matches[id(locator)] = (locator, result)
        if result.hit:
            self._mark_active()
        else:
            key = (_BY_IDENTITY, id(locator))
            self.context._cooldowns.pop(key, None)
            self.context._wall_cooldowns.pop(key, None)
        return result

    def match_any(self, *locators: Locator) -> tuple[Locator, MatchResult] | None:
        """Return the first locator that hits, with its result, or ``None`` when none do.

        Locators are tried in argument order and matching stops at the first hit.
        """
        if not locators:
            raise ValueError("match_any requires at least one locator")
        for locator in locators:
            result = self.match(locator)
            if result.hit:
                return locator, result
        return None

    def match_all(self, *locators: Locator) -> tuple[MatchResult, ...] | None:
        """Return every result in argument order when all locators hit, otherwise ``None``.

        Matching stops at the first miss.
        """
        if not locators:
            raise ValueError("match_all requires at least one locator")
        results: list[MatchResult] = []
        for locator in locators:
            result = self.match(locator)
            if not result.hit:
                return None
            results.append(result)
        return tuple(results)

    def _resolve_button(
        self,
        item: Locator | Button,
        cooldown: CooldownDelay | None,
        target: Rect | None,
        key: object = None,
    ) -> Button:
        if isinstance(item, Button):
            return Button(
                item.locator,
                item.target if target is None else target,
                item.cooldown_ms if cooldown is None else cooldown,
                item.key if key is None else key,
            )
        return Button(item, target, 0 if cooldown is None else cooldown, key)

    def click_on(
        self,
        locator: Locator | Button,
        *,
        cooldown: CooldownDelay | None = None,
        target: Rect | None = None,
        key: object = None,
    ) -> ClickStatus:
        """Click a hit when ready. Truthy only when input was sent; inspect ``.matched``/``.cooling``.

        The cooldown belongs to the locator and restarts whenever it misses, so a control that
        blinks during an animation can be tapped again at once. Pass ``key`` to pace the action
        itself: such a cooldown survives misses until ``reset_cooldown(key)``.
        """
        button = self._resolve_button(locator, cooldown, target, key)
        result = self.match(button.locator)
        if not result:
            return ClickStatus.MISSED
        return ClickStatus.CLICKED if button.press(self, result) else ClickStatus.COOLING

    def click_first(
        self,
        *locators: Locator | Button,
        cooldown: CooldownDelay | None = None,
        target: Rect | None = None,
        key: object = None,
    ) -> ClickStatus:
        """Act on the first visible locator/button. A cooling hit still stops lower priorities.

        When the items are alternative looks of one action, pass ``key`` so that they share one
        cooldown. Otherwise the next item can repeat the action as soon as the first one fades.
        """
        if not locators:
            raise ValueError("click_first requires at least one locator or Button")
        for item in locators:
            button = self._resolve_button(item, cooldown, target, key)
            result = self.match(button.locator)
            if result:
                return ClickStatus.CLICKED if button.press(self, result) else ClickStatus.COOLING
        return ClickStatus.MISSED

    def cooldown(
        self,
        key: object,
        delay: CooldownDelay,
        *,
        clock: Literal["execution", "wall"] = "execution",
    ) -> bool:
        """Return whether the action identified by ``key`` may run now, and start its cooldown.

        A single ``delay`` gives a fixed cooldown. A non-empty sequence gives stepped backoff:
        each permitted action waits for the next entry, and the last entry repeats. Passing a
        locator as ``key`` ties the pacing to that element, so a miss in ``match()`` resets it.
        Use ``clock="wall"`` inside ``GuardResult.HOLD`` guards where ``elapsed_ms()`` is frozen.
        """
        if isinstance(delay, (str, bytes)):
            raise TypeError("cooldown delay must be a timing or a sequence of timings")
        if isinstance(delay, Sequence):
            steps = tuple(delay)
            if not steps:
                raise ValueError("cooldown delay sequence must not be empty")
        else:
            steps = (delay,)
        if clock not in ("execution", "wall"):
            raise ValueError("cooldown clock must be 'execution' or 'wall'")

        from .task import _Cooldown

        index = _cooldown_key(key)
        cooldowns = self.context._wall_cooldowns if clock == "wall" else self.context._cooldowns
        now = monotonic() * 1000 if clock == "wall" else self.elapsed_ms()
        record = cooldowns.get(index)
        if record is not None and now < record.next_allowed_ms:
            return False
        step = 0 if record is None else min(record.step + 1, len(steps) - 1)
        wait_ms = resolve_timing(steps[step], name="cooldown delay")
        cooldowns[index] = _Cooldown(key, now + wait_ms, step)
        return True

    def paced(
        self,
        key: object,
        delay: CooldownDelay,
        send: Callable[[], bool],
        *,
        clock: Literal["execution", "wall"] = "execution",
    ) -> bool:
        """Run ``send`` when ``key`` is ready and return whether its input was sent.

        The cooldown only counts for an input that went out. One held back by ``input_gate`` or
        cancelled by a ``before_input`` guard leaves it as it was, so the next frame can try again.
        """
        index = _cooldown_key(key)
        cooldowns = self.context._wall_cooldowns if clock == "wall" else self.context._cooldowns
        previous = cooldowns.get(index)
        if not self.cooldown(key, delay, clock=clock):
            return False
        sent = False
        try:
            sent = send()
        finally:
            if not sent:
                if previous is None:
                    cooldowns.pop(index, None)
                else:
                    cooldowns[index] = previous
        return sent

    def reset_cooldown(
        self, key: object, *, clock: Literal["execution", "wall"] | None = None,
    ) -> None:
        """Forget the cooldown for ``key`` so its next action is allowed immediately."""
        index = _cooldown_key(key)
        if clock in (None, "execution"):
            self.context._cooldowns.pop(index, None)
        if clock in (None, "wall"):
            self.context._wall_cooldowns.pop(index, None)

    def steady(
        self,
        key: object,
        value: ValueT | None,
        frames: int = 2,
        *,
        equals: Callable[[ValueT, ValueT], bool] | None = None,
    ) -> ValueT | None:
        """Return ``value`` once ``frames`` consecutive ticks agree; ``None`` resets the streak."""
        if isinstance(frames, bool) or not isinstance(frames, int) or frames < 1:
            raise ValueError("steady frames must be a positive integer")
        index = _cooldown_key(key)
        store = self.context._steady
        if value is None:
            store.pop(index, None)
            return None
        previous = store.get(index)
        same = previous is not None and (
            equals(previous[0], value) if equals is not None else previous[0] == value
        )
        count = previous[1] + 1 if same else 1
        store[index] = (value, count)
        return value if count >= frames else None

    def sustained(
        self, key: object, active: bool, duration: Timing | timedelta, *, max_gap: float | None = None,
    ) -> bool:
        """Return True once ``active`` stays continuously True for ``duration`` ms on ``elapsed_ms``.

        Time between two calls counts as active. With ``max_gap``, a longer silence starts over.
        """
        index = _cooldown_key(key)
        store = self.context._sustained
        if not active:
            store.pop(index, None)
            return False
        limit_ms = resolve_timing(duration, name="duration")
        now = self.elapsed_ms()
        started, seen = store.get(index, (now, now))
        if max_gap is not None and now - seen > max_gap:
            started = now
        store[index] = started, now
        return now - started >= limit_ms

    def report_progress(self, completed: int, total: int | None = None, message: str = "") -> None:
        """Emit a structured ``EventKind.TASK_PROGRESS`` event for listeners."""
        if self._on_progress is not None:
            self._on_progress(completed, total, message)

    def draw(
        self, *boxes: Rect, label: str = "debug",
        color: tuple[int, int, int] = (64, 224, 128),
    ) -> Path | None:
        """Save this snapshot with boxes; return None when debug is disabled."""
        return self.runtime.draw(self.image, *boxes, label=label, color=color)

    def mark(self, tag: str, *, label: str = "") -> None:
        """Keep this snapshot as the latest evidence for ``tag`` until the next debug flush."""
        self.runtime.mark(tag, self.image, label=label)

    def click_key(self, key: int) -> bool:
        """Send a platform key code. False when ``input_gate`` held it back."""
        self._mark_active()
        return self.runtime.click_key(key)

    def input_text(self, text: str) -> bool:
        """Type into the focused control. False when ``input_gate`` held it back."""
        self._mark_active()
        return self.runtime.input_text(text)

    def click(self, point: Point, duration: Timing | None = None) -> bool:
        """Click one exact point. False when ``input_gate`` held it back."""
        self._mark_active()
        return self.runtime.click(point, duration)

    def click_area(
        self,
        area: Rect,
        resolver: PointResolver | None = None,
        duration: Timing | None = None,
    ) -> bool:
        """Click a point inside ``area``. False when ``input_gate`` held it back."""
        self._mark_active()
        return self.runtime.click_area(area, resolver=resolver, duration=duration)

    def swipe(
        self,
        points: Sequence[Point],
        duration: Timing | None = None,
        *,
        interpolation: PathInterpolator | None = None,
    ) -> bool:
        """Swipe along ``points``. False when ``input_gate`` held it back or cut it short."""
        self._mark_active()
        return self.runtime.swipe(points, duration, interpolation=interpolation)


@dataclass(frozen=True, slots=True)
class Button:
    """A locator, optional fixed click area and per-execution action cooldown.

    ``key`` paces the action independently of the locator; see ``Tick.click_on()``.
    """

    locator: Locator
    target: Rect | None = None
    cooldown_ms: CooldownDelay = 0
    key: object = None

    def press(self, tick: Tick, result: MatchResult) -> bool:
        """Return whether the tap was sent: not on a miss, while cooling, or when input is gated."""
        if not result:
            return False
        area = result.box if self.target is None else self.target
        if area is None:
            raise RuntimeError("Matched button has no clickable box")
        key = self.locator if self.key is None else self.key
        return tick.paced(key, self.cooldown_ms, lambda: tick.click_area(area))
