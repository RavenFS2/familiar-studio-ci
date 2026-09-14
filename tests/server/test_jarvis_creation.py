"""Creation replay cannot revive revoked authority or claim uncertain delivery."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import HTTPException

from omnigent.db.db_models import SqlSessionPermission
from omnigent.server.jarvis_runtime import JarvisRuntime
from omnigent.stores.jarvis_store import JarvisStore


@pytest.fixture
def creation(tmp_path):
    store = JarvisStore(f"sqlite:///{tmp_path / 'create.db'}")
    profile, _ = store.reserve("alice", host_id="host", workspace="/test")
    sid = profile["session_id"]
    rows = {}
    items = []
    conversations = Mock()
    conversations.get_conversation.side_effect = rows.get
    conversations.list_items.side_effect = lambda *_a, **_k: SimpleNamespace(data=items)
    runtime = JarvisRuntime(
        store=store,
        conversation_store=conversations,
        governance_store=None,
        task_store=None,
        permission_store=Mock(),
        host_store=None,
        host_registry=None,
        runner_router=None,
        tunnel_registry=None,
        file_store=None,
        artifact_store=None,
    )
    conv = SimpleNamespace(
        id=sid, agent_id="agent", parent_conversation_id=None, host_id="host", workspace="/test"
    )

    async def raw_create(_request, _payload):
        rows[sid] = conv
        store.initialize_authority("alice", sid)
        return {"id": sid}

    callback = runtime.creation_adapter(
        raw_create, agent_store=Mock(), agent_cache=None, auth_provider=None
    )
    payload = {
        "conversation_id": sid,
        "agent_id": "agent",
        "host_id": "host",
        "workspace": "/test",
    }
    with (
        patch("omnigent.server.routes._auth_helpers.require_user", return_value="alice"),
        patch(
            "omnigent.server.routes._sessions.orchestration._validate_session_workspace",
            AsyncMock(return_value="/test"),
        ),
        patch("omnigent.server.jarvis_runtime.require_access", AsyncMock()),
    ):
        yield runtime, callback, payload, store, rows, conv, items


@pytest.mark.asyncio
async def test_partial_row_repairs_first_grant_then_rejects_revoked_replay(creation):
    runtime, callback, payload, store, rows, conv, _ = creation
    rows[conv.id] = conv  # crash after conversation insertion, before first grant
    assert (await callback(None, payload))["id"] == conv.id
    assert store.creation_state("alice", conv.id)["authority_initialized"]
    with store._session("revoke") as session:
        session.delete(session.get(SqlSessionPermission, (0, "alice", conv.id)))
    with pytest.raises(HTTPException) as error:
        await callback(None, payload)
    assert error.value.status_code == 403
    runtime.permissions.grant.assert_not_called()


@pytest.mark.asyncio
async def test_persisted_but_uncertain_initial_message_never_becomes_success_on_replay(creation):
    runtime, callback, payload, store, _, conv, items = creation
    payload["initial_items"] = [{"type": "message", "data": {"content": [{"text": "Build"}]}}]

    async def uncertain(*_args):
        items.append(SimpleNamespace(type="message"))
        return "uncertain"

    runtime.send_message = AsyncMock(side_effect=uncertain)
    for _ in range(2):
        with pytest.raises(HTTPException) as error:
            await callback(None, payload)
        assert error.value.status_code == 409
    runtime.send_message.assert_awaited_once()
    assert store.creation_state("alice", conv.id)["initial_dispatch"] == "uncertain"
    assert len(store.events("alice")) == 1


@pytest.mark.asyncio
async def test_proven_offline_initial_dispatch_can_retry_and_then_is_idempotent(creation):
    runtime, callback, payload, store, _, conv, _ = creation
    payload["initial_items"] = [{"type": "message", "data": {"content": [{"text": "Build"}]}}]
    runtime.send_message = AsyncMock(side_effect=["offline", "delivered"])
    with pytest.raises(HTTPException):
        await callback(None, payload)
    assert store.creation_state("alice", conv.id)["initial_dispatch"] == "not_sent"
    assert (await callback(None, payload))["id"] == conv.id
    assert (await callback(None, payload))["id"] == conv.id
    assert runtime.send_message.await_count == 2


@pytest.mark.asyncio
async def test_discussion_partial_creation_repairs_once_without_dispatch_or_regrant(creation):
    runtime, callback, payload, store, rows, conv, _ = creation
    sid = store.reserve_discussion(
        "alice", "request", title="Project", host_id="host", workspace="/test"
    )
    conv = SimpleNamespace(**{**vars(conv), "id": sid})
    rows[sid] = conv  # crash after row persistence, before initial grant
    payload = {**payload, "conversation_id": sid}
    runtime.send_message = AsyncMock()
    assert (await callback(None, payload))["id"] == sid
    assert (await callback(None, payload))["id"] == sid
    runtime.send_message.assert_not_awaited()
    with store._session("revoke_discussion") as session:
        session.delete(session.get(SqlSessionPermission, (0, "alice", sid)))
    with pytest.raises(HTTPException) as error:
        await callback(None, payload)
    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_council_dispatch_uses_own_project_manager_and_reuses_receipt(creation):
    runtime, callback, payload, store, rows, conv, _ = creation
    sid = store.reserve_discussion(
        "alice", "request", title="Project", host_id="host", workspace="/test"
    )
    store.activate_discussion("alice", sid)
    council = "a" * 32
    store.reserve_council(
        "alice",
        sid,
        {"session_id": council, "title": "Project", "host_id": "host", "workspace": "/test"},
    )
    rows[council] = SimpleNamespace(**{**vars(conv), "id": council})
    payload = {
        **payload,
        "conversation_id": council,
        "initial_items": [{"type": "message", "data": {"content": [{"text": "Build"}]}}],
    }
    runtime.send_message = AsyncMock(return_value="delivered")
    assert (await callback(None, payload))["id"] == council
    assert (await callback(None, payload))["id"] == council
    runtime.send_message.assert_awaited_once()
    assert runtime.send_message.call_args.args[0]["session_id"] == sid
    assert runtime.send_message.call_args.args[0]["scope"] == "project"
