"""Event waiting must avoid model polling and retain dispatch ownership."""

import asyncio
import json

import httpx
import pytest

from omnigent.runner import app
from omnigent.runner.tool_dispatch import _subagent_task_result


@pytest.fixture
def child():
    entry = app.register_subagent_work(
        parent_session_id="wait-parent", child_session_id="wait-child", agent="worker", title="UI"
    )
    yield entry
    app.unregister_subagent_work_for_session("wait-parent")


async def result(child, seconds=1):
    return json.loads(
        await _subagent_task_result(
            {"task_id": child.child_session_id, "work_id": child.work_id, "wait_seconds": seconds},
            conversation_id=child.parent_session_id,
            server_client=None,
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
async def test_wait_returns_terminal_event_without_polling(child, status):
    task = asyncio.create_task(result(child))
    await asyncio.sleep(0)
    assert not task.done()
    app.mark_subagent_work_terminal(child.child_session_id, status=status, output="receipt")
    answer = await asyncio.wait_for(task, 0.5)
    assert answer["status"] == status
    assert answer["output"] == "receipt"
    assert answer["wait_status"] == "terminal"


@pytest.mark.asyncio
async def test_wait_timeout_is_explicit(child):
    answer = await result(child, 0.01)
    assert answer["terminal"] is False
    assert answer["wait_status"] == "timed_out"


@pytest.mark.asyncio
async def test_wait_detects_superseded_dispatch(child):
    task = asyncio.create_task(result(child))
    await asyncio.sleep(0)
    newer = app.register_subagent_work(
        parent_session_id=child.parent_session_id,
        child_session_id=child.child_session_id,
        agent="worker",
        title="new",
    )
    answer = await asyncio.wait_for(task, 0.5)
    assert answer["stale"] is True
    assert answer["live_work_id"] == newer.work_id


@pytest.mark.asyncio
async def test_new_parent_input_releases_wait_without_cancelling_child(child):
    task = asyncio.create_task(result(child))
    await asyncio.sleep(0)
    app.interrupt_subagent_result_waits(child.parent_session_id)
    answer = await asyncio.wait_for(task, 0.5)
    assert answer["wait_status"] == "interrupted"
    assert child.status == "launching"


@pytest.mark.asyncio
async def test_wait_cancellation_propagates_and_cleans_up(child):
    task = asyncio.create_task(result(child))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not app._subagent_result_waiters


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds", [-1, 61, True, "60", float("nan")])
async def test_invalid_wait_is_rejected(child, seconds):
    answer = await result(child, seconds)
    assert answer["error"] == "invalid_wait_seconds"


@pytest.mark.asyncio
async def test_only_confirmed_cancellation_closes_snapshotted_tasks(child, monkeypatch):
    from omnigent.runner.identity import RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR

    monkeypatch.setenv(RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR, "test-runner-secret")
    child.cancelled_task_snapshots = [{"id": "a" * 32, "attempts": 1}]
    receipts = []

    async def handler(request):
        receipts.append(json.loads(request.content))
        return httpx.Response(200, json={"changed": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        await app.reconcile_cancelled_subagent(child, client)
        assert not receipts
        app.mark_subagent_work_terminal(child.child_session_id, status="cancelled", output=None)
        await app.reconcile_cancelled_subagent(child, client)
    assert receipts == [{"conversation_id": child.child_session_id, "attempts": 1}]


def test_redispatch_cannot_overtake_pending_cancellation_receipt(child):
    child.status = "cancelled"
    child.cancelled_task_snapshots = [{"id": "a" * 32, "attempts": 1}]
    with pytest.raises(ValueError, match="cancellation reconciliation"):
        app.register_subagent_work(
            parent_session_id=child.parent_session_id,
            child_session_id=child.child_session_id,
            agent="worker",
            title="too early",
        )
    assert app.get_subagent_work(child.child_session_id) is child


@pytest.mark.parametrize("snapshot_pending", [True, False])
def test_inbox_drain_preserves_cancellation_cleanup_barrier(child, snapshot_pending):
    from omnigent.runner.tool_dispatch import _cleanup_drained_subagent_work

    child.status = "cancelled"
    child.delivered = True
    child.cancellation_snapshot_pending = snapshot_pending
    if not snapshot_pending:
        child.cancelled_task_snapshots = [{"id": "a" * 32, "attempts": 1}]
    _cleanup_drained_subagent_work(
        {
            "type": "sub_agent",
            "status": "cancelled",
            "task_id": child.child_session_id,
            "work_id": child.work_id,
        }
    )
    assert app.get_subagent_work(child.child_session_id) is child
    with pytest.raises(ValueError, match="cancellation reconciliation"):
        app.register_subagent_work(
            parent_session_id=child.parent_session_id,
            child_session_id=child.child_session_id,
            agent="worker",
            title="unsafe",
        )


@pytest.mark.asyncio
async def test_uncertain_cancel_receipt_retries_before_redispatch(child, monkeypatch):
    from omnigent.runner.identity import RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR
    from omnigent.runner.tool_dispatch import _reconcile_before_child_redispatch

    monkeypatch.setenv(RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR, "test-runner-secret")
    child.status = "cancelled"
    child.cancelled_task_snapshots = [{"id": "a" * 32, "attempts": 1}]
    recovered = False

    async def handler(request):
        return httpx.Response(
            200,
            json={
                "changed": recovered,
                "task": {
                    "state": "running",
                    "attempts": 1,
                    "conversation_id": child.child_session_id,
                },
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        assert not await _reconcile_before_child_redispatch(child.child_session_id, client)
        recovered = True
        assert await _reconcile_before_child_redispatch(child.child_session_id, client)


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", [503, "malformed"])
async def test_unknown_post_cancel_task_snapshot_blocks_redispatch_until_recovery(
    child, monkeypatch, unavailable
):
    from omnigent.runner.identity import RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR
    from omnigent.runner.tool_dispatch import (
        _cancel_subagent_task,
        _reconcile_before_child_redispatch,
    )

    monkeypatch.setenv(RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR, "test-runner-secret")
    recovered = False

    async def handler(request):
        if request.url.path.endswith("/events"):
            app.mark_subagent_work_terminal(
                child.child_session_id, status="cancelled", output=None
            )
            return httpx.Response(200, json={"queued": True})
        if not recovered:
            return (
                httpx.Response(503)
                if unavailable == 503
                else httpx.Response(200, json={"data": None})
            )
        return httpx.Response(200, json={"data": []})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        await _cancel_subagent_task(
            {"task_id": child.child_session_id},
            conversation_id=child.parent_session_id,
            server_client=client,
        )
        assert not await _reconcile_before_child_redispatch(child.child_session_id, client)
        with pytest.raises(ValueError, match="cancellation reconciliation"):
            app.register_subagent_work(
                parent_session_id=child.parent_session_id,
                child_session_id=child.child_session_id,
                agent="worker",
                title="unsafe",
            )
        recovered = True
        assert await _reconcile_before_child_redispatch(child.child_session_id, client)


@pytest.mark.asyncio
async def test_cancel_snapshots_task_declared_while_interrupt_is_in_flight(child, monkeypatch):
    from omnigent.runner.identity import RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR
    from omnigent.runner.tool_dispatch import (
        _cancel_subagent_task,
        _reconcile_before_child_redispatch,
    )

    monkeypatch.setenv(RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR, "test-runner-secret")
    declared = []
    closed = []

    async def handler(request):
        if request.url.path.endswith("/events"):
            declared.append(
                {
                    "id": "a" * 32,
                    "conversation_id": child.child_session_id,
                    "state": "running",
                    "attempts": 1,
                }
            )
            app.mark_subagent_work_terminal(
                child.child_session_id, status="cancelled", output=None
            )
            return httpx.Response(200, json={"queued": True})
        if request.method == "GET":
            return httpx.Response(200, json={"data": list(declared)})
        closed.append(request.url.path)
        return httpx.Response(200, json={"changed": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        await _cancel_subagent_task(
            {"task_id": child.child_session_id},
            conversation_id=child.parent_session_id,
            server_client=client,
        )
        assert await _reconcile_before_child_redispatch(child.child_session_id, client)
    assert closed == [f"/v1/tasks/{'a' * 32}/cancelled-attempt"]


@pytest.mark.asyncio
async def test_concurrent_cleanup_sends_one_receipt(child, monkeypatch):
    from omnigent.runner.identity import RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR

    monkeypatch.setenv(RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR, "test-runner-secret")
    child.status = "cancelled"
    child.cancelled_task_snapshots = [{"id": "a" * 32, "attempts": 1}]
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def handler(request):
        calls.append(request.url.path)
        entered.set()
        await release.wait()
        return httpx.Response(200, json={"changed": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        first = asyncio.create_task(app.reconcile_cancelled_subagent(child, client))
        await entered.wait()
        second = asyncio.create_task(app.reconcile_cancelled_subagent(child, client))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second)
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["native_proxy", "harness_dispatch"])
async def test_wait_through_both_dispatch_paths(child, path):
    from omnigent.runner.proxy_mcp_manager import ProxyMcpManager
    from omnigent.runner.tool_dispatch import dispatch_tool_locally, execute_tool

    posted = []
    arguments = {"task_id": child.child_session_id, "work_id": child.work_id, "wait_seconds": 1}

    async def handler(request):
        body = json.loads(request.content)
        if body.get("method") == "tools/call":
            output = await execute_tool(
                tool_name=body["params"]["name"],
                arguments=json.dumps(body["params"]["arguments"]),
                conversation_id=child.parent_session_id,
            )
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {"content": [{"type": "text", "text": output}]},
                },
            )
        posted.append(body)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        if path == "native_proxy":
            call = ProxyMcpManager(child.parent_session_id, client).call_tool(
                None, "sys_task_result", arguments
            )
        else:
            call = dispatch_tool_locally(
                tool_name="sys_task_result",
                arguments=json.dumps(arguments),
                conversation_id=child.parent_session_id,
                call_id="wait-call",
                response_id="turn",
                harness_client=client,
            )
        task = asyncio.create_task(call)
        await asyncio.sleep(0)
        assert not task.done()
        app.mark_subagent_work_terminal(
            child.child_session_id, status="completed", output="browser receipt"
        )
        answer = json.loads(await asyncio.wait_for(task, 0.5))
    assert answer["status"] == "completed"
    if path == "harness_dispatch":
        assert len(posted) == 1
        assert json.loads(posted[0]["output"])["output"] == "browser receipt"


@pytest.mark.asyncio
async def test_cancel_tool_closes_declared_ui_task_after_runner_confirms(db_uri, monkeypatch):
    from fastapi import FastAPI

    from omnigent.runner.identity import RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR, token_bound_runner_id
    from omnigent.runner.tool_dispatch import _cancel_subagent_task
    from omnigent.server.routes.tasks import create_tasks_router
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore
    from tests.runner import conftest as support

    token = "test-owning-runner"
    monkeypatch.setenv(RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR, token)
    conv = SqlAlchemyConversationStore(db_uri).create_conversation(
        runner_id=token_bound_runner_id(token)
    )
    store = SqlAlchemyTaskStore(db_uri)
    declared = store.create(
        goal="Build UI",
        acceptance_kind="command",
        acceptance_spec={"command": "node --test"},
        conversation_id=conv.id,
    )
    store.transition(declared.id, "ready")
    store.transition(declared.id, "running")
    server = FastAPI()
    server.include_router(create_tasks_router(store), prefix="/v1")
    receipt = asyncio.Event()
    runner_client = None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server), base_url="http://server"
    ) as task_client:

        async def route(request):
            if request.url.path.endswith("/events"):
                return await runner_client.post(request.url.path, json=json.loads(request.content))
            response = await task_client.request(
                request.method,
                str(request.url),
                content=request.content,
                headers=dict(request.headers),
            )
            if request.url.path.endswith("/cancelled-attempt"):
                receipt.set()
            return response

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(route), base_url="http://server"
        ) as control:
            monkeypatch.setattr(support, "NullServerClient", lambda: control)
            gate = asyncio.Event()
            runner, _, harness = support._build_interrupt_app(gate)
            from omnigent.runtime.capability_activation import AutonomousLifecycleState

            lifecycle = AutonomousLifecycleState(active_task_id=declared.id, mutation_generation=1)
            runner.state.autonomous_lifecycles[conv.id] = lifecycle
            entry = app.register_subagent_work(
                parent_session_id="wait-parent", child_session_id=conv.id, agent="ui", title="UI"
            )
            try:
                async with support._runner_client(runner) as runner_client:
                    await runner_client.post(
                        "/v1/sessions", json={"session_id": conv.id, "agent_id": "ag_int_test"}
                    )
                    await runner_client.post(
                        f"/v1/sessions/{conv.id}/events",
                        json={
                            "type": "message",
                            "role": "user",
                            "model": "test-agent",
                            "content": [{"type": "input_text", "text": "build UI"}],
                            "harness": "openai-agents",
                        },
                    )
                    await asyncio.wait_for(harness.post_seen.wait(), 1)
                    await _cancel_subagent_task(
                        {"task_id": conv.id, "work_id": entry.work_id},
                        conversation_id="wait-parent",
                        server_client=control,
                    )
                    gate.set()
                    await asyncio.wait_for(receipt.wait(), 2)
                assert store.get(declared.id).state == "abandoned"
                assert entry.status == "cancelled"
                assert lifecycle.active_task_id is None
            finally:
                gate.set()
                app.unregister_subagent_work_for_session("wait-parent")
