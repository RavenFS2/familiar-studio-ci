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
  occurrence — a week offline is one catch-up, not seven). For a task that has
  never run, ``created_at`` is the baseline; otherwise ``last_run_at`` is.
  A fire that actually reaches an agent stamps ``last_run_at``, so an immediate
  restart finds nothing to replay; a refusal for want of a launch target does
  not (see ``_UNSERVED_ERROR_CODES`` in :mod:`omnigent.server.scheduled.fire`),
  because retiring an occurrence nothing ran would mark a nightly task as
  served every day while it never once executed. Pass ``catch_up_window_s=0``
  to restore the old skip-everything behavior.
* **Catch-up waits for a launch target.** ``start()`` runs during the server's
  own boot, seconds before a desktop self-host finishes connecting its tunnel.
  Replaying into that gap refuses every time, and since the refusal keeps the
  occurrence pending, the next restart just meets the same gap — a schedule
  that can never make progress. A catch-up worker therefore waits on the
  injected workspace-scoped ``catch_up_ready`` predicate for up to
  :data:`DEFAULT_CATCH_UP_READY_TIMEOUT_S` before replaying, and fires anyway
  when that runs out so the outcome is at least recorded.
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

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from omnigent.entities import ScheduledTask
from omnigent.server.scheduled.rrule import (
    RRuleTrigger,
    RRuleValidationError,
    get_previous_fire_time,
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

# Bound startup replay pressure. A large persisted backlog must not launch one
# concurrent callback per row and overwhelm the event loop or provider routes.
DEFAULT_CATCH_UP_CONCURRENCY = 4

# How long a catch-up worker waits for something to launch onto before firing
# anyway. ``start()`` runs while the server is still coming up and a desktop
# self-host connects its tunnel seconds later, so an unguarded replay races the
# platform's own boot and refuses for want of a host.
DEFAULT_CATCH_UP_READY_TIMEOUT_S = 120.0

# Bounds for the read-side missed-fire visibility (:func:`last_missed_epoch`).
# The lookback caps the rrule walk; the min age keeps a slot that is still
# legitimately dispatching (or being caught up at boot) from flapping to
# "missed" in the UI for a few seconds.
MISSED_VISIBILITY_LOOKBACK_S = 7 * 24 * 60 * 60
MISSED_MIN_AGE_S = 120

# Poll interval for that wait. Short enough that a host appearing at second one
# is not made to wait, long enough not to spin.
_CATCH_UP_READY_POLL_S = 1.0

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
    # Stable reference for dateutil's dtstart. INTERVAL>1 phase depends on it.
    schedule_anchor: datetime | None = None
    # Latest instant after which an occurrence may count as missed. For a task
    # that never ran this is its creation time; otherwise it is last_run_at.
    catch_up_baseline_epoch: float | None = None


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
    :param catch_up_ready: Optional predicate answering "can this workspace's
        fire reach a launch target right now". It receives the scheduled
        task's ``workspace_id`` so one tenant's host cannot release another
        tenant's replay. ``None`` keeps the unguarded behavior.
    :param catch_up_ready_timeout_s: How long that wait may last before the
        replay proceeds regardless, recording whatever the fire path decides.
    :param sleep: Awaitable delay used by that wait. Injectable so tests do not
        spend real time.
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
        catch_up_ready: Callable[[int], bool] | None = None,
        catch_up_ready_timeout_s: float = DEFAULT_CATCH_UP_READY_TIMEOUT_S,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._store = store
        self._on_fire = on_fire
        self._now = now
        self._schedule_call = schedule_call or _default_schedule_call
        self._cancel_call = cancel_call or _default_cancel_call
        self._catch_up_window_s = catch_up_window_s
        self._catch_up_ready = catch_up_ready
        self._catch_up_ready_timeout_s = catch_up_ready_timeout_s
        self._sleep = sleep
        self._jobs: dict[_JobKey, _Job] = {}
        self._running_keys: set[_JobKey] = set()
        self._catch_up_queue: deque[tuple[_Job, float]] = deque()
        self._pending_catch_up_jobs: dict[_JobKey, _Job] = {}
        self._catch_up_workers: set[asyncio.Task[None]] = set()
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
        self._schedule_catch_up_missed_fires()
        # Let scheduled catch-ups enter their callback without waiting for
        # long-running session creation to finish and delay server readiness.
        await asyncio.sleep(0)

    def stop(self) -> None:
        """Cancel timers and catch-up workers, then drop all registered jobs."""
        for job in self._jobs.values():
            if job.timer is not None:
                self._cancel_call(job.timer)
        self._catch_up_queue.clear()
        for worker in list(self._catch_up_workers):
            worker.cancel()
        self._pending_catch_up_jobs.clear()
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
                if self._pending_catch_up_jobs.get(key) is job:
                    self._pending_catch_up_jobs.pop(key, None)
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
        created_at = getattr(task, "created_at", None)
        last_run_at = getattr(task, "last_run_at", None)
        baseline_values = [
            float(value) for value in (created_at, last_run_at) if value is not None
        ]
        job = _Job(
            task_id=task.id,
            workspace_id=task.workspace_id,
            trigger=trigger,
            tz=_resolve_tz(task.timezone),
            schedule_anchor=datetime.fromtimestamp(
                float(created_at) if created_at is not None else self._now(),
                tz=_UTC,
            ),
            catch_up_baseline_epoch=max(baseline_values) if baseline_values else None,
        )
        self._jobs[(task.workspace_id, task.id)] = job
        self._arm(job)

    def _arm(self, job: _Job) -> None:
        """Compute the next fire and arm a (possibly capped) timer for it."""
        now_epoch = self._now()
        after = datetime.fromtimestamp(now_epoch, tz=_UTC)
        next_run = job.trigger.next_fire_after(after, job.tz, schedule_anchor=job.schedule_anchor)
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

    def _schedule_catch_up_missed_fires(self) -> int:
        """Queue one fire for each task whose occurrence was missed while down.

        Called by :meth:`start` after every timer is armed. Per job: find the
        most recent occurrence inside ``(last_run_at, now]``, and fire it if it
        is within the catch-up window. One fire per task at most, and a failing
        fire never aborts the sweep (or startup) — the timer for that task is
        already armed either way.

        :returns: How many catch-up fires were scheduled.
        """
        if self._catch_up_window_s <= 0:
            return 0
        queued = 0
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
                key = (job.workspace_id, job.task_id)
                if key in self._pending_catch_up_jobs:
                    continue
                self._pending_catch_up_jobs[key] = job
                self._catch_up_queue.append((job, occurrence))
                queued += 1
            except Exception:
                _logger.exception("scheduler: catch-up for task %s failed", job.task_id)
        if queued:
            self._ensure_catch_up_workers()
            _logger.info("scheduler: queued %d missed task catch-up fire(s)", queued)
        return queued

    def _ensure_catch_up_workers(self) -> None:
        """Run the catch-up queue with a small scheduler-owned worker pool."""
        if not self._started:
            return
        available = DEFAULT_CATCH_UP_CONCURRENCY - len(self._catch_up_workers)
        worker_count = min(available, len(self._catch_up_queue))
        for _ in range(worker_count):
            worker = asyncio.create_task(self._run_catch_up_worker())
            self._catch_up_workers.add(worker)
            worker.add_done_callback(self._catch_up_worker_done)

    async def _await_catch_up_readiness(self, workspace_id: int) -> None:
        """Wait, boundedly, until a catch-up replay has somewhere to launch.

        ``start()`` is called from the server's own startup, before a desktop
        self-host has finished connecting its tunnel. A replay fired into that
        gap is refused for want of a host — and since such a refusal leaves
        ``last_run_at`` untouched, the occurrence survives but nothing retries
        it until the next restart, which meets the same gap. Waiting a few
        seconds turns that standoff into a launch.

        Timing out still fires: an honest recorded failure beats a schedule
        that quietly does nothing.
        """
        if self._catch_up_ready is None:
            return
        deadline = self._now() + self._catch_up_ready_timeout_s
        probe_failure_logged = False
        while True:
            try:
                if self._catch_up_ready(workspace_id):
                    return
            except Exception:
                if not probe_failure_logged:
                    _logger.warning(
                        "scheduler: catch-up readiness probe failed; waiting boundedly",
                        exc_info=True,
                    )
                    probe_failure_logged = True
            if self._now() >= deadline:
                _logger.warning(
                    "scheduler: no launch target appeared within %.0fs; firing the "
                    "catch-up anyway so the outcome is recorded",
                    self._catch_up_ready_timeout_s,
                )
                return
            await self._sleep(_CATCH_UP_READY_POLL_S)

    async def _run_catch_up_worker(self) -> None:
        """Drain queued missed fires while rejecting jobs from stale lifecycles."""
        while self._catch_up_queue:
            job, occurrence = self._catch_up_queue.popleft()
            key = (job.workspace_id, job.task_id)
            try:
                if self._jobs.get(key) is not job:
                    _logger.debug("scheduler: stale catch-up for task %s skipped", job.task_id)
                    continue
                await self._await_catch_up_readiness(job.workspace_id)
                await self._fire_job(job, scheduled_epoch=occurrence, catch_up=True)
            finally:
                if self._pending_catch_up_jobs.get(key) is job:
                    self._pending_catch_up_jobs.pop(key, None)

    def _catch_up_worker_done(self, worker: asyncio.Task[None]) -> None:
        """Retire a worker, retrieve failures, and refill capacity if needed."""
        self._catch_up_workers.discard(worker)
        if not worker.cancelled():
            try:
                worker.result()
            except Exception:
                _logger.exception("scheduler: catch-up worker failed")
        if self._started and self._catch_up_queue:
            self._ensure_catch_up_workers()

    def _last_missed_occurrence(self, job: _Job) -> float | None:
        """Return the latest occurrence in ``(last_run_at, now]``, or ``None``.

        ``None`` means "nothing to catch up": neither creation nor prior-run
        time supplies a baseline, no occurrence fell after the baseline, or
        the latest occurrence is outside the bounded catch-up window.

        :param job: The registered job to examine.
        :returns: Epoch seconds of the occurrence to replay, or ``None``.
        """
        baseline = job.catch_up_baseline_epoch
        if baseline is None:
            return None
        now_epoch = self._now()
        latest_dt = job.trigger.previous_fire_at_or_before(
            datetime.fromtimestamp(now_epoch, tz=_UTC),
            job.tz,
            lookback=timedelta(seconds=self._catch_up_window_s),
            schedule_anchor=job.schedule_anchor,
        )
        if latest_dt is None:
            return None
        latest = latest_dt.timestamp()
        if now_epoch - latest > self._catch_up_window_s:
            _logger.info(
                "scheduler: task %s missed occurrence is %.0fs old, outside the "
                "%.0fs catch-up window; not replaying",
                job.task_id,
                now_epoch - latest,
                self._catch_up_window_s,
            )
            return None
        if latest <= baseline:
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
        key = (job.workspace_id, job.task_id)
        if self._jobs.get(key) is not job:
            _logger.debug("scheduler: stale fire for task %s skipped", job.task_id)
            return False
        if (
            job.running
            or key in self._running_keys
            or (not catch_up and self._pending_catch_up_jobs.get(key) is job)
        ):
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
        self._running_keys.add(key)
        try:
            await self._on_fire(job.workspace_id, job.task_id)
            return True
        except Exception:
            _logger.exception("scheduler: on_fire for task %s failed", job.task_id)
            return False
        finally:
            job.running = False
            self._running_keys.discard(key)


# Strong references to timer fire coroutines. Catch-up workers are owned by the
# scheduler instance; default timer callbacks live here until completion.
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


def last_missed_epoch(
    task: ScheduledTask,
    *,
    now_epoch: float,
    lookback_s: float = MISSED_VISIBILITY_LOOKBACK_S,
    min_age_s: float = MISSED_MIN_AGE_S,
) -> int | None:
    """The most recent occurrence this task did NOT run, or ``None``.

    Pure read-side computation for the API's ``last_missed_at`` field: an
    occurrence counts as missed when it is older than ``min_age_s`` (so an
    in-flight dispatch or a boot-time catch-up doesn't flap to "missed" for a
    few seconds), the task already existed at that instant, and no fire
    happened at or after it. Malformed or exhausted rules read as ``None`` —
    visibility must never break the read endpoints.

    :param task: The persisted task (duck-typed: ``rrule``, ``timezone``,
        ``created_at``, ``last_run_at``).
    :param now_epoch: Current epoch seconds.
    :param lookback_s: How far back to search for an occurrence.
    :param min_age_s: Dispatch grace before a slot may be reported missed.
    :returns: Epoch seconds of the missed occurrence, or ``None``.
    """
    created_at = getattr(task, "created_at", None)
    if created_at is None:
        return None
    try:
        prev = get_previous_fire_time(
            task.rrule,
            datetime.fromtimestamp(now_epoch, tz=_UTC),
            _resolve_tz(getattr(task, "timezone", None)),
            lookback=timedelta(seconds=lookback_s),
        )
    except RRuleValidationError:
        return None
    if prev is None:
        return None
    prev_epoch = prev.timestamp()
    if now_epoch - prev_epoch < min_age_s:
        return None
    last_run_at = getattr(task, "last_run_at", None)
    floor = (
        float(created_at) if last_run_at is None else max(float(created_at), float(last_run_at))
    )
    if prev_epoch <= floor:
        return None
    return int(prev_epoch)
