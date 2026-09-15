"""Mission closure requires server receipts and the exact observed bytes."""

import copy
import hashlib
import json

import httpx
import pytest

from omnigent.runner.local_orchestration_dispatch import execute_local_orchestration_tool
from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.mission_run import MissionRunTool


def prepared(tmp_path):
    (tmp_path / "result.txt").write_text("verified result", encoding="utf-8")
    tool = MissionRunTool()
    ctx = ToolContext(task_id="turn", agent_id="omni", workspace=tmp_path, conversation_id="c1")

    def call(action, **kw):
        result = json.loads(
            tool.invoke(json.dumps({"action": action, "mission_id": "m", **kw}), ctx)
        )
        assert result["ok"], result

    call("start", goal="deliver")
    call("add_assertion", id="A")
    call(
        "submit_plan",
        tasks=[
            {"id": "w", "type": "work", "body": "create", "targets": ["A"], "skill": "tdd"},
            {
                "id": "v",
                "type": "validate",
                "body": "check",
                "targets": ["A"],
                "skill": "review",
                "depends_on": ["w"],
            },
            {"id": "g", "type": "gate", "body": "", "targets": ["A"], "depends_on": ["v"]},
        ],
    )
    for tid in ("w", "v", "g"):
        call("start_task", task_id=tid)
        call("end_task", task_id=tid, done=True, items=[{"item_id": "A", "passed": True}])
    call("submit_terminal_review", done=True, report="reviewed")
    task = {
        "id": "t1",
        "state": "succeeded",
        "conversation_id": "c1",
        "attempts": 1,
        "acceptance": {"kind": "artifact", "spec": {"path": "result.txt"}},
    }
    check = {
        "id": "ck1",
        "task_id": "t1",
        "attempt": 1,
        "kind": "artifact",
        "outcome": "passed",
        "provenance": "platform_observed",
        "detail": {"sha256": hashlib.sha256(b"verified result").hexdigest()},
    }
    return tool, ctx, task, check


def test_direct_tool_cannot_close_on_assertions_alone(tmp_path):
    tool, ctx, _, _ = prepared(tmp_path)
    result = json.loads(tool.invoke(json.dumps({"action": "end_mission", "mission_id": "m"}), ctx))
    assert result["ok"] is False
    assert result["error"] == "mission_evidence_required"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        None,
        "bytes",
        "reported",
        "attempt",
        "session",
        "latest",
        "unavailable",
        "missing",
        "empty_hash",
        "outside",
    ],
)
async def test_runner_resolves_receipts_and_rechecks_artifact(tmp_path, fault):
    _, _, task, check = prepared(tmp_path)
    if fault == "bytes":
        (tmp_path / "result.txt").write_text("changed", encoding="utf-8")
    if fault == "reported":
        check["provenance"] = "agent_reported"
    if fault == "attempt":
        check["attempt"] = 0
    if fault == "session":
        task["conversation_id"] = "other"
    if fault == "empty_hash":
        check["detail"]["sha256"] = ""
    if fault == "outside":
        outside = tmp_path.parent / "outside.txt"
        outside.write_text("verified result", encoding="utf-8")
        task["acceptance"]["spec"]["path"] = str(outside)
    checks = [check]
    if fault == "latest":
        checks.append({**copy.deepcopy(check), "id": "ck2", "outcome": "failed"})

    def handler(request):
        assert request.method == "GET"
        if fault == "unavailable":
            return httpx.Response(503)
        return httpx.Response(
            200, json={"data": checks} if request.url.path.endswith("acceptance-checks") else task
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_local_orchestration_tool(
                "mission_run",
                {
                    "action": "end_mission",
                    "mission_id": "m",
                    "receipts": []
                    if fault == "missing"
                    else [{"assertion_id": "A", "task_id": "t1", "check_id": "ck1"}],
                },
                conversation_id="c1",
                task_id="turn",
                agent_id="omni",
                workspace=tmp_path,
                server_client=client,
            )
        )
    assert result["ok"] is (fault is None), result
    if fault is None:
        assert result["snapshot"]["phase"] == "done"
        assert result["snapshot"]["verified_receipts"][0]["sha256"] == check["detail"]["sha256"]
    else:
        status = json.loads(
            MissionRunTool().invoke(
                json.dumps({"action": "status", "mission_id": "m"}),
                ToolContext(task_id="t", agent_id="omni", workspace=tmp_path),
            )
        )
        assert status["snapshot"]["phase"] == "running"
