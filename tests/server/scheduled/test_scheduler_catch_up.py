"""Startup catch-up for fires missed while the server was down (FS-SCHED-CATCHUP-01).

The laptop case this exists for: a ``FREQ=DAILY;BYHOUR=3`` task whose fire
time falls in the hours the machine is off. Arming only the next future
occurrence means the nightly job never runs, so :meth:`start` replays the
most recent missed occurrence — once, bounded, and never for a task with no
run history to measure the gap from.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

from omnigent.server.scheduled.scheduler import (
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

    def __call__(self, delay: float, factory: Any) -> object:
        del factory
        self.armed.append(delay)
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
    )
    return scheduler, fired, seam, clock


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


async def test_occurrence_inside_the_misfire_grace_is_left_to_the_timer() -> None:
    """A few seconds late is the timer's business, not a replay."""
    task = _FakeTask("hourly", rrule="FREQ=HOURLY", last_run_at=int(_BASE - _HOUR))
    scheduler, fired, _seam, _clock = _make([task], now=_BASE + MISFIRE_GRACE_TIME_S / 2)

    await scheduler.start()

    assert fired.calls == []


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
