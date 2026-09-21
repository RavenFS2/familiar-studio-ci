"""Recovery consumes interrupted work without executing commands or agent turns."""

import json

import httpx
import pytest
from filelock import FileLock

from omnigent.runner.task_recovery import recover_task


@pytest.mark.asyncio
async def test_busy_recovery_never_contacts_server(tmp_path):
    folder = tmp_path / ".omnigent" / "recovery"
    folder.mkdir(parents=True)

    def unexpected(request):
        raise AssertionError(f"Concurrent recovery contacted {request.url}")

    with FileLock(folder / "t1.lock", timeout=0):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(unexpected), base_url="http://server"
        ) as client:
            result = json.loads(
                await recover_task(
                    {"task_id": "t1"},
                    server_client=client,
                    conversation_id="c1",
                    workspace=tmp_path,
                )
            )
    assert result == {"status": "attention_required", "reason": "recovery_in_progress"}


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["attention_required", "resume_check"])
async def test_command_attention_reason_is_preserved_without_running_a_check(
    tmp_path, monkeypatch, action
):
    task = {
        "id": "t1",
        "conversation_id": "c1",
        "state": "ready",
        "acceptance": {"kind": "command", "spec": {"command": "NEVER RUN"}},
    }

    async def unexpected_check(*args, **kwargs):
        raise AssertionError("command recovery called run_task_check")

    monkeypatch.setattr("omnigent.runner.task_recovery.run_task_check", unexpected_check)

    def handler(request):
        if request.url.path == "/v1/tasks/recovery":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "task": task,
                            "action": action,
                            "reason": "command_replay_requires_attention",
                        }
                    ]
                },
            )
        return httpx.Response(200, json=task)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        result = json.loads(
            await recover_task(
                {"task_id": "t1"},
                server_client=client,
                conversation_id="c1",
                workspace=tmp_path,
            )
        )

    assert result == {
        "status": "attention_required",
        "reason": "command_replay_requires_attention",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        None,
        "command",
        "missing",
        "session",
        "attention",
        "unavailable",
        "parent_ready",
        "parent_running",
    ],
)
async def test_recovery_only_observes_eligible_artifacts(tmp_path, fault):
    (tmp_path / "result.txt").write_text("result", encoding="utf-8")
    task = {
        "id": "t1",
        "conversation_id": "c1",
        "state": "ready",
        "attempts": 1,
        "max_attempts": 3,
        "acceptance": {
            "kind": "command" if fault == "command" else "artifact",
            "spec": {
                "path": "missing" if fault == "missing" else "result.txt",
                "command": "NEVER RUN",
            },
        },
    }
    if fault == "session":
        task["conversation_id"] = "other"
    if fault in {"parent_ready", "parent_running"}:
        task["parent_task_id"] = "parent1"
    writes = []
    checks = []

    def handler(request):
        path = request.url.path
        if fault == "unavailable":
            return httpx.Response(503)
        if request.method == "GET":
            if path == "/v1/tasks/parent1":
                return httpx.Response(
                    200,
                    json={
                        "id": "parent1",
                        "state": "running" if fault == "parent_running" else "ready",
                    },
                )
            if path == "/v1/tasks/recovery":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "task": task,
                                "action": "attention_required"
                                if fault == "attention"
                                else "resume_check",
                            }
                        ]
                    },
                )
            return httpx.Response(200, json=task)
        writes.append(path)
        body = json.loads(request.content)
        if path.endswith("transitions"):
            task["state"] = body["target_state"]
            if task["state"] == "running":
                task["attempts"] += 1
            return httpx.Response(200, json=task)
        if path.endswith("acceptance-checks"):
            checks.append(body)
            return httpx.Response(200, json={"id": "ck1", "attempt": task["attempts"], **body})
        raise AssertionError(f"Recovery executed an unexpected operation: {path}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        result = json.loads(
            await recover_task(
                {"task_id": "t1"}, server_client=client, conversation_id="c1", workspace=tmp_path
            )
        )
        if fault in {None, "parent_running"}:
            assert result["status"] == "recovered", result
            assert task["state"] == "succeeded"
            before = list(writes)
            repeated = json.loads(
                await recover_task(
                    {"task_id": "t1"},
                    server_client=client,
                    conversation_id="c1",
                    workspace=tmp_path,
                )
            )
            assert repeated["status"] == "already_closed"
            assert writes == before
            assert len(checks) == 1 and checks[0]["provenance"] == "platform_observed"
        else:
            assert result["status"] == "attention_required", result
            assert not writes
            if fault == "parent_ready":
                assert result["reason"] == "parent_task_recovery_required"
