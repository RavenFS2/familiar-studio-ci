"""Workspace JSONL log for durable_run builtin."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnigent.tools.base import ToolContext
from omnigent.tools.builtins._locked_jsonl import LockedJsonlStore
from omnigent.tools.builtins.durable_run import DurableRunTool


def _ctx(tmp_path: Path) -> ToolContext:
    return ToolContext(task_id="t", agent_id="omni", workspace=tmp_path, conversation_id="c1")


def test_start_status_and_hold_roundtrip(tmp_path: Path) -> None:
    tool = DurableRunTool()
    ctx = _ctx(tmp_path)
    started = json.loads(
        tool.invoke(
            json.dumps({"action": "start", "run_id": "proj-1", "goal": "redesign shell"}),
            ctx,
        )
    )
    assert started["ok"] is True
    assert started["snapshot"]["phase"] == "ready"
    parked = json.loads(
        tool.invoke(
            json.dumps({"action": "await_signal", "run_id": "proj-1", "name": "owner_push"}),
            ctx,
        )
    )
    assert parked["snapshot"]["phase"] == "awaiting_signal"
    status = json.loads(tool.invoke(json.dumps({"action": "status", "run_id": "proj-1"}), ctx))
    assert status["snapshot"]["waiting_signal"] == "owner_push"
    log = tmp_path / ".omnigent" / "durable-runs" / "proj-1.jsonl"
    assert log.is_file()
    lines = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line]
    assert [row["kind"] for row in lines] == ["start", "await_signal"]


def test_refuses_activity_while_waiting(tmp_path: Path) -> None:
    tool = DurableRunTool()
    ctx = _ctx(tmp_path)
    tool.invoke(json.dumps({"action": "start", "run_id": "p", "goal": "g"}), ctx)
    tool.invoke(json.dumps({"action": "await_signal", "run_id": "p", "name": "go"}), ctx)
    blocked = json.loads(
        tool.invoke(
            json.dumps(
                {
                    "action": "schedule_activity",
                    "run_id": "p",
                    "activity_id": "a1",
                    "kind": "git",
                }
            ),
            ctx,
        )
    )
    assert blocked["ok"] is False
    assert blocked["error"] == "not_ready_for_activity"


def test_reconcile_fires_due_timer(tmp_path: Path) -> None:
    tool = DurableRunTool()
    ctx = _ctx(tmp_path)
    tool.invoke(json.dumps({"action": "start", "run_id": "p", "goal": "g"}), ctx)
    tool.invoke(
        json.dumps(
            {
                "action": "set_timer",
                "run_id": "p",
                "timer_id": "t1",
                "wake_reason": "quota",
                "wake_at": 50,
            }
        ),
        ctx,
    )
    before = json.loads(tool.invoke(json.dumps({"action": "status", "run_id": "p"}), ctx))
    assert before["snapshot"]["phase"] == "awaiting_timer"
    after = json.loads(
        tool.invoke(json.dumps({"action": "reconcile", "run_id": "p", "now": 50}), ctx)
    )
    assert after["snapshot"]["phase"] == "ready"


def test_status_with_now_is_a_pure_read_and_does_not_reconcile(tmp_path: Path) -> None:
    tool = DurableRunTool()
    ctx = _ctx(tmp_path)
    tool.invoke(json.dumps({"action": "start", "run_id": "p", "goal": "g"}), ctx)
    tool.invoke(
        json.dumps(
            {
                "action": "set_timer",
                "run_id": "p",
                "timer_id": "t1",
                "wake_reason": "quota",
                "wake_at": 10,
            }
        ),
        ctx,
    )
    log = tmp_path / ".omnigent" / "durable-runs" / "p.jsonl"
    before = log.read_bytes()

    status = json.loads(
        tool.invoke(json.dumps({"action": "status", "run_id": "p", "now": 100}), ctx)
    )

    assert status["snapshot"]["phase"] == "awaiting_timer"
    assert status["snapshot"]["event_count"] == 2
    assert log.read_bytes() == before


def test_list_with_now_is_a_pure_read_and_does_not_reconcile(tmp_path: Path) -> None:
    tool = DurableRunTool()
    ctx = _ctx(tmp_path)
    tool.invoke(json.dumps({"action": "start", "run_id": "p", "goal": "g"}), ctx)
    tool.invoke(
        json.dumps(
            {
                "action": "set_timer",
                "run_id": "p",
                "timer_id": "t1",
                "wake_reason": "quota",
                "wake_at": 10,
            }
        ),
        ctx,
    )
    log = tmp_path / ".omnigent" / "durable-runs" / "p.jsonl"
    before = log.read_bytes()

    listed = json.loads(tool.invoke(json.dumps({"action": "list", "now": 100}), ctx))

    assert listed["runs"][0]["phase"] == "awaiting_timer"
    assert log.read_bytes() == before


def test_list_orders_by_priority(tmp_path: Path) -> None:
    tool = DurableRunTool()
    ctx = _ctx(tmp_path)
    tool.invoke(
        json.dumps({"action": "start", "run_id": "low", "goal": "a", "priority": 1, "queue": "q"}),
        ctx,
    )
    tool.invoke(
        json.dumps(
            {"action": "start", "run_id": "high", "goal": "b", "priority": 9, "queue": "q"}
        ),
        ctx,
    )
    listed = json.loads(tool.invoke(json.dumps({"action": "list", "queue": "q"}), ctx))
    assert [row["run_id"] for row in listed["runs"]] == ["high", "low"]


def test_continue_as_new_opens_second_log(tmp_path: Path) -> None:
    tool = DurableRunTool()
    ctx = _ctx(tmp_path)
    tool.invoke(json.dumps({"action": "start", "run_id": "v1", "goal": "g", "version": 1}), ctx)
    out = json.loads(
        tool.invoke(
            json.dumps({"action": "continue_as_new", "run_id": "v1", "new_run_id": "v2"}),
            ctx,
        )
    )
    assert out["snapshot"]["phase"] == "completed"
    assert out["continued"]["run_id"] == "v2"
    assert out["continued"]["continued_from"] == "v1"


def test_continue_as_new_refuses_occupied_id_without_closing_old_run(tmp_path: Path) -> None:
    tool = DurableRunTool()
    ctx = _ctx(tmp_path)
    tool.invoke(json.dumps({"action": "start", "run_id": "v1", "goal": "old"}), ctx)
    tool.invoke(json.dumps({"action": "start", "run_id": "v2", "goal": "occupied"}), ctx)

    out = json.loads(
        tool.invoke(
            json.dumps({"action": "continue_as_new", "run_id": "v1", "new_run_id": "v2"}),
            ctx,
        )
    )
    old = json.loads(tool.invoke(json.dumps({"action": "status", "run_id": "v1"}), ctx))
    occupied = json.loads(tool.invoke(json.dumps({"action": "status", "run_id": "v2"}), ctx))

    assert out == {"ok": False, "error": "new_run_exists"}
    assert old["snapshot"]["phase"] == "ready"
    assert old["snapshot"]["event_count"] == 1
    assert occupied["snapshot"]["goal"] == "occupied"


def test_continue_as_new_recovers_both_logs_after_interrupted_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = DurableRunTool()
    ctx = _ctx(tmp_path)
    tool.invoke(json.dumps({"action": "start", "run_id": "v1", "goal": "old"}), ctx)
    real_replace = LockedJsonlStore._replace_bytes
    interrupted = False

    def interrupt_second_log(store: LockedJsonlStore, path: Path, payload: bytes) -> None:
        nonlocal interrupted
        if path.name == "v2.jsonl" and not interrupted:
            interrupted = True
            raise OSError("simulated process loss")
        real_replace(store, path, payload)

    monkeypatch.setattr(LockedJsonlStore, "_replace_bytes", interrupt_second_log)
    failed = json.loads(
        tool.invoke(
            json.dumps({"action": "continue_as_new", "run_id": "v1", "new_run_id": "v2"}),
            ctx,
        )
    )
    assert failed == {"ok": False, "error": "storage_error"}
    assert json.loads(tool.invoke(json.dumps({"action": "status", "run_id": "v1"}), ctx)) == {
        "ok": False,
        "error": "recovery_required",
    }

    recovered = json.loads(
        tool.invoke(json.dumps({"action": "reconcile", "run_id": "v1", "now": 0}), ctx)
    )
    continued = json.loads(tool.invoke(json.dumps({"action": "status", "run_id": "v2"}), ctx))
    assert recovered["snapshot"]["phase"] == "completed"
    assert recovered["snapshot"]["continued_as"] == "v2"
    assert continued["snapshot"]["phase"] == "ready"
    assert continued["snapshot"]["continued_from"] == "v1"


def test_torn_tail_is_not_repaired_by_status_but_reconcile_repairs_it(tmp_path: Path) -> None:
    tool = DurableRunTool()
    ctx = _ctx(tmp_path)
    tool.invoke(json.dumps({"action": "start", "run_id": "p", "goal": "g"}), ctx)
    tool.invoke(
        json.dumps(
            {
                "action": "set_timer",
                "run_id": "p",
                "timer_id": "t1",
                "wake_reason": "quota",
                "wake_at": 10,
            }
        ),
        ctx,
    )
    log = tmp_path / ".omnigent" / "durable-runs" / "p.jsonl"
    log.write_bytes(log.read_bytes() + b'{"seq":3,"kind":')
    torn = log.read_bytes()

    status = json.loads(tool.invoke(json.dumps({"action": "status", "run_id": "p"}), ctx))
    assert status == {"ok": False, "error": "corrupt_log"}
    assert log.read_bytes() == torn

    reconciled = json.loads(
        tool.invoke(json.dumps({"action": "reconcile", "run_id": "p", "now": 10}), ctx)
    )
    assert reconciled["ok"] is True
    assert reconciled["snapshot"]["phase"] == "ready"
    assert reconciled["snapshot"]["event_count"] == 3
    quarantines = list(
        (tmp_path / ".omnigent" / "durable-runs" / ".jsonl-quarantine").glob("p.jsonl.*.tail")
    )
    assert len(quarantines) == 1
    assert quarantines[0].read_bytes() == b'{"seq":3,"kind":'


def test_reconcile_refuses_malformed_committed_tail_without_repair(tmp_path: Path) -> None:
    tool = DurableRunTool()
    ctx = _ctx(tmp_path)
    tool.invoke(json.dumps({"action": "start", "run_id": "p", "goal": "g"}), ctx)
    log = tmp_path / ".omnigent" / "durable-runs" / "p.jsonl"
    log.write_bytes(log.read_bytes() + b'{"seq":2,"kind":\n')
    corrupted = log.read_bytes()

    result = json.loads(
        tool.invoke(json.dumps({"action": "reconcile", "run_id": "p", "now": 0}), ctx)
    )

    assert result == {"ok": False, "error": "corrupt_log"}
    assert log.read_bytes() == corrupted
    quarantine = tmp_path / ".omnigent" / "durable-runs" / ".jsonl-quarantine"
    assert not quarantine.exists()


@pytest.mark.parametrize("action", ["status", "reconcile"])
def test_semantically_invalid_committed_event_fails_closed(tmp_path: Path, action: str) -> None:
    tool = DurableRunTool()
    ctx = _ctx(tmp_path)
    tool.invoke(json.dumps({"action": "start", "run_id": "p", "goal": "g"}), ctx)
    log = tmp_path / ".omnigent" / "durable-runs" / "p.jsonl"
    fabricated = {
        "seq": 2,
        "kind": "complete_activity",
        "payload": {"activity_id": "missing"},
    }
    with log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(fabricated) + "\n")
    corrupted = log.read_bytes()
    request = {"action": action, "run_id": "p"}
    if action == "reconcile":
        request["now"] = 0

    result = json.loads(tool.invoke(json.dumps(request), ctx))

    assert result == {"ok": False, "error": "corrupt_log"}
    assert log.read_bytes() == corrupted


def test_reconcile_all_without_run_id(tmp_path: Path) -> None:
    tool = DurableRunTool()
    ctx = _ctx(tmp_path)
    tool.invoke(json.dumps({"action": "start", "run_id": "p", "goal": "g"}), ctx)
    tool.invoke(
        json.dumps(
            {
                "action": "set_timer",
                "run_id": "p",
                "timer_id": "t1",
                "wake_reason": "quota",
                "wake_at": 10,
            }
        ),
        ctx,
    )
    out = json.loads(tool.invoke(json.dumps({"action": "reconcile", "now": 10}), ctx))
    assert out["ok"] is True
    assert out["runs"][0]["phase"] == "ready"


def test_missing_workspace() -> None:
    tool = DurableRunTool()
    ctx = ToolContext(task_id="t", agent_id="a")
    out = json.loads(tool.invoke(json.dumps({"action": "status", "run_id": "x"}), ctx))
    assert out == {"ok": False, "error": "workspace_required"}
