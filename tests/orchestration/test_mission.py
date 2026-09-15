"""Zenith-as-idea kernel: coverage, attention, refuse-to-close (WHOCPA holes)."""

from __future__ import annotations

from omnigent.orchestration.mission import (
    MissionCommand,
    MissionTask,
    apply_command,
    close_blocked_reason,
    empty_snapshot,
    replay,
    runnable_task_ids,
    validate_plan,
    worker_tool_forbidden,
)


def _plan_m1() -> list[dict[str, object]]:
    return [
        {
            "id": "impl-m1",
            "type": "work",
            "body": "Implement M1 alias priv to privada",
            "targets": ["M1"],
            "skill": "frontend-design",
            "depends_on": [],
        },
        {
            "id": "val-m1",
            "type": "validate",
            "body": "Independent review of M1",
            "targets": ["M1"],
            "skill": "cross-review",
            "depends_on": ["impl-m1"],
        },
        {
            "id": "gate-m1",
            "type": "gate",
            "body": "",
            "targets": ["M1"],
            "skill": None,
            "depends_on": ["val-m1"],
        },
    ]


def _mission():
    snap = apply_command(
        empty_snapshot(),
        MissionCommand(kind="start", payload={"mission_id": "whocpa", "goal": "stage-1"}),
    ).snapshot
    snap = apply_command(snap, MissionCommand(kind="add_assertion", payload={"id": "M1"})).snapshot
    return apply_command(
        snap, MissionCommand(kind="submit_plan", payload={"tasks": _plan_m1()})
    ).snapshot


def test_empty_contract_rejected() -> None:
    errors = validate_plan([], [MissionTask(id="x", type="work", body="b", skill="s")])
    assert "empty_contract" in errors


def test_uncovered_assertion_is_whoсpa_backlog_hole() -> None:
    errors = validate_plan(
        ["M1", "M2"],
        [
            MissionTask(
                id="impl-m1",
                type="work",
                body="only M1",
                targets=("M1",),
                skill="tdd",
            )
        ],
    )
    assert any(e.startswith("uncovered_assertion:M2") for e in errors)


def test_cannot_close_while_validate_pending() -> None:
    snap = _mission()
    snap = apply_command(
        snap, MissionCommand(kind="start_task", payload={"task_id": "impl-m1"})
    ).snapshot
    snap = apply_command(
        snap,
        MissionCommand(
            kind="end_task",
            payload={"task_id": "impl-m1", "done": True, "report": "landed"},
        ),
    ).snapshot
    assert close_blocked_reason(snap) == "runnable_work_remains"
    closed = apply_command(snap, MissionCommand(kind="end_mission", payload={}))
    assert not closed.accepted
    assert closed.reason == "runnable_work_remains"


def test_failed_worker_blocks_until_attention_decided() -> None:
    snap = _mission()
    snap = apply_command(
        snap, MissionCommand(kind="start_task", payload={"task_id": "impl-m1"})
    ).snapshot
    snap = apply_command(
        snap,
        MissionCommand(
            kind="end_task",
            payload={"task_id": "impl-m1", "done": False, "report": "muse lifecycle"},
        ),
    ).snapshot
    assert snap.phase == "attention_needed"
    nxt = apply_command(snap, MissionCommand(kind="start_task", payload={"task_id": "val-m1"}))
    assert not nxt.accepted
    assert nxt.reason == "open_attention"
    decided = apply_command(
        snap,
        MissionCommand(
            kind="decide",
            payload={"item_id": snap.attention[0].id, "action": "retry"},
        ),
    )
    assert decided.snapshot.phase == "running"
    assert decided.snapshot.task_status["impl-m1"] == "pending"


def test_aborted_failed_work_does_not_unlock_dependents_or_successful_close() -> None:
    snap = _mission()
    snap = apply_command(
        snap, MissionCommand(kind="start_task", payload={"task_id": "impl-m1"})
    ).snapshot
    snap = apply_command(
        snap,
        MissionCommand(
            kind="end_task",
            payload={"task_id": "impl-m1", "done": False, "report": "failed"},
        ),
    ).snapshot
    snap = apply_command(
        snap,
        MissionCommand(
            kind="decide",
            payload={"item_id": snap.attention[0].id, "action": "abort_item"},
        ),
    ).snapshot

    assert runnable_task_ids(snap) == ()
    assert close_blocked_reason(snap) == "tasks_failed"


def test_validation_requires_exact_results_for_its_targets() -> None:
    snap = _mission()
    for tid in ("impl-m1", "val-m1"):
        snap = apply_command(
            snap, MissionCommand(kind="start_task", payload={"task_id": tid})
        ).snapshot
        if tid == "impl-m1":
            snap = apply_command(
                snap,
                MissionCommand(kind="end_task", payload={"task_id": tid, "done": True}),
            ).snapshot

    missing = apply_command(
        snap,
        MissionCommand(kind="end_task", payload={"task_id": "val-m1", "done": True}),
    )
    assert not missing.accepted
    assert missing.reason == "invalid_validation_results"

    unknown = apply_command(
        snap,
        MissionCommand(
            kind="end_task",
            payload={
                "task_id": "val-m1",
                "done": True,
                "items": [{"item_id": "M2", "passed": True}],
            },
        ),
    )
    assert not unknown.accepted
    assert unknown.reason == "invalid_validation_results"


def test_patch_invalidates_validation_gate_and_terminal_review() -> None:
    snap = _mission()
    for tid in ("impl-m1", "val-m1", "gate-m1"):
        snap = apply_command(
            snap, MissionCommand(kind="start_task", payload={"task_id": tid})
        ).snapshot
        payload: dict[str, object] = {"task_id": tid, "done": True}
        if tid == "val-m1":
            payload["items"] = [{"item_id": "M1", "passed": True}]
        snap = apply_command(snap, MissionCommand(kind="end_task", payload=payload)).snapshot
    snap = apply_command(
        snap, MissionCommand(kind="submit_terminal_review", payload={"done": True})
    ).snapshot

    patched = apply_command(
        snap,
        MissionCommand(
            kind="patch",
            payload={
                "supersede": {"impl-m1": "impl-m2"},
                "add": [
                    {
                        "id": "impl-m2",
                        "type": "work",
                        "body": "replacement",
                        "targets": ["M1"],
                        "skill": "tdd",
                    }
                ],
            },
        ),
    )
    assert patched.accepted
    out = patched.snapshot
    assert out.task_status["impl-m2"] == "pending"
    assert out.task_status["val-m1"] == "pending"
    assert out.task_status["gate-m1"] == "pending"
    assert out.assertion_status["M1"] == "pending"
    assert out.terminal_review_done is None


def test_end_requires_terminal_review_and_passed_assertions() -> None:
    snap = _mission()
    for tid in ("impl-m1", "val-m1", "gate-m1"):
        snap = apply_command(
            snap, MissionCommand(kind="start_task", payload={"task_id": tid})
        ).snapshot
        payload: dict[str, object] = {"task_id": tid, "done": True, "report": "ok"}
        if tid == "val-m1":
            payload["items"] = [{"item_id": "M1", "passed": True}]
        snap = apply_command(snap, MissionCommand(kind="end_task", payload=payload)).snapshot
    assert close_blocked_reason(snap) == "terminal_review_required"
    snap = apply_command(
        snap,
        MissionCommand(kind="submit_terminal_review", payload={"done": True, "report": "ok"}),
    ).snapshot
    assert close_blocked_reason(snap) is None
    done = apply_command(snap, MissionCommand(kind="end_mission", payload={}))
    assert done.snapshot.phase == "done"
    assert replay(done.snapshot.history).phase == "done"


def test_worker_must_not_have_orchestrator_spawn() -> None:
    assert worker_tool_forbidden("sys_session_send")
    assert worker_tool_forbidden("project_delegate")
    assert not worker_tool_forbidden("sys_os_read")


def test_tool_manager_hides_delegate_from_implementers() -> None:
    from omnigent.spec import AgentSpec
    from omnigent.tools.manager import ToolManager

    worker = ToolManager(AgentSpec(spec_version=1, skills_filter="none"))
    names = {schema["function"]["name"] for schema in worker.get_tool_schemas()}
    assert "project_delegate" not in names
    assert "sys_session_send" not in names
    chair = ToolManager(AgentSpec(spec_version=1, spawn=True, skills_filter="none"))
    chair_names = {schema["function"]["name"] for schema in chair.get_tool_schemas()}
    assert "project_delegate" in chair_names
    assert "mission_run" in chair_names
