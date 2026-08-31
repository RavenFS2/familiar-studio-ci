"""In-process RRULE scheduler for recurring scheduled tasks.

:class:`ScheduledTaskScheduler` owns one self-rearming timer per active scheduled
task. It is the timing engine only: when a task is due it invokes an injected
``on_fire`` callback and immediately re-arms for the next occurrence. Creating
the agent session that actually runs the task is the callback's job — supplied
by the caller, never by this module.

Design notes:

* **Source of truth is the DB.** :meth:`ScheduledTaskScheduler.start` loads every
  active task via ``store.list_active_all_workspaces()`` and arms a timer for
  each. There is no in-memory schedule state beyond the live timers.
* **Missed fires are caught up once at startup.** On a laptop the server is
  down most of the day, so a ``FREQ=DAILY`` task at 03:30 simply never ran:
  arming only the next future occurrence means a nightly job can go weeks
  without firing. :meth:`ScheduledTaskScheduler.start` therefore asks, per
  task, whether an occurrence fell inside ``(last_run_at, now]``; if one did
  and it is no older than :data:`DEFAULT_CATCH_UP_WINDOW_S`, the task fires
  **once** for the most recent missed occurrence (never once per skipped
  occurrence — a week offline is one catch-up, not seven). A task that has
  never run has no baseline and is not caught up, and the fire itself stamps
  ``last_run_at``, so an immediate restart finds nothing to replay. Pass
  ``catch_up_window_s=0`` to restore the old skip-everything behavior.
* **Timer overlap policy is SKIP.** If an ``on_fire`` callback for the same job
  is still running when the next tick arrives, the tick is dropped. The fire
  path also tracks its own longer-running session creation work.
* **Misfire grace.** A tick that arrives more than :data:`MISFIRE_GRACE_TIME_S`
  after its scheduled time (e.g. the event loop was blocked) is skipped.
* **Long-delay safety.** A single timer is capped at :data:`_MAX_TIMER_DELAY_S`
  and re-armed on wake, so annual schedules don't rely on one multi-month timer.

Timing seams (``now`` / ``schedule_call`` / ``cancel_call``) are injectable so
tests can drive the scheduler with a fake clock and manual timer firing.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from omnigent.entities import ScheduledTask
from omnigent.server.scheduled.rrule import (
    RRuleTrigger,
    RRuleValidationError,
    validate_rrule,
)

_logger = logging.getLogger(__name__)

_UTC = ZoneInfo("UTC")

# A tick that arrives more than this many seconds after its scheduled time is
# treated as a misfire and skipped (event loop was blocked, clock jumped, etc.).
MISFIRE_GRACE_TIME_S = 30

# Cap for a single armed timer. Longer waits (e.g. annual schedules) are armed
# in chunks: we wake at the cap, notice we're not due yet, and re-arm. 24 days.
_MAX_TIMER_DELAY_S = 24 * 24 * 60 * 60

# Slop allowed when deciding whether a capped-timer wake has actually reached
# the scheduled time.
_DUE_TOLERANCE_S = 1.0

# How stale a missed occurrence may be and still be worth catching up at
# startup. Seven days covers "the laptop was closed over a holiday" while
# keeping the catch-up recognizably about the *current* schedule: a daily
# report older than this is history, not a pending job.
DEFAULT_CATCH_UP_WINDOW_S = 7 * 24 * 60 * 60

# Hard bound on the occurrence walk that finds the last missed fire. RRULEs are
# validated to fire at most hourly (rrule.MIN_INTERVAL_SECONDS), so a 7-day
# window needs ~168 steps; this only stops a pathological rule from spinning.
_MAX_CATCH_UP_SCAN_STEPS = 1024

# ``on_fire(workspace_id, scheduled_task_id)`` — invoked when a task is due. The
# caller creates the agent session under the provided workspace scope.
OnFire = Callable[[int, str], Awaitable[None]]
_JobKey = tuple[int, str]


class _ActiveTaskSource(Protocol):
    """The slice of ``ScheduledTaskStore`` the scheduler reads."""

    def list_active_all_workspaces(self) -> list[ScheduledTask]: ...


@dataclass
class _Job:
    """One registered task's live scheduling state."""

    task_id: str
    workspace_id: int
    trigger: RRuleTrigger
    tz: ZoneInfo
    next_run: datetime | None = None
    next_run_epoch: float | None = None
    timer: Any = None
    armed_capped: bool = False
    running: bool = False  # Drop overlapping on_fire callbacks.
    # ``ScheduledTask.last_run_at`` as of the boot-time load: the baseline the
    # startup catch-up measures missed occurrences from. ``None`` when the task
    # has never fired, which disables catch-up for it.
    last_run_epoch: float | None = None


def _resolve_tz(name: str | None) -> ZoneInfo:
    """Resolve an IANA timezone name, defaulting to UTC on missing/invalid."""
    if not name:
        return _UTC
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        _logger.warning("scheduler: unknown timezone %r, defaulting to UTC", name)
        return _UTC


class ScheduledTaskScheduler:
    """Arms one self-rearming timer per active scheduled task and fires the
    injected ``on_fire`` callback when each is due.

    :param store: Provides ``list_active_all_workspaces()`` for the boot-time
        schedule load.
    :param on_fire: Async callback invoked with ``(workspace_id,
        scheduled_task_id)`` when a task is due. Exceptions are caught and
        logged so a failing fire never stops the timer from re-arming.
    :param now: Returns the current epoch seconds. Injectable for tests;
        defaults to :func:`time.time`.
    :param schedule_call: Arms a timer: ``(delay_s, factory) -> handle`` where
        ``factory`` is a zero-arg callable returning the fire coroutine.
        Defaults to ``loop.call_later``.
    :param cancel_call: Cancels a handle returned by ``schedule_call``.
        Defaults to ``handle.cancel()``.
    :param catch_up_window_s: How stale a missed occurrence may be and still
        be fired once at startup (see the module docstring). ``0`` (or any
        non-positive value) disables catch-up entirely, restoring the
        arm-only-the-future behavior.
    """

    def __init__(
        self,
        store: _ActiveTaskSource,
        on_fire: OnFire,
        *,
        now: Callable[[], float] = time.time,
        schedule_call: Callable[[float, Callable[[], Any]], Any] | None = None,
        cancel_call: Callable[[Any], None] | None = None,
        catch_up_window_s: float = DEFAULT_CATCH_UP_WINDOW_S,
    ) -> None:
        self._store = store
        self._on_fire = on_fire
        self._now = now
        self._schedule_call = schedule_call or _default_schedule_call
        self._cancel_call = cancel_call or _default_cancel_call
        self._catch_up_window_s = catch_up_window_s
        self._jobs: dict[_JobKey, _Job] = {}
        self._started = False

    # ── lifecycle ────────────────────────────────────────────────────────────

    async def start(self) -> None:
        """Load every active task and arm a timer for each.

        A persisted task with a bad RRULE is logged and skipped — it must never
        abort server startup. Idempotent: a second call while already started is
        a no-op (the store is not re-read and no timers are re-armed); call
        :meth:`stop` first if you need to reload.
        """
        if self._started:
            _logger.debug("scheduler: start() called but already started; ignoring")
            return
        for task in self._store.list_active_all_workspaces():
            try:
                self._register(task)
            except RRuleValidationError as exc:
                _logger.warning(
                    "scheduler: skipping task %s with invalid rrule %r: %s",
                    task.id,
                    task.rrule,
                    exc,
                )
        self._started = True
        _logger.info("ScheduledTaskScheduler started with %d job(s)", len(self._jobs))
        # After every timer is armed, never before: a catch-up fire must not
        # leave a task without its future schedule if the fire raises.
        await self._catch_up_missed_fires()

    def stop(self) -> None:
        """Cancel every armed timer and drop all jobs."""
        for job in self._jobs.values():
            if job.timer is not None:
                self._cancel_call(job.timer)
        self._jobs.clear()
        self._started = False

    # ── CRUD sync (keeps timers in sync with row changes) ─────────────────────

    def add(self, task: ScheduledTask) -> None:
        """Register a task if it is active. No-op for paused/deleted tasks."""
        if task.state != "active":
            return
        try:
            self._register(task)
        except RRuleValidationError as exc:
            _logger.warning(
                "scheduler: cannot add task %s with invalid rrule %r: %s",
                task.id,
                task.rrule,
                exc,
            )

    def update(self, task: ScheduledTask) -> None:
        """Re-sync a task after a row change: drop then re-add (if active)."""
        self.remove(task.id)
        self.add(task)

    def remove(self, task_id: str) -> None:
        """Cancel and forget a task's timer. Idempotent."""
        for key, job in list(self._jobs.items()):
            if job.task_id == task_id:
                self._jobs.pop(key, None)
                if job.timer is not None:
                    self._cancel_call(job.timer)

    # ── introspection ─────────────────────────────────────────────────────────

    @property
    def job_count(self) -> int:
        """Number of currently registered jobs."""
        return len(self._jobs)

    @property
    def is_started(self) -> bool:
        """Whether :meth:`start` has run."""
        return self._started

    def next_run_at(self, task_id: str) -> str | None:
        """ISO-8601 timestamp of a task's next fire, or ``None`` if not armed."""
        job = next((j for j in self._jobs.values() if j.task_id == task_id), None)
        if job is None or job.next_run is None:
            return None
        return job.next_run.isoformat()

    # ── firing ─────────────────────────────────────────────────────────────────

    async def fire(self, task_id: str) -> bool:
        """Fire a task immediately, respecting the overlap (SKIP) policy.

        Used by tests and by an out-of-band trigger; the timer path uses the
        internal fire-and-rearm. Returns ``True`` if ``on_fire`` was invoked.

        :param task_id: The task to fire.
        :returns: ``True`` if fired, ``False`` if skipped or unknown.
        """
        job = next((j for j in self._jobs.values() if j.task_id == task_id), None)
        if job is None:
            return False
        return await self._fire_job(job, scheduled_epoch=self._now())

    # ── internals ────────────────────────────────────────────────────────────

    def _register(self, task: ScheduledTask) -> None:
        """Validate the task's rrule and arm its timer, replacing any existing."""
        trigger = validate_rrule(task.rrule)
        self.remove(task.id)  # replace_existing semantics
        last_run_at = getattr(task, "last_run_at", None)
        job = _Job(
            task_id=task.id,
            workspace_id=task.workspace_id,
            trigger=trigger,
            tz=_resolve_tz(task.timezone),
            last_run_epoch=float(last_run_at) if last_run_at else None,
        )
        self._jobs[(task.workspace_id, task.id)] = job
        self._arm(job)

    def _arm(self, job: _Job) -> None:
        """Compute the next fire and arm a (possibly capped) timer for it."""
        now_epoch = self._now()
        after = datetime.fromtimestamp(now_epoch, tz=_UTC)
        next_run = job.trigger.next_fire_after(after, job.tz)
        if next_run is None:
            job.next_run = None
            job.next_run_epoch = None
            job.timer = None
            return
        job.next_run = next_run
        job.next_run_epoch = next_run.timestamp()

        delay = job.next_run_epoch - now_epoch
        if delay < 0:
            delay = 0.0
        job.armed_capped = delay > _MAX_TIMER_DELAY_S
        if job.armed_capped:
            delay = _MAX_TIMER_DELAY_S
        job.timer = self._schedule_call(delay, lambda: self._fire_and_rearm(job))

    async def _fire_and_rearm(self, job: _Job) -> None:
        """Timer callback: fire if due, then always re-arm for the next slot."""
        try:
            now_epoch = self._now()
            scheduled = job.next_run_epoch
            # A capped timer wakes before the real fire time — re-arm, don't fire.
            early_wake = (
                job.armed_capped
                and scheduled is not None
                and scheduled - now_epoch > _DUE_TOLERANCE_S
            )
            if not early_wake and scheduled is not None:
                await self._fire_job(job, scheduled_epoch=scheduled)
        finally:
            # Only re-arm if the job is still registered (it may have been
            # removed mid-fire).
            if self._jobs.get((job.workspace_id, job.task_id)) is job:
                self._arm(job)

    async def _catch_up_missed_fires(self) -> int:
        """Fire once for each task whose occurrence was missed while down.

        Called by :meth:`start` after every timer is armed. Per job: find the
        most recent occurrence inside ``(last_run_at, now]``, and fire it if it
        is within the catch-up window. One fire per task at most, and a failing
        fire never aborts the sweep (or startup) — the timer for that task is
        already armed either way.

        :returns: How many tasks were caught up.
        """
        if self._catch_up_window_s <= 0:
            return 0
        fired = 0
        for job in list(self._jobs.values()):
            try:
                occurrence = self._last_missed_occurrence(job)
                if occurrence is None:
                    continue
                _logger.info(
                    "scheduler: catching up task %s missed at %s (%.0fs late)",
                    job.task_id,
                    datetime.fromtimestamp(occurrence, tz=_UTC).isoformat(),
                    self._now() - occurrence,
                )
                if await self._fire_job(job, scheduled_epoch=occurrence, catch_up=True):
                    fired += 1
            except Exception:
                _logger.exception("scheduler: catch-up for task %s failed", job.task_id)
        if fired:
            _logger.info("scheduler: caught up %d missed task fire(s)", fired)
        return fired

    def _last_missed_occurrence(self, job: _Job) -> float | None:
        """Return the latest occurrence in ``(last_run_at, now]``, or ``None``.

        ``None`` means "nothing to catch up": the task has never run (no
        baseline to measure a gap from), no occurrence fell in the gap, or the
        latest one that did is older than the catch-up window and is history
        rather than a pending job.

        The walk starts at ``last_run_at`` and steps forward through
        occurrences, keeping the last one that is still ``<= now``; the step
        count is bounded by :data:`_MAX_CATCH_UP_SCAN_STEPS`.

        :param job: The registered job to examine.
        :returns: Epoch seconds of the occurrence to replay, or ``None``.
        """
        last_run = job.last_run_epoch
        if last_run is None:
            return None
        now_epoch = self._now()
        cursor = last_run
        latest: float | None = None
        for _ in range(_MAX_CATCH_UP_SCAN_STEPS):
            candidate = job.trigger.next_fire_after(
                datetime.fromtimestamp(cursor, tz=_UTC), job.tz
            )
            if candidate is None:
                break
            candidate_epoch = candidate.timestamp()
            if candidate_epoch > now_epoch:
                break
            latest = candidate_epoch
            cursor = candidate_epoch
        if latest is None:
            return None
        # Within the grace period the ordinary timer path owns this occurrence;
        # replaying it here would double-fire a task that is merely a few
        # seconds late.
        if now_epoch - latest <= MISFIRE_GRACE_TIME_S:
            return None
        if now_epoch - latest > self._catch_up_window_s:
            _logger.info(
                "scheduler: task %s missed occurrence is %.0fs old, outside the "
                "%.0fs catch-up window; not replaying",
                job.task_id,
                now_epoch - latest,
                self._catch_up_window_s,
            )
            return None
        return latest

    async def _fire_job(
        self, job: _Job, *, scheduled_epoch: float, catch_up: bool = False
    ) -> bool:
        """Invoke ``on_fire`` for a job, applying overlap + misfire policy.

        :param job: The registered job to fire.
        :param scheduled_epoch: The occurrence this fire is for.
        :param catch_up: When ``True`` the misfire-grace check is bypassed —
            a startup catch-up is *deliberately* late, and the grace window
            exists to drop accidentally-late ticks (blocked loop, clock jump),
            not intentional replays. The overlap (SKIP) policy still applies.
        :returns: ``True`` if ``on_fire`` was invoked, ``False`` if skipped.
        """
        if job.running:
            _logger.debug("scheduler: task %s still running, skipping tick", job.task_id)
            return False
        now_epoch = self._now()
        if not catch_up and now_epoch - scheduled_epoch > MISFIRE_GRACE_TIME_S:
            _logger.info(
                "scheduler: task %s misfire (%.0fs late), skipping",
                job.task_id,
                now_epoch - scheduled_epoch,
            )
            return False
        job.running = True
        try:
            await self._on_fire(job.workspace_id, job.task_id)
            return True
        except Exception:
            _logger.exception("scheduler: on_fire for task %s failed", job.task_id)
            return False
        finally:
            job.running = False


# Strong references to in-flight fire coroutines. ``loop.create_task`` only
# holds a weak reference, so without this a fire could be garbage-collected
# mid-flight; we discard each task from the set when it completes.
_PENDING_FIRES: set[Any] = set()


def _default_schedule_call(delay: float, factory: Callable[[], Any]) -> Any:
    """Arm a real ``loop.call_later`` timer that spawns the fire coroutine."""
    import asyncio

    # All arm sites run inside the event loop (start() and the timer callback),
    # so the running loop is always available.
    loop = asyncio.get_running_loop()

    def _tick() -> None:
        result = factory()
        if result is not None:
            task = asyncio.ensure_future(result)
            _PENDING_FIRES.add(task)
            task.add_done_callback(_PENDING_FIRES.discard)

    return loop.call_later(delay, _tick)


def _default_cancel_call(handle: Any) -> None:
    """Cancel a ``loop.call_later`` handle."""
    handle.cancel()
