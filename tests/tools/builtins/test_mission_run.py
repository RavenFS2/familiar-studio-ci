"""Workspace JSONL for mission_run."""

from __future__ import annotations

import json
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import Manager
from pathlib import Path

from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.mission_run import MissionRunTool


def _ctx(tmp_path: Path) -> ToolContext:
    return ToolContext(task_id="t", agent_id="omni", workspace=tmp_path, conversation_id="c1")


def _add_assertion_after_release(
    workspace: str, assertion_id: str, ready: object, release: object
) -> dict[str, object]:
    ready.put(assertion_id)  # type: ignore[attr-defined]
    release.wait(timeout=30)  # type: ignore[attr-defined]
    tool = MissionRunTool()
    ctx = ToolContext(
        task_id="t",
        agent_id="omni",
        workspace=Path(workspace),
        conversation_id="c1",
    )
    return json.loads(
        tool.invoke(
            json.dumps(
                {
                    "action": "add_assertion",
                    "mission_id": "concurrent",
                    "id": assertion_id,
                }
            ),
            ctx,
        )
    )


def test_cannot_end_mission_while_work_runnable(tmp_path: Path) -> None:
    tool = MissionRunTool()
    ctx = _ctx(tmp_path)
    tool.invoke(
        json.dumps({"action": "start", "mission_id": "w", "goal": "WHOCPA stage 1"}),
        ctx,
    )
    tool.invoke(json.dumps({"action": "add_assertion", "mission_id": "w", "id": "M1"}), ctx)
    plan = [
        {
            "id": "impl",
            "type": "work",
            "body": "do M1",
            "targets": ["M1"],
            "skill": "tdd",
        },
        {
            "id": "val",
            "type": "validate",
            "body": "review M1",
            "targets": ["M1"],
            "skill": "review",
            "depends_on": ["impl"],
        },
        {
            "id": "g1",
            "type": "gate",
            "body": "",
            "targets": ["M1"],
            "depends_on": ["val"],
        },
    ]
    submitted = json.loads(
        tool.invoke(json.dumps({"action": "submit_plan", "mission_id": "w", "tasks": plan}), ctx)
    )
    assert submitted["ok"] is True
    closed = json.loads(tool.invoke(json.dumps({"action": "end_mission", "mission_id": "w"}), ctx))
    assert closed["ok"] is False
    assert closed["error"] == "runnable_work_remains"


def test_worker_forbidden_inspect() -> None:
    tool = MissionRunTool()
    ctx = ToolContext(task_id="t", agent_id="omni")
    out = json.loads(
        tool.invoke(
            json.dumps({"action": "inspect", "tool_name": "sys_session_send"}),
            ctx,
        )
    )
    assert out == {"ok": True, "worker_forbidden": True}


def test_status_reports_torn_tail_without_repairing_it(tmp_path: Path) -> None:
    tool = MissionRunTool()
    ctx = _ctx(tmp_path)
    tool.invoke(json.dumps({"action": "start", "mission_id": "torn", "goal": "g"}), ctx)
    path = tmp_path / ".omnigent" / "missions" / "torn.jsonl"
    torn_tail = b'{"seq":2,"kind":"add_assertion","payload":'
    path.write_bytes(path.read_bytes() + torn_tail)
    before = path.read_bytes()

    result = json.loads(tool.invoke(json.dumps({"action": "status", "mission_id": "torn"}), ctx))

    assert result["ok"] is False
    assert result["error"] == "mission_log_corrupt"
    assert path.read_bytes() == before
    assert not (path.parent / ".jsonl-quarantine").exists()


def test_mutation_recovers_only_torn_final_tail(tmp_path: Path) -> None:
    tool = MissionRunTool()
    ctx = _ctx(tmp_path)
    tool.invoke(json.dumps({"action": "start", "mission_id": "torn", "goal": "g"}), ctx)
    path = tmp_path / ".omnigent" / "missions" / "torn.jsonl"
    torn_tail = b'{"seq":2,"kind":"add_assertion","payload":'
    path.write_bytes(path.read_bytes() + torn_tail)

    result = json.loads(
        tool.invoke(
            json.dumps({"action": "add_assertion", "mission_id": "torn", "id": "M1"}),
            ctx,
        )
    )

    assert result["ok"] is True
    assert result["snapshot"]["assertions"] == ["M1"]
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [row["seq"] for row in rows] == [1, 2]
    quarantines = list((path.parent / ".jsonl-quarantine").glob("torn.jsonl.*.tail"))
    assert len(quarantines) == 1
    assert quarantines[0].read_bytes() == torn_tail


def test_mutation_fails_closed_on_nonfinal_corruption(tmp_path: Path) -> None:
    tool = MissionRunTool()
    ctx = _ctx(tmp_path)
    path = tmp_path / ".omnigent" / "missions" / "broken.jsonl"
    path.parent.mkdir(parents=True)
    original = (
        b'{"seq":1,"kind":"start","payload":{"mission_id":"broken","goal":"g"}}\n'
        b"not-json\n"
        b'{"seq":3,"kind":"add_assertion","payload":{"id":"M1"}}\n'
    )
    path.write_bytes(original)

    result = json.loads(
        tool.invoke(
            json.dumps({"action": "add_assertion", "mission_id": "broken", "id": "M2"}),
            ctx,
        )
    )

    assert result["ok"] is False
    assert result["error"] == "mission_log_corrupt"
    assert path.read_bytes() == original
    assert not (path.parent / ".jsonl-quarantine").exists()


def test_mutation_does_not_repair_terminated_malformed_final_record(tmp_path: Path) -> None:
    tool = MissionRunTool()
    ctx = _ctx(tmp_path)
    tool.invoke(json.dumps({"action": "start", "mission_id": "broken", "goal": "g"}), ctx)
    path = tmp_path / ".omnigent" / "missions" / "broken.jsonl"
    path.write_bytes(path.read_bytes() + b"not-json\n")
    original = path.read_bytes()

    result = json.loads(
        tool.invoke(
            json.dumps({"action": "add_assertion", "mission_id": "broken", "id": "M1"}),
            ctx,
        )
    )

    assert result["ok"] is False
    assert result["error"] == "mission_log_corrupt"
    assert path.read_bytes() == original
    assert not (path.parent / ".jsonl-quarantine").exists()


def test_concurrent_mutations_keep_one_contiguous_history(tmp_path: Path) -> None:
    tool = MissionRunTool()
    ctx = _ctx(tmp_path)
    started = json.loads(
        tool.invoke(
            json.dumps({"action": "start", "mission_id": "concurrent", "goal": "g"}),
            ctx,
        )
    )
    assert started["ok"] is True
    assertion_ids = [f"M{index}" for index in range(1, 6)]

    with Manager() as manager:
        ready = manager.Queue()
        release = manager.Event()
        with ProcessPoolExecutor(max_workers=len(assertion_ids)) as pool:
            futures = [
                pool.submit(
                    _add_assertion_after_release,
                    str(tmp_path),
                    assertion_id,
                    ready,
                    release,
                )
                for assertion_id in assertion_ids
            ]
            for _ in assertion_ids:
                ready.get(timeout=30)
            release.set()
            results = [future.result(timeout=30) for future in futures]

    assert all(result["ok"] is True for result in results)
    path = tmp_path / ".omnigent" / "missions" / "concurrent.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [row["seq"] for row in rows] == list(range(1, len(assertion_ids) + 2))
    status = json.loads(
        tool.invoke(json.dumps({"action": "status", "mission_id": "concurrent"}), ctx)
    )
    assert set(status["snapshot"]["assertions"]) == set(assertion_ids)
