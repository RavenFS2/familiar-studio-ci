"""Jarvis metadata observation invokes the existing policy checked tool consumer."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import pytest
from starlette.responses import JSONResponse

from tests.server.test_jarvis_runtime import runtime

QUOTA_NOW = datetime(2026, 9, 15, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def project(tmp_path):
    """A published v1 queue with two independent writers on the same scope."""
    from omnigent.stores.project_governance_store import ProjectGovernanceStore
    from omnigent.stores.project_work_queue import ProjectWorkQueueStore
    from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore
    from tests.orchestration.test_project_governance import state
    from tests.orchestration.test_project_work_queue import node

    uri = f"sqlite:///{tmp_path / 'failover.db'}"
    governance = ProjectGovernanceStore(uri)
    snapshot = state()
    writer = next(m for m in snapshot["members"] if m["id"] == "dev")
    writer["model"] = "gpt-5"
    snapshot["members"].append(
        {
            **writer,
            "id": "dev2",
            "provider_family": "anthropic",
            "account_key": "anthropic",
            "model": "claude-opus-4",
        }
    )
    root = uuid4().hex
    snapshot.update(root_session_id=root, phase="ready")
    governance.create(snapshot)
    tasks = SqlAlchemyTaskStore(uri)
    parent = tasks.create(
        goal="Project",
        acceptance_kind="command",
        acceptance_spec={"command": "pytest"},
        conversation_id=root,
    )
    tasks.transition(parent.id, "ready")
    tasks.transition(parent.id, "running")
    queue = ProjectWorkQueueStore(uri)
    queue.publish(root, [node("a", "dev")], expected_revision=0)
    conversations = Mock()
    conversations.list_items.return_value = SimpleNamespace(data=[])
    adapter = SimpleNamespace(governance=governance, conversations=conversations)
    return adapter, governance, queue, root


async def test_quota_failover_rebinds_a_queued_node_without_losing_its_task(project):
    from omnigent.orchestration.provider_cooldown import parse_limit_signal
    from omnigent.server.quota_failover_runtime import apply_quota_failover
    from omnigent.stores.provider_quota import ProviderQuotaStore

    adapter, _governance, queue, root = project
    before = queue.read(root)["nodes"]["a"]
    quota = ProviderQuotaStore(queue.governance.storage_location)
    quota.record_signal(
        "openai", "openai", parse_limit_signal("quota exceeded", now=QUOTA_NOW), now=QUOTA_NOW
    )
    result = await apply_quota_failover(adapter, root, now=QUOTA_NOW)
    assert result["rebound"] == ["a"]
    after = queue.read(root)["nodes"]["a"]
    assert after["member_id"] == "dev2" and after["failover_from"] == "dev"
    assert after["failover_reason"] == "exhausted"
    # Task identity and queue position survive the reassignment.
    assert after["task_id"] == before["task_id"] and after["state"] == "queued"
    # The model pin follows the new seat, so model_selection cannot refuse it.
    assert after["model"] == "claude-opus-4"
    # Idempotent: a second sweep has nothing left to move.
    assert (await apply_quota_failover(adapter, root, now=QUOTA_NOW))["rebound"] == []


async def test_a_failed_dispatch_limit_message_is_recorded_for_every_chooser(project):
    from omnigent.server.quota_failover_runtime import apply_quota_failover
    from omnigent.stores.provider_quota import ProviderQuotaStore

    adapter, governance, queue, root = project
    state = governance.get_for_session(root)
    child = uuid4().hex
    state["work_queue"]["nodes"]["a"].update(state="failed", session_id=child)
    state["revision"] += 1
    governance.save(state, expected_revision=state["revision"] - 1)
    adapter.conversations.list_items.return_value = SimpleNamespace(
        data=[
            SimpleNamespace(
                type="error",
                data=SimpleNamespace(
                    model_dump=lambda mode=None: {
                        "message": "You've hit your session limit - resets 1:10pm (UTC)"
                    }
                ),
            )
        ]
    )
    result = await apply_quota_failover(adapter, root, now=QUOTA_NOW)
    assert result["recorded"] == [
        {"provider_family": "openai", "account_key": "openai", "state": "rate_limited"}
    ]
    row = ProviderQuotaStore(queue.governance.storage_location).current(
        "openai", "openai", now=QUOTA_NOW
    )
    assert row is not None and row["state"] == "rate_limited"
    # A failed node is not rebound: only a still-dispatchable seat may move.
    assert result["rebound"] == []


async def test_no_independent_seat_refuses_with_a_reason_instead_of_reassigning(project):
    from omnigent.orchestration.provider_cooldown import parse_limit_signal
    from omnigent.orchestration.quota_failover import NO_COMPATIBLE_MEMBER
    from omnigent.server.quota_failover_runtime import apply_quota_failover
    from omnigent.stores.provider_quota import ProviderQuotaStore

    adapter, _governance, queue, root = project
    quota = ProviderQuotaStore(queue.governance.storage_location)
    for family in ("openai", "anthropic"):
        quota.record_signal(
            family, family, parse_limit_signal("quota exceeded", now=QUOTA_NOW), now=QUOTA_NOW
        )
    result = await apply_quota_failover(adapter, root, now=QUOTA_NOW)
    assert result["rebound"] == []
    assert result["refusals"] == {"a": [NO_COMPATIBLE_MEMBER]}
    assert queue.read(root)["nodes"]["a"]["member_id"] == "dev"


async def test_refill_records_quota_signals_on_the_same_observation_tick():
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
            {"result": {"content": [{"type": "text", "text": json.dumps({"admitted": 1})}]}}
        )
    )
    failover = AsyncMock(return_value={"recorded": [], "rebound": [], "refusals": {}})
    with (
        patch("omnigent.server.routes._sessions.orchestration._handle_mcp_tools_call", broker),
        patch("omnigent.server.emergency_stop.require_tree_running"),
        patch("omnigent.server.quota_failover_runtime.apply_quota_failover", failover),
    ):
        result = await refill_project_queue(adapter, profile, {"session_id": "root"})
    assert result["status"] == "checked"
    failover.assert_awaited_once()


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


async def test_policy_denied_queue_result_is_reported_as_a_pause_reason():
    from omnigent.server.project_queue_runtime import refill_project_queue

    adapter, profile = runtime()
    profile["projects"] = [{"session_id": "root"}]
    adapter.can_access = AsyncMock(return_value=True)
    adapter.app.state.agent_store = Mock()
    adapter.governance.get_for_session.return_value = {
        "work_queue": {"paused": False, "nodes": {"a": {"state": "queued"}}}
    }
    body = {"admitted": 0, "not_admitted": 1, "paused_reason": "policy_denied"}
    broker = AsyncMock(
        return_value=JSONResponse(
            {"result": {"content": [{"type": "text", "text": json.dumps(body)}]}}
        )
    )
    with (
        patch("omnigent.server.routes._sessions.orchestration._handle_mcp_tools_call", broker),
        patch("omnigent.server.emergency_stop.require_tree_running"),
    ):
        result = await refill_project_queue(adapter, profile, {"session_id": "root"})
    assert result["status"] == "policy_denied"


async def test_monitored_refill_needs_no_jarvis_profile():
    from omnigent.server.project_queue_runtime import refill_monitored_queue

    adapter, _profile = runtime()
    adapter.store.get_for_session.return_value = None
    adapter.can_access = AsyncMock(return_value=True)
    adapter.app.state.agent_store = Mock()
    adapter.governance.get_for_session.return_value = {
        "work_queue": {"paused": False, "nodes": {"a": {"state": "queued"}}}
    }
    broker = AsyncMock(
        return_value=JSONResponse(
            {"result": {"content": [{"type": "text", "text": json.dumps({"admitted": 1})}]}}
        )
    )
    with (
        patch("omnigent.server.routes._sessions.orchestration._handle_mcp_tools_call", broker),
        patch("omnigent.server.emergency_stop.require_tree_running"),
    ):
        result = await refill_monitored_queue(adapter, "root", "alice")
    assert result["status"] == "checked"
    assert broker.call_args.kwargs["actor"] == {"run_as": "alice"}
    adapter.store.get_for_session.assert_not_called()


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
