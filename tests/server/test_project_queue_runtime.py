"""Jarvis metadata observation invokes the existing policy checked tool consumer."""

import json
from unittest.mock import AsyncMock, Mock, patch

from starlette.responses import JSONResponse

from tests.server.test_jarvis_runtime import runtime


async def test_observer_refill_uses_tool_policy_broker_without_model_message():
    from omnigent.server.project_queue_runtime import refill_project_queue

    adapter, profile = runtime()
    profile["projects"] = [{"session_id": "root"}]
    adapter.can_access = AsyncMock(return_value=True)
    adapter.app.state.agent_store = Mock()
    adapter.governance.get_for_session.return_value = {
        "work_queue": {"paused": False, "nodes": {"a": {"state": "queued"}}}
    }
    broker = AsyncMock(
        return_value=JSONResponse(
            {"result": {"content": [{"type": "text", "text": json.dumps({"admitted": 3})}]}}
        )
    )
    with (
        patch("omnigent.server.routes._sessions.orchestration._handle_mcp_tools_call", broker),
        patch("omnigent.server.emergency_stop.require_tree_running"),
    ):
        await refill_project_queue(adapter, profile, {"session_id": "root"})
    assert broker.await_count == 1
    assert broker.call_args.args[2]["arguments"] == {"action": "queue_run"}
    adapter.post_event.assert_not_called()


async def test_paused_manager_or_revoked_access_never_refills():
    from omnigent.server.project_queue_runtime import refill_project_queue

    adapter, profile = runtime()
    profile["paused"] = True
    adapter.can_access = AsyncMock(return_value=True)
    with patch(
        "omnigent.server.routes._sessions.orchestration._handle_mcp_tools_call", AsyncMock()
    ) as broker:
        await refill_project_queue(adapter, profile, {"session_id": "root"})
        profile["paused"] = False
        adapter.can_access.return_value = False
        await refill_project_queue(adapter, profile, {"session_id": "root"})
        broker.assert_not_called()


async def test_required_approval_pauses_queue_without_synthesizing_consent():
    from omnigent.server.project_queue_runtime import refill_project_queue

    adapter, profile = runtime()
    profile["projects"] = [{"session_id": "root"}]
    adapter.can_access = AsyncMock(return_value=True)
    adapter.app.state.agent_store = Mock()
    adapter.governance.get_for_session.return_value = {
        "work_queue": {"paused": False, "nodes": {"a": {"state": "queued"}}}
    }
    broker = AsyncMock(
        return_value=JSONResponse({"result": {"input_required": {"requestState": "approval"}}})
    )
    with (
        patch("omnigent.server.routes._sessions.orchestration._handle_mcp_tools_call", broker),
        patch("omnigent.server.emergency_stop.require_tree_running"),
        patch("omnigent.stores.project_work_queue.ProjectWorkQueueStore") as store,
    ):
        result = await refill_project_queue(adapter, profile, {"session_id": "root"})
    assert result["status"] == "approval_required"
    store.return_value.pause.assert_called_once_with("root", True)
    assert broker.await_count == 1


async def test_broker_disconnect_remains_observable_without_replaying_launch():
    import httpx

    from omnigent.server.project_queue_runtime import refill_project_queue

    adapter, profile = runtime()
    profile["projects"] = [{"session_id": "root"}]
    adapter.can_access = AsyncMock(return_value=True)
    adapter.app.state.agent_store = Mock()
    adapter.governance.get_for_session.return_value = {
        "work_queue": {"paused": False, "nodes": {"a": {"state": "queued"}}}
    }
    broker = AsyncMock(side_effect=httpx.ReadTimeout("lost reply"))
    with (
        patch("omnigent.server.routes._sessions.orchestration._handle_mcp_tools_call", broker),
        patch("omnigent.server.emergency_stop.require_tree_running"),
    ):
        result = await refill_project_queue(adapter, profile, {"session_id": "root"})
    assert result["status"] == "unavailable"
    assert broker.await_count == 1
