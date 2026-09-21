"""Fixed local scenarios through production HTTP, SQLite and runner consumers.

No model calls: this measures lifecycle reliability, not coding-model quality.
"""

import json
import time

import pytest

from omnigent.runner.acceptance_execution import run_task_check
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.runner.task_recovery import recover_task
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.spec import AgentSpec
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore
from tests.runner.test_mission_evidence import prepared
from tests.server.routes.test_tasks import (  # noqa: F401
    _declare,
    _transition,
    tasks_app,
    tasks_client,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "artifact_delivery",
        "changed_artifact",
        "forged_report",
        "interrupted_artifact",
        "interrupted_command",
        "stale_runner",
    ],
)
async def test_project_readiness_scenario(
    scenario,
    tasks_client,  # noqa: F811
    db_uri,
    tmp_path,
    record_property,
):
    started = time.perf_counter()
    prepared(tmp_path)
    token = "isolated-evaluation-runner"
    runner = token_bound_runner_id(token)
    conversation = SqlAlchemyConversationStore(db_uri).create_conversation(runner_id=runner)
    tasks_client.headers[RUNNER_TUNNEL_TOKEN_HEADER] = token
    task = await _declare(
        tasks_client,
        conversation_id=conversation.id,
        max_attempts=3,
        acceptance={"kind": "command", "spec": {"command": "NEVER EXECUTE DURING RECOVERY"}}
        if scenario == "interrupted_command"
        else {"kind": "artifact", "spec": {"path": "result.txt"}},
    )
    tid = task["id"]
    for state in ("ready", "running"):
        response = await _transition(tasks_client, tid, state)
        assert response.status_code == 200, response.text
    store = SqlAlchemyTaskStore(db_uri)
    attention = 0

    async def dispatch(name, arguments):
        return await execute_tool(
            tool_name=name,
            arguments=json.dumps(arguments),
            server_client=tasks_client,
            conversation_id=conversation.id,
            runner_workspace=tmp_path,
            agent_spec=AgentSpec(spec_version=1, spawn=True, skills_filter="none"),
            task_id="evaluation-turn",
            agent_id="omni",
        )

    if scenario.startswith("interrupted"):
        store.fail_running_tasks_for_runner(runner, reason_code="runner_exited")
        assert store.get(tid).state == "ready"
        before = len(store.list_checks(tid))
        result = json.loads(await dispatch("task_recover", {"task_id": tid}))
        if scenario == "interrupted_artifact":
            assert result["status"] == "recovered", result
            assert store.get(tid).state == "succeeded"
            assert len(store.list_checks(tid)) == before + 1
            result = json.loads(
                await recover_task(
                    {"task_id": tid},
                    server_client=tasks_client,
                    conversation_id=conversation.id,
                    workspace=tmp_path,
                )
            )
            assert result["status"] == "already_closed"
            assert len(store.list_checks(tid)) == before + 1
        else:
            assert result["status"] == "attention_required", result
            assert store.get(tid).state == "ready"
            assert len(store.list_checks(tid)) == before
            attention = 1
    elif scenario == "stale_runner":
        tasks_client.headers[RUNNER_TUNNEL_TOKEN_HEADER] = "wrong-evaluation-runner"
        response = await tasks_client.post(
            f"/v1/tasks/{tid}/acceptance-checks",
            json={"outcome": "passed", "provenance": "platform_observed"},
        )
        assert response.status_code == 403
        assert not store.list_checks(tid)
        attention = 1
    else:
        if scenario == "forged_report":
            response = await tasks_client.post(
                f"/v1/tasks/{tid}/acceptance-checks",
                json={
                    "outcome": "passed",
                    "provenance": "agent_reported",
                    "detail": {"exists": True},
                },
            )
            assert response.status_code == 200, response.text
            check = response.json()
        else:
            check = json.loads(
                await run_task_check(
                    {"task_id": tid},
                    server_client=tasks_client,
                    conversation_id=conversation.id,
                    workspace=tmp_path,
                    os_env_factory=lambda: None,
                )
            )
            assert check["provenance"] == "platform_observed", check
        response = await _transition(tasks_client, tid, "succeeded", "artifact checked")
        assert response.status_code == 200, response.text
        if scenario == "changed_artifact":
            (tmp_path / "result.txt").write_text("changed after verification", encoding="utf-8")
        result = json.loads(
            await dispatch(
                "mission_run",
                {
                    "action": "end_mission",
                    "mission_id": "m",
                    "receipts": [{"assertion_id": "A", "task_id": tid, "check_id": check["id"]}],
                },
            )
        )
        assert result["ok"] is (scenario == "artifact_delivery"), result
        attention = int(scenario != "artifact_delivery")
    metrics = (await tasks_client.get("/v1/tasks/metrics")).json()
    record_property(
        "readiness",
        json.dumps(
            {
                "scenario": scenario,
                "elapsed_seconds": time.perf_counter() - started,
                "verified_task_results": metrics["verified_successes"],
                "asserted_task_results": metrics["asserted_successes"],
                "delivered_result": int(scenario in {"artifact_delivery", "interrupted_artifact"}),
                "attention_required": attention,
                "manual_interventions": 0,
                "provider_calls": 0,
                "provider_cost_usd": 0,
            }
        ),
    )
