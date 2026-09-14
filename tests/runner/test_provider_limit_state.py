"""Tests for :mod:`omnigent.runner.provider_limit_state`."""

from __future__ import annotations

import multiprocessing
from pathlib import Path

import pytest

from omnigent.runner.provider_limit_state import (
    STATE_PATH_ENV_VAR,
    PendingLimitWait,
    clear_pending_wait,
    default_state_path,
    load_pending_waits,
    record_pending_wait,
)


def _wait(session_id: str, attempts: int = 1) -> PendingLimitWait:
    return PendingLimitWait(
        session_id=session_id,
        agent_id="ag_1",
        resume_at=1_788_380_000.0,
        attempts=attempts,
        resets_at="13:10 UTC",
        message="You've hit your session limit · resets 1:10pm (UTC)",
        recorded_at=1_788_376_400.0,
    )


def _record_after_barrier(path: str, session_id: str, barrier: object) -> None:
    """Record one wait after every writer process is ready."""
    barrier.wait()  # type: ignore[attr-defined]
    record_pending_wait(_wait(session_id), Path(path))


def _rewrite_after_barrier(path: str, barrier: object) -> None:
    """Repeatedly replace one record while reader processes are active."""
    barrier.wait()  # type: ignore[attr-defined]
    for attempts in range(1, 65):
        record_pending_wait(_wait("conv_seed", attempts=attempts), Path(path))


def _read_after_barrier(path: str, barrier: object, results: object) -> None:
    """Report how often a reader saw an impossible empty registry."""
    barrier.wait()  # type: ignore[attr-defined]
    empty_reads = sum(not load_pending_waits(Path(path)) for _ in range(128))
    results.put(empty_reads)  # type: ignore[attr-defined]


def test_round_trip_and_clear(tmp_path: Path) -> None:
    path = tmp_path / "runner" / "provider-limit-waits.json"
    assert load_pending_waits(path) == {}

    record_pending_wait(_wait("conv_a"), path)
    record_pending_wait(_wait("conv_b", attempts=2), path)
    loaded = load_pending_waits(path)
    assert loaded == {"conv_a": _wait("conv_a"), "conv_b": _wait("conv_b", attempts=2)}

    # Re-recording replaces, never duplicates.
    record_pending_wait(_wait("conv_a", attempts=3), path)
    assert load_pending_waits(path)["conv_a"].attempts == 3

    assert clear_pending_wait("conv_a", path) is True
    assert clear_pending_wait("conv_a", path) is False
    assert set(load_pending_waits(path)) == {"conv_b"}
    # The write is atomic: no temp files are left next to the state file.
    assert not list(path.parent.glob(".provider-limit-*.tmp"))


def test_concurrent_runner_processes_preserve_every_wait(tmp_path: Path) -> None:
    """Parallel runner processes must not overwrite one another's waits."""
    path = tmp_path / "runner" / "provider-limit-waits.json"
    context = multiprocessing.get_context("spawn")
    count = 16
    barrier = context.Barrier(count)
    processes = [
        context.Process(
            target=_record_after_barrier,
            args=(str(path), f"conv_{index}", barrier),
        )
        for index in range(count)
    ]

    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=30)

    assert [process.exitcode for process in processes] == [0] * count
    assert set(load_pending_waits(path)) == {f"conv_{index}" for index in range(count)}


def test_readers_do_not_race_atomic_replacements(tmp_path: Path) -> None:
    """A concurrent load must not break or momentarily erase a state update."""
    path = tmp_path / "runner" / "provider-limit-waits.json"
    record_pending_wait(_wait("conv_seed"), path)
    context = multiprocessing.get_context("spawn")
    reader_count = 6
    barrier = context.Barrier(reader_count + 1)
    results = context.Queue()
    processes = [context.Process(target=_rewrite_after_barrier, args=(str(path), barrier))]
    processes.extend(
        context.Process(target=_read_after_barrier, args=(str(path), barrier, results))
        for _ in range(reader_count)
    )

    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=30)

    assert [process.exitcode for process in processes] == [0] * len(processes)
    assert sum(results.get(timeout=5) for _ in range(reader_count)) == 0


def test_unreadable_or_malformed_state_reads_as_empty(tmp_path: Path) -> None:
    path = tmp_path / "waits.json"
    path.write_text("{not json", encoding="utf-8")
    assert load_pending_waits(path) == {}
    path.write_text('{"conv_x": {"agent_id": "ag", "attempts": "many"}}', encoding="utf-8")
    assert load_pending_waits(path) == {}  # malformed record dropped, not raised
    path.write_text('["not", "a", "dict"]', encoding="utf-8")
    assert load_pending_waits(path) == {}
    # A record can still be added on top of a broken file.
    record_pending_wait(_wait("conv_y"), path)
    assert set(load_pending_waits(path)) == {"conv_y"}


def test_default_path_follows_the_env_override_then_the_data_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(STATE_PATH_ENV_VAR, str(tmp_path / "custom.json"))
    assert default_state_path() == tmp_path / "custom.json"
    monkeypatch.delenv(STATE_PATH_ENV_VAR)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    assert default_state_path() == tmp_path / "data" / "runner" / "provider-limit-waits.json"
