"""Startup catch-up for fires missed while the server was down (FS-SCHED-CATCHUP-01).

The laptop case this exists for: a ``FREQ=DAILY;BYHOUR=3`` task whose fire
time falls in the hours the machine is off. Arming only the next future
occurrence means the nightly job never runs, so :meth:`start` replays the
most recent missed occurrence — once, bounded, and never for a task with no
run history to measure the gap from.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

from omnigent.server.scheduled.scheduler import (
    DEFAULT_CATCH_UP_CONCURRENCY,
    DEFAULT_CATCH_UP_READY_TIMEOUT_S,
    DEFAULT_CATCH_UP_WINDOW_S,
    MISFIRE_GRACE_TIME_S,
    ScheduledTaskScheduler,
)

_HOUR = 3600.0
_DAY = 24 * _HOUR

# A Wednesday 00:00:00 UTC, so "03:00 daily" occurrences are easy to reason about.
_BASE = datetime(2026, 8, 26, 0, 0, 0, tzinfo=UTC).timestamp()


@dataclass
class _FakeTask:
    """The slice of ``ScheduledTask`` the scheduler reads, plus ``last_run_at``."""

    id: str
    rrule: str = "FREQ=DAILY;BYHOUR=3;BYMINUTE=0"
    timezone: str = "UTC"
    state: str = "active"
    workspace_id: int = 0
    created_at: int | None = None
    last_run_at: int | None = None


class _FakeStore:
    def __init__(self, tasks: list[_FakeTask]) -> None:
        self._tasks = tasks

    def list_active_all_workspaces(self) -> list[_FakeTask]:
        return [t for t in self._tasks if t.state == "active"]


class _FakeClock:
    def __init__(self, start: float) -> None:
        self._t = start

    def now(self) -> float:
        return self._t

    def advance(self, seconds: float) -> None:
        self._t += seconds


class _FakeSeam:
    """Records armed delays without running any real timer."""

    def __init__(self) -> None:
        self.armed: list[float] = []
        self.factories: list[Any] = []

    def __call__(self, delay: float, factory: Any) -> object:
        self.armed.append(delay)
        self.factories.append(factory)
        return object()

    def cancel(self, handle: object) -> None:
        del handle


@dataclass
class _Fired:
    calls: list[tuple[int, str]] = field(default_factory=list)

    async def on_fire(self, workspace_id: int, scheduled_task_id: str) -> None:
        self.calls.append((workspace_id, scheduled_task_id))


def _make(
    tasks: list[_FakeTask],
    *,
    now: float,
    catch_up_window_s: float = DEFAULT_CATCH_UP_WINDOW_S,
    on_fire: Any = None,
    catch_up_ready: Any = None,
    catch_up_ready_timeout_s: float = DEFAULT_CATCH_UP_READY_TIMEOUT_S,
    sleep: Any = None,
) -> tuple[ScheduledTaskScheduler, _Fired, _FakeSeam, _FakeClock]:
    fired = _Fired()
    clock = _FakeClock(now)
    seam = _FakeSeam()
    scheduler = ScheduledTaskScheduler(
        # The scheduler reads five fields off each row; the local stand-in
        # (which adds last_run_at) is deliberately narrower than ScheduledTask.
        store=cast(Any, _FakeStore(tasks)),
        on_fire=on_fire or fired.on_fire,
        now=clock.now,
        schedule_call=seam,
        cancel_call=seam.cancel,
        catch_up_window_s=catch_up_window_s,
        catch_up_ready=catch_up_ready,
        catch_up_ready_timeout_s=catch_up_ready_timeout_s,
        sleep=sleep or _instant_sleep(clock),
    )
    return scheduler, fired, seam, clock


async def _drain(turns: int = 50) -> None:
    """Give the scheduler's catch-up workers enough loop turns to finish."""
    for _ in range(turns):
        await asyncio.sleep(0)


def _instant_sleep(clock: _FakeClock) -> Any:
    """A ``sleep`` that only advances the fake clock, so waits cost no real time."""

    async def _sleep(seconds: float) -> None:
        clock.advance(seconds)

    return _sleep


async def test_daily_task_missed_overnight_fires_once_at_startup() -> None:
    """The whole point: 03:00 daily, machine off, server boots at 10:00."""
    task = _FakeTask("nightly", last_run_at=int(_BASE - _DAY + 3 * _HOUR))
    scheduler, fired, seam, _clock = _make([task], now=_BASE + 10 * _HOUR)

    await scheduler.start()

    assert fired.calls == [(0, "nightly")]
    # The future timer is armed regardless — catch-up must not consume it.
    assert len(seam.armed) == 1


async def test_a_week_offline_is_one_catch_up_not_seven() -> None:
    task = _FakeTask("nightly", last_run_at=int(_BASE - 6 * _DAY + 3 * _HOUR))
    scheduler, fired, _seam, _clock = _make([task], now=_BASE + 10 * _HOUR)

    await scheduler.start()

    assert fired.calls == [(0, "nightly")]


async def test_replayed_occurrence_is_the_most_recent_missed_one() -> None:
    seen: list[float] = []
    task = _FakeTask("nightly", last_run_at=int(_BASE - 3 * _DAY + 3 * _HOUR))
    scheduler, _fired, _seam, _clock = _make([task], now=_BASE + 10 * _HOUR)

    real_fire = scheduler._fire_job

    async def spy(job: Any, *, scheduled_epoch: float, catch_up: bool = False) -> bool:
        seen.append(scheduled_epoch)
        return await real_fire(job, scheduled_epoch=scheduled_epoch, catch_up=catch_up)

    scheduler._fire_job = spy  # type: ignore[method-assign]
    await scheduler.start()

    assert len(seen) == 1
    # Today's 03:00, not the 03:00 of two days ago.
    assert seen[0] == _BASE + 3 * _HOUR


async def test_task_that_never_ran_is_not_caught_up() -> None:
    """No ``last_run_at`` means no baseline — a fresh task must not fire on boot."""
    scheduler, fired, seam, _clock = _make(
        [_FakeTask("fresh", last_run_at=None)], now=_BASE + 10 * _HOUR
    )

    await scheduler.start()

    assert fired.calls == []
    assert len(seam.armed) == 1


async def test_task_created_before_its_first_missed_occurrence_is_caught_up() -> None:
    """Creation time is the baseline when a task has never run."""
    task = _FakeTask(
        "fresh-nightly",
        created_at=int(_BASE - _DAY),
        last_run_at=None,
    )
    scheduler, fired, seam, _clock = _make([task], now=_BASE + 10 * _HOUR)

    await scheduler.start()

    assert fired.calls == [(0, "fresh-nightly")]
    assert len(seam.armed) == 1


async def test_no_missed_occurrence_means_no_catch_up() -> None:
    """Ran at 03:00 today, boot at 10:00 the same day: nothing was missed."""
    task = _FakeTask("nightly", last_run_at=int(_BASE + 3 * _HOUR))
    scheduler, fired, _seam, _clock = _make([task], now=_BASE + 10 * _HOUR)

    await scheduler.start()

    assert fired.calls == []


async def test_occurrence_older_than_the_window_is_history_not_a_pending_job() -> None:
    """The missed 03:00 is 7h old; a 2h window declares it history.

    Note what is NOT tested here: "the task has not run for 40 days". A daily
    rule still has an occurrence a few hours ago no matter how long the gap
    is, and replaying that one is exactly the point — the window bounds the
    age of the *occurrence*, never the length of the outage.
    """
    task = _FakeTask("nightly", last_run_at=int(_BASE - 40 * _DAY))
    scheduler, fired, _seam, _clock = _make(
        [task], now=_BASE + 10 * _HOUR, catch_up_window_s=2 * _HOUR
    )

    await scheduler.start()

    assert fired.calls == []


async def test_long_outage_still_replays_the_recent_occurrence() -> None:
    """Forty days down, default window: today's 03:00 is still worth firing."""
    task = _FakeTask("nightly", last_run_at=int(_BASE - 40 * _DAY))
    scheduler, fired, _seam, _clock = _make([task], now=_BASE + 10 * _HOUR)

    await scheduler.start()

    assert fired.calls == [(0, "nightly")]


async def test_hourly_task_after_more_than_1024_missed_slots_replays_recent_slot() -> None:
    """A bounded lookup must search the recent window, not walk from an old run."""
    task = _FakeTask(
        "hourly",
        rrule="FREQ=HOURLY",
        created_at=int(_BASE - 90 * _DAY),
        last_run_at=int(_BASE - 90 * _DAY),
    )
    scheduler, fired, _seam, _clock = _make([task], now=_BASE + 10 * _HOUR + 15 * 60)

    await scheduler.start()

    assert fired.calls == [(0, "hourly")]


async def test_interval_rule_keeps_its_creation_phase_for_catch_up_and_next_fire() -> None:
    """Reverse lookup must not re-anchor INTERVAL rules at the lookback edge."""
    created = datetime(2026, 1, 1, 0, 0, tzinfo=UTC).timestamp()
    last_real_slot = datetime(2026, 1, 13, 9, 0, tzinfo=UTC).timestamp()
    now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC).timestamp()
    task = _FakeTask(
        "interval-3",
        rrule="FREQ=DAILY;INTERVAL=3;BYHOUR=9;BYMINUTE=0",
        created_at=int(created),
        last_run_at=int(last_real_slot),
    )
    scheduler, fired, _seam, _clock = _make([task], now=now)

    await scheduler.start()

    assert fired.calls == []
    assert (
        scheduler.next_run_at("interval-3") == datetime(2026, 1, 16, 9, 0, tzinfo=UTC).isoformat()
    )


async def test_occurrence_just_before_start_is_caught_up_not_skipped_to_next_slot() -> None:
    """At startup the timer is armed for the future and cannot own a past slot."""
    task = _FakeTask("hourly", rrule="FREQ=HOURLY", last_run_at=int(_BASE - _HOUR))
    scheduler, fired, _seam, _clock = _make([task], now=_BASE + MISFIRE_GRACE_TIME_S / 2)

    await scheduler.start()

    assert fired.calls == [(0, "hourly")]


async def test_zero_window_disables_catch_up_entirely() -> None:
    task = _FakeTask("nightly", last_run_at=int(_BASE - _DAY + 3 * _HOUR))
    scheduler, fired, seam, _clock = _make([task], now=_BASE + 10 * _HOUR, catch_up_window_s=0)

    await scheduler.start()

    assert fired.calls == []
    assert len(seam.armed) == 1


async def test_a_failing_catch_up_does_not_abort_the_sweep_or_startup() -> None:
    calls: list[str] = []

    async def flaky(workspace_id: int, scheduled_task_id: str) -> None:
        del workspace_id
        calls.append(scheduled_task_id)
        if scheduled_task_id == "boom":
            raise RuntimeError("fire exploded")

    tasks = [
        _FakeTask("boom", last_run_at=int(_BASE - _DAY + 3 * _HOUR)),
        _FakeTask("ok", last_run_at=int(_BASE - _DAY + 3 * _HOUR)),
    ]
    scheduler, _fired, seam, _clock = _make(tasks, now=_BASE + 10 * _HOUR, on_fire=flaky)

    await scheduler.start()

    assert calls == ["boom", "ok"]
    assert len(seam.armed) == 2


async def test_start_does_not_wait_for_a_long_running_catch_up_fire() -> None:
    """Session creation may be long-lived; scheduler startup must still complete."""
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_fire(workspace_id: int, scheduled_task_id: str) -> None:
        del workspace_id, scheduled_task_id
        entered.set()
        await release.wait()

    task = _FakeTask(
        "slow",
        created_at=int(_BASE - _DAY),
        last_run_at=int(_BASE - _DAY + 3 * _HOUR),
    )
    scheduler, _fired, _seam, _clock = _make([task], now=_BASE + 10 * _HOUR, on_fire=slow_fire)
    start_task = asyncio.create_task(scheduler.start())
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    try:
        await asyncio.sleep(0)
        assert start_task.done()
    finally:
        release.set()
        await start_task


async def test_stop_restart_does_not_overlap_the_same_catch_up() -> None:
    """A stale callback from the prior lifecycle must fence its replacement."""
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0
    active = 0
    max_active = 0

    async def cancellation_resistant_fire(workspace_id: int, scheduled_task_id: str) -> None:
        nonlocal active, calls, max_active
        del workspace_id, scheduled_task_id
        calls += 1
        active += 1
        max_active = max(max_active, active)
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            # Model a callback that has crossed an external-effect boundary and
            # cannot disappear merely because the scheduler lifecycle stopped.
            await release.wait()
        finally:
            active -= 1

    task = _FakeTask(
        "restart-race",
        created_at=int(_BASE - _DAY),
        last_run_at=int(_BASE - _DAY + 3 * _HOUR),
    )
    scheduler, _fired, _seam, _clock = _make(
        [task], now=_BASE + 10 * _HOUR, on_fire=cancellation_resistant_fire
    )

    await scheduler.start()
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    scheduler.stop()
    await scheduler.start()
    try:
        for _ in range(5):
            await asyncio.sleep(0)
        assert calls == 1
        assert max_active == 1
    finally:
        release.set()
        for _ in range(5):
            await asyncio.sleep(0)


async def test_catch_up_callback_fan_out_is_bounded() -> None:
    """A large boot backlog must not launch one concurrent callback per row."""
    release = asyncio.Event()
    completed_all = asyncio.Event()
    total = 12
    calls = 0
    active = 0
    completed = 0
    max_active = 0

    async def held_fire(workspace_id: int, scheduled_task_id: str) -> None:
        nonlocal active, calls, completed, max_active
        del workspace_id, scheduled_task_id
        calls += 1
        active += 1
        max_active = max(max_active, active)
        try:
            await release.wait()
        finally:
            active -= 1
            completed += 1
            if completed == total:
                completed_all.set()

    tasks = [
        _FakeTask(
            f"backlog-{index}",
            created_at=int(_BASE - _DAY),
            last_run_at=int(_BASE - _DAY + 3 * _HOUR),
        )
        for index in range(total)
    ]
    scheduler, _fired, _seam, _clock = _make(tasks, now=_BASE + 10 * _HOUR, on_fire=held_fire)

    await scheduler.start()
    try:
        for _ in range(10):
            await asyncio.sleep(0)
        assert calls <= DEFAULT_CATCH_UP_CONCURRENCY
        assert max_active <= DEFAULT_CATCH_UP_CONCURRENCY
    finally:
        release.set()
        await asyncio.wait_for(completed_all.wait(), timeout=1.0)


async def test_second_start_after_a_catch_up_does_not_replay_it() -> None:
    """The fire stamps ``last_run_at``; a restart then finds nothing missed."""
    task = _FakeTask("nightly", last_run_at=int(_BASE - _DAY + 3 * _HOUR))
    scheduler, fired, _seam, clock = _make([task], now=_BASE + 10 * _HOUR)
    await scheduler.start()
    assert fired.calls == [(0, "nightly")]

    # What the real fire path does: persist the run against the row the next
    # boot re-reads.
    task.last_run_at = int(clock.now())
    scheduler.stop()
    await scheduler.start()

    assert fired.calls == [(0, "nightly")]


# ── waiting for a launch target (FS-SCHED-HOSTRACE-FIX-01) ──────────────────


async def test_catch_up_waits_for_a_launch_target_before_replaying() -> None:
    """The replay must not race the server's own boot.

    ``start()`` is called while the server is still coming up; a desktop
    self-host connects its tunnel seconds later. Firing into that gap is
    refused for want of a host, and because such a refusal leaves
    ``last_run_at`` untouched, the occurrence stays pending — so the next
    restart meets the same gap and the task never runs at all.
    """
    ready = False
    ready_at_fire: list[bool] = []

    def _is_ready(_workspace_id: int) -> bool:
        return ready

    async def _fire(workspace_id: int, scheduled_task_id: str) -> None:
        del workspace_id, scheduled_task_id
        ready_at_fire.append(ready)

    task = _FakeTask("nightly", last_run_at=int(_BASE - _DAY + 3 * _HOUR))
    scheduler, _fired, _seam, clock = _make(
        [task],
        now=_BASE + 10 * _HOUR,
        on_fire=_fire,
        catch_up_ready=_is_ready,
    )

    async def _sleep(seconds: float) -> None:
        nonlocal ready
        clock.advance(seconds)
        # The host tunnel comes up while the worker is waiting.
        ready = True

    scheduler._sleep = _sleep
    await scheduler.start()
    await _drain()

    assert ready_at_fire == [True], "the replay fired before a host was reachable"


async def test_catch_up_fires_anyway_when_no_launch_target_appears() -> None:
    """A bounded wait, not an indefinite one: silence must still be recorded.

    If no host ever arrives the fire proceeds and the fire path writes its
    honest failed run, which is strictly better than a schedule that quietly
    does nothing and leaves no evidence.
    """
    task = _FakeTask("nightly", last_run_at=int(_BASE - _DAY + 3 * _HOUR))
    scheduler, fired, _seam, clock = _make(
        [task],
        now=_BASE + 10 * _HOUR,
        catch_up_ready=lambda _workspace_id: False,
        catch_up_ready_timeout_s=5.0,
    )
    started_at = clock.now()

    await scheduler.start()
    await _drain()

    assert fired.calls == [(0, "nightly")]
    assert clock.now() - started_at >= 5.0, "gave up before the timeout elapsed"


async def test_catch_up_with_a_ready_target_does_not_wait() -> None:
    """A host already online must not pay the poll interval."""
    task = _FakeTask("nightly", last_run_at=int(_BASE - _DAY + 3 * _HOUR))
    scheduler, fired, _seam, clock = _make(
        [task],
        now=_BASE + 10 * _HOUR,
        catch_up_ready=lambda _workspace_id: True,
    )
    started_at = clock.now()

    await scheduler.start()
    await _drain()

    assert fired.calls == [(0, "nightly")]
    assert clock.now() == started_at


async def test_catch_up_readiness_is_scoped_to_the_jobs_workspace() -> None:
    """A host in one tenant must not release another tenant's catch-up."""
    checked_workspaces: list[int] = []

    def _workspace_ready(workspace_id: int) -> bool:
        checked_workspaces.append(workspace_id)
        return True

    task = _FakeTask(
        "nightly",
        workspace_id=42,
        last_run_at=int(_BASE - _DAY + 3 * _HOUR),
    )
    scheduler, fired, _seam, _clock = _make(
        [task],
        now=_BASE + 10 * _HOUR,
        catch_up_ready=_workspace_ready,
        catch_up_ready_timeout_s=1.0,
    )

    await scheduler.start()
    await _drain()
    scheduler.stop()

    assert checked_workspaces == [42]
    assert fired.calls == [(42, "nightly")]


async def test_waiting_catch_up_reserves_job_from_regular_timer() -> None:
    """A due timer must not overlap the same task's pending startup replay."""
    ready = False
    wait_started = asyncio.Event()
    release_wait = asyncio.Event()

    async def _sleep(_seconds: float) -> None:
        wait_started.set()
        await release_wait.wait()

    task = _FakeTask(
        "hourly",
        rrule="FREQ=HOURLY",
        created_at=int(_BASE),
        last_run_at=int(_BASE + 9 * _HOUR),
    )
    scheduler, fired, seam, clock = _make(
        [task],
        now=_BASE + 10 * _HOUR + 10 * 60,
        catch_up_ready=lambda _workspace_id: ready,
        sleep=_sleep,
    )

    await scheduler.start()
    await asyncio.wait_for(wait_started.wait(), timeout=1)
    clock.advance(50 * 60)
    await seam.factories[0]()
    ready = True
    release_wait.set()
    await _drain()
    scheduler.stop()

    assert fired.calls == [(0, "hourly")]


async def test_readiness_probe_failure_is_bounded_and_still_records_fire() -> None:
    """A broken readiness probe must not respawn workers forever."""
    probes = 0

    def _broken_probe(_workspace_id: int) -> bool:
        nonlocal probes
        probes += 1
        raise RuntimeError("probe failed")

    task = _FakeTask("nightly", last_run_at=int(_BASE - _DAY + 3 * _HOUR))
    scheduler, fired, _seam, _clock = _make(
        [task],
        now=_BASE + 10 * _HOUR,
        catch_up_ready=_broken_probe,
        catch_up_ready_timeout_s=2.0,
    )

    await scheduler.start()
    await _drain(10)
    scheduler.stop()

    assert probes >= 1
    assert fired.calls == [(0, "nightly")]
