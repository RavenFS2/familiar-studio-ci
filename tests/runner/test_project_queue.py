"""The normal delegate consumes a queue reservation and binds Task before message."""

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from omnigent.runner.project_governance import execute_delegate
from omnigent.stores.project_work_queue import ProjectWorkQueueStore
from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore
from tests.orchestration.test_project_work_queue import node
from tests.server.routes.test_project_governance import conversation, send, start_payload
from tests.server.routes.test_project_governance import harness as governance_harness

harness = governance_harness


async def test_preclaimed_delegate_binds_task_before_any_worker_execution(harness, monkeypatch):
    from omnigent.orchestration.project_work_queue import queue_assignment

    client, governance, conversations = harness
    root = uuid4().hex
    conversations[root] = conversation(root, labels={})
    assert send(client, root, "start", start_payload(), 0).status_code == 200
    state = governance.get_for_session(root)
    state.pop("delivery_protocol")  # Stored v1 project fixture, before the v2 rollout.
    state.update(phase="ready", revision=1)
    governance.save(state, expected_revision=0)
    tasks = SqlAlchemyTaskStore(governance.storage_location)
    parent = tasks.create(
        goal="Project",
        acceptance_kind="command",
        acceptance_spec={"command": "pytest"},
        conversation_id=root,
    )
    tasks.transition(parent.id, "ready")
    tasks.transition(parent.id, "running")
    queue = ProjectWorkQueueStore(governance.storage_location)
    queue.publish(root, [node("api", "backend")], expected_revision=1)
    claim = queue.claim(root)
    launches = []

    monkeypatch.setattr(
        "omnigent.runner.project_governance.preflight_routes",
        lambda routes: {key: {"readiness": {"status": "available"}} for key in routes},
    )

    @client.app.get("/v1/sessions/{session_id}")
    def get_session(session_id):
        return vars(conversations[session_id])

    async def launch(args, **kwargs):
        child = uuid4().hex
        conversations[child] = conversation(
            child,
            parent_conversation_id=root,
            root_conversation_id=root,
            sub_agent_name="codex",
            workspace=args["args"]["workspace"],
        )
        await kwargs["before_send"](child)
        task = tasks.get(claim["task_id"])
        assert task.state == "running" and task.conversation_id == child
        assert kwargs["admission_provider_account"]
        launches.append(child)
        return json.dumps({"status": "launching", "work_id": child, "task_id": child})

    monkeypatch.setattr("omnigent.runner.tool_dispatch._execute_subagent_tool", launch)
    args = {
        "member_id": "backend",
        "input": queue_assignment(claim),
        "expected_revision": governance.get_for_session(root)["revision"],
        "queue_reservation_id": claim["reservation_id"],
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=client.app), base_url="http://server"
    ) as server:
        result = json.loads(
            await execute_delegate(args, server_client=server, conversation_id=root)
        )
        assert result.get("status") == "launching", result
        again = json.loads(
            await execute_delegate(args, server_client=server, conversation_id=root)
        )
        assert "error" in again
    assert len(launches) == 1
    assert len(governance.get_for_session(root)["reservations"]) == 1


@pytest.mark.parametrize("count", [3, 60])
async def test_queue_runner_starts_independent_claims_before_waiting(monkeypatch, count):
    from omnigent.runner.project_queue import run_queue

    claims = [
        dict(node(str(i), str(i)), task_id=str(i), reservation_id=str(i)) for i in range(count)
    ]
    calls = []
    gate = asyncio.Event()

    def handler(request):
        if request.url.path.endswith("/policies/evaluate"):
            assert json.loads(request.content)["event"]["data"]["name"] == "project_delegate"
            return httpx.Response(200, json={"result": "POLICY_ACTION_ALLOW"})
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "root_session_id": "root",
                    "revision": 1,
                    "work_queue": {"nodes": {}, "paused": False},
                    "reservations": {},
                },
            )
        action = json.loads(request.content)["action"]
        if action == "queue_claim":
            return httpx.Response(200, json={"claim": claims.pop(0) if claims else None})
        return httpx.Response(200, json={"queue": {"nodes": {}, "paused": False}})

    async def delegate(args, **kwargs):
        calls.append(args["queue_reservation_id"])
        if len(calls) == count:
            gate.set()
        await asyncio.wait_for(gate.wait(), 2)
        return json.dumps({"status": "launching"})

    monkeypatch.setattr("omnigent.runner.project_governance.execute_delegate", delegate)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as server:
        result = await run_queue(server, "root", None)
    assert result["admitted"] == count and len(calls) == count


async def test_real_queue_refills_without_waiting_for_unrelated_worker(harness, monkeypatch):
    from sqlalchemy import update

    from omnigent.db.db_models import SqlTaskAcceptanceCheck
    from omnigent.runner.project_queue import run_queue

    client, governance, conversations = harness
    root = uuid4().hex
    conversations[root] = conversation(root, labels={})
    payload = start_payload()
    payload["members"].append({**payload["members"][-1], "id": "frontend", "scope": "ui"})
    assert send(client, root, "start", payload, 0).status_code == 200
    state = governance.get_for_session(root)
    state.pop("delivery_protocol")  # Stored v1 project fixture, before the v2 rollout.
    state.update(phase="ready", revision=1)
    governance.save(state, expected_revision=0)
    tasks = SqlAlchemyTaskStore(governance.storage_location)
    parent = tasks.create(
        goal="Project",
        acceptance_kind="command",
        acceptance_spec={"command": "pytest"},
        conversation_id=root,
    )
    tasks.transition(parent.id, "ready")
    tasks.transition(parent.id, "running")
    queue = ProjectWorkQueueStore(governance.storage_location)
    queue.publish(
        root,
        [node("api", "backend"), node("ui", "frontend"), node("review", "backend", ["api"])],
        expected_revision=1,
    )
    monkeypatch.setattr(
        "omnigent.runner.project_governance.preflight_routes",
        lambda routes: {key: {"readiness": {"status": "available"}} for key in routes},
    )
    launches = []
    outputs = {}
    client.app.state.conversation_store.list_items = lambda session, **kw: SimpleNamespace(
        data=outputs.get(session, [])
    )

    @client.app.get("/v1/sessions/{session_id}")
    def get_session(session_id):
        return vars(conversations[session_id])

    @client.app.post("/v1/sessions/{session_id}/policies/evaluate")
    def policy(session_id):
        return {"result": "POLICY_ACTION_ALLOW"}

    async def launch(args, **kwargs):
        child = args.get("session_id") or uuid4().hex
        if child not in conversations:
            conversations[child] = conversation(
                child,
                parent_conversation_id=root,
                root_conversation_id=root,
                sub_agent_name="codex",
                labels={},
                runner_online=True,
                workspace=args["args"]["workspace"],
            )
        conversations[child].live_status = "running"
        await kwargs["before_send"](child)
        launches.append(child)
        return json.dumps({"status": "launching", "work_id": uuid4().hex, "task_id": child})

    monkeypatch.setattr("omnigent.runner.tool_dispatch._execute_subagent_tool", launch)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=client.app), base_url="http://server"
    ) as server:
        assert (await run_queue(server, root, None))["admitted"] == 2
        graph = queue.read(root)
        api, ui = graph["nodes"]["api"], graph["nodes"]["ui"]
        # Binding precedes first send: a briefly idle child with a running Task
        # must not be abandoned by a concurrent observer.
        conversations[api["session_id"]].live_status = "idle"
        assert (await run_queue(server, root, None))["admitted"] == 0
        assert queue.read(root)["nodes"]["api"]["state"] == "bound"
        assert tasks.get(api["task_id"]).state == "running"
        check = tasks.record_check(api["task_id"], outcome="passed", provenance="agent_reported")
        # Seed server-observed evidence; production creation remains protected by
        # the existing runner-bound check API, exercised by its own gate tests.
        with tasks._session("test_observation") as session:
            session.execute(
                update(SqlTaskAcceptanceCheck)
                .where(SqlTaskAcceptanceCheck.id == check.id)
                .values(provenance="platform_observed")
            )
        tasks.transition(api["task_id"], "succeeded", terminal_reason="verified fixture")
        conversations[api["session_id"]].live_status = "idle"
        outputs[api["session_id"]] = [
            SimpleNamespace(
                id=uuid4().hex,
                type="message",
                status="completed",
                data=SimpleNamespace(role="assistant"),
            )
        ]
        assert (await run_queue(server, root, None))["admitted"] == 1
        assert tasks.get(ui["task_id"]).state == "running"
        graph = queue.read(root)
        assert graph["nodes"]["api"]["state"] == "succeeded"
        assert graph["nodes"]["review"]["state"] == "bound"
        assert (await run_queue(server, root, None))["admitted"] == 0
    assert len(launches) == 3


async def test_queue_cannot_bypass_a_delegate_policy_denial(monkeypatch):
    from omnigent.runner.project_queue import run_queue

    claims = [dict(node("a", "dev"), task_id="task", reservation_id="seat")]
    actions = []

    def handler(request):
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "root_session_id": "root",
                    "revision": 1,
                    "work_queue": {"nodes": {}, "paused": False},
                    "reservations": {},
                },
            )
        if request.url.path.endswith("/policies/evaluate"):
            return httpx.Response(200, json={"result": "POLICY_ACTION_DENY"})
        action = json.loads(request.content)["action"]
        actions.append(action)
        return httpx.Response(
            200, json={"claim": claims.pop(0) if action == "queue_claim" and claims else None}
        )

    from unittest.mock import AsyncMock

    delegate = AsyncMock(return_value='{"status":"launching"}')
    monkeypatch.setattr("omnigent.runner.project_governance.execute_delegate", delegate)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as server:
        result = await run_queue(server, "root", None)
    delegate.assert_not_called()
    assert result["admitted"] == 0
    assert result["paused_reason"] == "policy_denied"
    assert "queue_pause" in actions and "release" in actions
