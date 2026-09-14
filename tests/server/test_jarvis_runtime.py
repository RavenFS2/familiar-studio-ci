"""The real observer adapter must retain session and host authorization."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from omnigent.server.jarvis_runtime import JarvisRuntime


def runtime():
    profile = {"owner_id": "alice", "session_id": "jarvis", "paused": False}
    stores = Mock()
    stores.get.return_value = profile
    stores.get_for_session.return_value = profile
    conversations = Mock()
    conversations.get_conversation.return_value = SimpleNamespace(
        id="jarvis",
        root_conversation_id="jarvis",
        host_id="host",
        live_status="idle",
        archived=False,
    )
    conversations.list_items.return_value = SimpleNamespace(data=[])
    conversations.list_conversations.return_value = SimpleNamespace(
        data=[],
        has_more=False,
        last_id=None,
    )
    return JarvisRuntime(
        store=stores,
        conversation_store=conversations,
        governance_store=Mock(),
        task_store=None,
        permission_store=Mock(),
        host_store=Mock(),
        host_registry=Mock(),
        runner_router=Mock(),
        tunnel_registry=Mock(),
        file_store=Mock(),
        artifact_store=Mock(),
        post_event=AsyncMock(return_value={"queued": True, "item_id": "receipt"}),
        app=SimpleNamespace(state=SimpleNamespace()),
    ), profile


@pytest.mark.asyncio
async def test_revoked_acl_does_not_launch_or_send():
    adapter, profile = runtime()
    with (
        patch(
            "omnigent.server.jarvis_runtime.require_access", AsyncMock(side_effect=PermissionError)
        ),
        patch("omnigent.server.routes.sessions._launch_runner_on_host", AsyncMock()) as launch,
    ):
        assert await adapter.wake(profile, {"id": "event", "summary": "error"}) == "uncertain"
        launch.assert_not_called()


@pytest.mark.asyncio
async def test_foreign_host_is_rejected_before_dispatch():
    adapter, profile = runtime()
    with (
        patch("omnigent.server.jarvis_runtime.require_access", AsyncMock()),
        patch(
            "omnigent.server.routes._host_launch.resolve_host_owner", side_effect=PermissionError
        ),
        patch(
            "omnigent.server.routes.sessions._dispatch_session_event_to_runner", AsyncMock()
        ) as dispatch,
    ):
        assert await adapter.wake(profile, {"id": "event"}) == "offline"
        dispatch.assert_not_called()


@pytest.mark.asyncio
async def test_manual_input_pending_defers_wake():
    adapter, profile = runtime()
    adapter.conversations.list_items.return_value = SimpleNamespace(
        data=[SimpleNamespace(data=SimpleNamespace(role="user"))]
    )
    with (
        patch("omnigent.server.jarvis_runtime.require_access", AsyncMock()),
        patch(
            "omnigent.server.routes.sessions._dispatch_session_event_to_runner", AsyncMock()
        ) as dispatch,
    ):
        assert await adapter.wake(profile, {"id": "event"}) == "deferred"
        dispatch.assert_not_called()


@pytest.mark.asyncio
async def test_dispatch_failure_is_uncertain_not_offline():
    adapter, profile = runtime()
    adapter.post_event.side_effect = TimeoutError
    with (
        patch("omnigent.server.jarvis_runtime.require_access", AsyncMock()),
        patch("omnigent.server.routes._host_launch.resolve_host_owner", return_value=Mock()),
        patch(
            "omnigent.server.routes.sessions._get_runner_client", AsyncMock(return_value=Mock())
        ),
        patch("omnigent.server.routes.sessions._ensure_runner_session_initialized", AsyncMock()),
        patch(
            "omnigent.server.routes.sessions._dispatch_session_event_to_runner",
            AsyncMock(side_effect=TimeoutError),
        ) as dispatch,
    ):
        assert await adapter.wake(profile, {"id": "event"}) == "uncertain"
        assert adapter.post_event.call_count == 1
        dispatch.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [False, True])
async def test_background_message_uses_input_policy_and_stop_gates(db_uri, stop):
    from fastapi import FastAPI, Request

    from omnigent.errors import OmnigentError
    from omnigent.server.emergency_stop import EmergencyStopError
    from omnigent.server.routes.sessions import create_sessions_router
    from omnigent.server.schemas import SessionEventInput
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    conversations = SqlAlchemyConversationStore(db_uri)
    agents = SqlAlchemyAgentStore(db_uri)
    agent_id = "087b7cb7ac30abf4debfaa578d052ec6"
    agents.create(agent_id, "policy-agent", "agent/bundle")
    conv = conversations.create_conversation(agent_id=agent_id)
    app = FastAPI()
    router = create_sessions_router(conversations, agents)
    request = Request({"type": "http", "method": "POST", "app": app, "headers": []})
    body = SessionEventInput(
        type="message", data={"role": "user", "content": [{"type": "input_text", "text": "wake"}]}
    )
    with (
        patch(
            "omnigent.server.routes.sessions._evaluate_input_policy",
            AsyncMock(return_value={"verdict": "deny", "reason": "blocked"}),
        ),
        patch("omnigent.server.routes.sessions._persist_policy_deny_sentinel", AsyncMock()),
        patch("omnigent.server.routes.sessions._publish_input_deny_terminal"),
        patch("omnigent.server.routes.sessions._launch_runner_on_host", AsyncMock()) as launch,
        patch(
            "omnigent.server.routes.sessions._dispatch_session_event_to_runner", AsyncMock()
        ) as dispatch,
        patch(
            "omnigent.server.emergency_stop.require_tree_running",
            side_effect=EmergencyStopError("stopped") if stop else None,
        ),
    ):
        if stop:
            with pytest.raises(OmnigentError, match="stopped"):
                await router.post_background_event(
                    request, conv.id, body, None, AsyncMock(return_value=True)
                )
        else:
            result = await router.post_background_event(
                request, conv.id, body, None, AsyncMock(return_value=True)
            )
            assert result["denied"]
        launch.assert_not_called()
        dispatch.assert_not_called()


def governance_state():
    return {
        "phase": "ready",
        "revision": 8,
        "passport": {"goal": "Ship a five-minute prototype", "outcome": "Working demo"},
        "limits": {
            "max_active": 3,
            "max_dispatches": 8,
            "max_per_account": 1,
            "time_budget_seconds": 1500,
        },
        "timing": {"started_at": 100, "deadline_at": 1600},
        "decision": {
            "summary": "Approved scoped plan",
            "resolutions": {"discussion-a": "Use a stub"},
        },
        "members": [
            {
                "id": "backend",
                "role": "manager",
                "model": "gpt-5.6-sol",
                "route": "codex",
                "supervisor_id": "technical",
                "session_id": "child",
                "account_key": "private-account",
                "memory": ["private-memory"],
            }
        ],
        "proposals": {"secret": "blind-proposal"},
        "discussion": ["private-discussion"],
        "reservations": {"lease": "private-reservation"},
        "_write_versions": {"barrier": 7},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [False, True])
async def test_project_read_exposes_authorized_governance_resources_and_team(managed):
    adapter, profile = runtime()
    adapter.can_access = AsyncMock(return_value=True)
    adapter.conversations.get_conversation.return_value.title = "Demo"
    adapter.governance.get_for_session.return_value = governance_state() if managed else None
    result = await adapter.read_project(profile, {"session_id": "project"})
    if not managed:
        assert result["governance"] is None
        return
    summary = result["governance"]
    assert summary["passport"]["goal"] == "Ship a five-minute prototype"
    assert summary["limits"]["time_budget_seconds"] == 1500
    assert summary["timing"] == {"started_at": 100, "deadline_at": 1600}
    assert summary["decision"]["summary"] == "Approved scoped plan"
    assert summary["members"] == [
        {
            "id": "backend",
            "role": "manager",
            "model": "gpt-5.6-sol",
            "route": "codex",
            "supervisor_id": "technical",
            "session_id": "child",
        }
    ]
    assert not summary["truncated"]
    assert "private" not in str(summary) and "blind-proposal" not in str(summary)


@pytest.mark.asyncio
async def test_project_read_includes_recorded_worker_cost_coverage():
    adapter, profile = runtime()
    adapter.can_access = AsyncMock(return_value=True)
    adapter.conversations.get_conversation.return_value.title = "Demo"
    adapter.governance.get_for_session.return_value = None
    adapter.conversations.list_conversations.return_value.data = [
        SimpleNamespace(
            id="project", parent_conversation_id=None, session_usage={"total_cost_usd": 2}
        ),
        SimpleNamespace(id="worker", parent_conversation_id="project", session_usage={}),
    ]
    result = await adapter.read_project(profile, {"session_id": "project"})
    assert result["usage"]["recorded_cost_usd"] == 2
    assert result["usage"]["sessions_unpriced"] == 1


@pytest.mark.asyncio
async def test_project_governance_summary_is_bounded_and_allowlisted():
    import json

    adapter, profile = runtime()
    adapter.can_access = AsyncMock(return_value=True)
    adapter.conversations.get_conversation.return_value.title = "Demo"
    state = governance_state()
    state["passport"]["goal"] = "g" * 12000
    state["passport"]["unknown"] = "private-passport"
    state["limits"]["unknown"] = "private-limit"
    state["timing"]["unknown"] = "private-timing"
    state["decision"]["summary"] = "d" * 12000
    state["decision"]["resolutions"] = {str(n): "r" * 12000 for n in range(4)}
    state["members"] = [{**state["members"][0], "route": "z" * 4000} for _ in range(101)]
    adapter.governance.get_for_session.return_value = state
    summary = (await adapter.read_project(profile, {"session_id": "project"}))["governance"]
    assert summary["truncated"]
    assert len(summary["passport"]["goal"]) <= 2000
    assert len(summary["decision"]["summary"]) <= 4000
    assert len(summary["decision"]["resolutions"]) == 3
    assert len(summary["members"]) == 100
    assert all(len(member["route"]) <= 256 for member in summary["members"])
    assert len(json.dumps(summary)) < 100000
    assert "private" not in json.dumps(summary)


@pytest.mark.asyncio
async def test_project_read_denied_before_governance_lookup():
    adapter, profile = runtime()
    adapter.can_access = AsyncMock(return_value=False)
    with pytest.raises(PermissionError):
        await adapter.read_project(profile, {"session_id": "project"})
    adapter.governance.get_for_session.assert_not_called()
    adapter.conversations.list_conversations.assert_not_called()


@pytest.mark.asyncio
async def test_governance_summary_does_not_expand_observer_fingerprint():
    adapter, profile = runtime()
    adapter.can_access = AsyncMock(return_value=True)
    adapter.conversations.get_conversation.return_value.title = "Demo"
    state = governance_state()
    adapter.governance.get_for_session.return_value = state
    first = await adapter.inspect_project(profile, {"session_id": "project"})
    state["limits"]["time_budget_seconds"] = 300
    state["passport"]["goal"] = "Updated detail"
    second = await adapter.inspect_project(profile, {"session_id": "project"})
    assert first == second


@pytest.mark.asyncio
async def test_project_read_uses_server_clock_without_changing_incident_identity():
    adapter, profile = runtime()
    adapter.can_access = AsyncMock(return_value=True)
    adapter.conversations.get_conversation.return_value.title = "Demo"
    adapter.governance.get_for_session.return_value = governance_state()
    with patch("time.time", return_value=1788873600.125):
        snapshot = await adapter.read_project(profile, {"session_id": "project"})
        first = await adapter.inspect_project(profile, {"session_id": "project"})
    assert snapshot["server_time"] == 1788873600.125
    assert isinstance(snapshot["server_time"], float)
    with patch("time.time", return_value=1788873870.875):
        second = await adapter.inspect_project(profile, {"session_id": "project"})
    assert first == second


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,now,exceeded",
    [
        ("running", 1599.5, False),
        ("running", 1600.5, True),
        ("idle", 1800.0, False),
        ("completed", 1800.0, False),
    ],
)
async def test_deadline_failure_only_for_overdue_running_project(status, now, exceeded):
    adapter, profile = runtime()
    adapter.can_access = AsyncMock(return_value=True)
    conv = adapter.conversations.get_conversation.return_value
    conv.title, conv.live_status = "Demo", status
    adapter.governance.get_for_session.return_value = governance_state()
    with patch("time.time", return_value=now):
        event = await adapter.inspect_project(profile, {"session_id": "project"})
    assert (event["kind"] == "failure") is exceeded
    assert ("time_budget_exceeded" in event["summary"]) is exceeded
    if exceeded:
        with patch("time.time", return_value=now + 120):
            later = await adapter.inspect_project(profile, {"session_id": "project"})
        assert event["incident_key"] == later["incident_key"]
        assert "1600" in event["summary"]


@pytest.mark.asyncio
@pytest.mark.parametrize("deadline", [None, "1600", True, float("nan"), float("inf")])
async def test_invalid_deadline_does_not_invent_budget_failure(deadline):
    adapter, profile = runtime()
    adapter.can_access = AsyncMock(return_value=True)
    conv = adapter.conversations.get_conversation.return_value
    conv.title, conv.live_status = "Demo", "running"
    state = governance_state()
    state["timing"]["deadline_at"] = deadline
    adapter.governance.get_for_session.return_value = state
    with patch("time.time", return_value=1800.0):
        event = await adapter.inspect_project(profile, {"session_id": "project"})
    assert event["kind"] == "project_update"
    assert "time_budget_exceeded" not in event["summary"]
