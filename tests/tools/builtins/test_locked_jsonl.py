"""Crash-safety contract for the shared JSONL store."""

from __future__ import annotations

import json
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pytest

from omnigent.tools.builtins._locked_jsonl import (
    JsonlCorruptionError,
    LockedJsonlStore,
    PendingTransactionError,
)


def _append_rows(folder: str, count: int) -> None:
    store = LockedJsonlStore(Path(folder))
    for value in range(count):
        store.append("events.jsonl", {"worker_value": value})


def test_concurrent_writers_receive_one_contiguous_sequence(tmp_path: Path) -> None:
    folder = tmp_path / "logs"
    workers = 5
    per_worker = 12

    with ProcessPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_append_rows, str(folder), per_worker) for _ in range(workers)]
        for future in futures:
            future.result(timeout=30)

    rows = LockedJsonlStore(folder).read("events.jsonl")
    assert len(rows) == workers * per_worker
    assert [row["seq"] for row in rows] == list(range(1, workers * per_worker + 1))


def test_pure_read_reports_torn_tail_without_changing_disk(tmp_path: Path) -> None:
    folder = tmp_path / "logs"
    path = folder / "events.jsonl"
    folder.mkdir()
    original = b'{"seq":1,"kind":"start"}\n{"seq":2,"kind":'
    path.write_bytes(original)
    store = LockedJsonlStore(folder)

    with pytest.raises(JsonlCorruptionError, match="final tail"):
        store.read("events.jsonl")

    assert path.read_bytes() == original
    assert not (folder / ".jsonl-quarantine").exists()


def test_mutating_read_quarantines_only_torn_final_tail(tmp_path: Path) -> None:
    folder = tmp_path / "logs"
    path = folder / "events.jsonl"
    folder.mkdir()
    valid = b'{"seq":1,"kind":"start"}\n'
    tail = b'{"seq":2,"kind":'
    path.write_bytes(valid + tail)
    store = LockedJsonlStore(folder)

    with store.update() as update:
        assert update.read("events.jsonl") == [{"seq": 1, "kind": "start"}]

    assert path.read_bytes() == valid
    quarantines = list((folder / ".jsonl-quarantine").glob("events.jsonl.*.tail"))
    assert len(quarantines) == 1
    assert quarantines[0].read_bytes() == tail


def test_mutating_read_does_not_hide_nonfinal_corruption(tmp_path: Path) -> None:
    folder = tmp_path / "logs"
    path = folder / "events.jsonl"
    folder.mkdir()
    original = b'{"seq":1}\nnot-json\n{"seq":3}\n'
    path.write_bytes(original)
    store = LockedJsonlStore(folder)

    with pytest.raises(JsonlCorruptionError, match="line 2"):
        with store.update() as update:
            update.read("events.jsonl")

    assert path.read_bytes() == original
    assert not (folder / ".jsonl-quarantine").exists()


def test_strict_sequence_validation_rejects_gap_even_at_tail(tmp_path: Path) -> None:
    folder = tmp_path / "logs"
    folder.mkdir()
    path = folder / "events.jsonl"
    path.write_text('{"seq":1}\n{"seq":3}\n', encoding="utf-8")

    with pytest.raises(JsonlCorruptionError, match="expected seq 2"):
        with LockedJsonlStore(folder).update() as update:
            update.read("events.jsonl")

    assert path.read_text(encoding="utf-8") == '{"seq":1}\n{"seq":3}\n'


def test_incomplete_multi_file_transaction_is_replayed_idempotently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "logs"
    store = LockedJsonlStore(folder)
    store.write("old.jsonl", [{"seq": 1, "value": "before"}])
    real_replace = store._replace_bytes
    failed = False

    def fail_on_second_target(path: Path, payload: bytes) -> None:
        nonlocal failed
        if path.name == "new.jsonl" and not failed:
            failed = True
            raise OSError("simulated crash after first target")
        real_replace(path, payload)

    monkeypatch.setattr(store, "_replace_bytes", fail_on_second_target)
    with pytest.raises(OSError, match="simulated crash"):
        store.write_many(
            {
                "old.jsonl": [{"seq": 1, "value": "after"}],
                "new.jsonl": [{"seq": 1, "value": "created"}],
            }
        )

    assert store.journal_path.is_file()
    with pytest.raises(PendingTransactionError):
        store.read("old.jsonl")

    recovered = LockedJsonlStore(folder)
    assert recovered.recover() is True
    assert recovered.recover() is False
    assert recovered.read("old.jsonl") == [{"seq": 1, "value": "after"}]
    assert recovered.read("new.jsonl") == [{"seq": 1, "value": "created"}]
    assert not recovered.journal_path.exists()


def test_written_jsonl_is_canonical_and_newline_terminated(tmp_path: Path) -> None:
    store = LockedJsonlStore(tmp_path / "logs")
    store.write("events.jsonl", [{"seq": 1, "text": "Привет"}])

    payload = (tmp_path / "logs" / "events.jsonl").read_bytes()
    assert payload.endswith(b"\n")
    assert json.loads(payload) == {"seq": 1, "text": "Привет"}
