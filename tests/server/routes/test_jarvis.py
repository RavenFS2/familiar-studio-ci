"""HTTP owner boundary and authorized creation adapter."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from omnigent.server.routes.jarvis import create_jarvis_router
from omnigent.stores.jarvis_store import JarvisStore


@pytest.fixture
def harness(tmp_path, monkeypatch):
    store = JarvisStore(f"sqlite:///{tmp_path / 'routes.db'}")
    conversations = {}

    async def create(request, payload):
        sid = payload["conversation_id"]
        conversations[sid] = SimpleNamespace(
            id=sid,
            parent_conversation_id=None,
            title=payload.get("title", "Jarvis"),
            workspace=payload["workspace"],
            host_id=payload.get("host_id"),
        )
        return {"id": sid}

    create_mock = AsyncMock(side_effect=create)
    create_mock.send_message = AsyncMock(return_value="delivered")

    async def preflight(_request, payload):
        if payload["host_id"] == "invalid":
            raise HTTPException(422, "Unknown host")

    create_mock.preflight = AsyncMock(side_effect=preflight)

    async def access(user, sid, level, *args):
        if sid == "forbidden":
            raise HTTPException(404, "No access")
        return SimpleNamespace(conversation=conversations.get(sid))

    monkeypatch.setattr("omnigent.server.routes.jarvis.require_access_and_level", access)
    app = FastAPI()
    app.include_router(
        create_jarvis_router(
            store,
            SimpleNamespace(get_conversation=conversations.get),
            create_session=create_mock,
            jarvis_agent_id=lambda: "jarvis-agent",
            omni_agent_id=lambda: "omni-agent",
            send_message=create_mock.send_message,
            preflight=create_mock.preflight,
            auth_provider=SimpleNamespace(
                get_user_id=lambda req: req.headers.get("user", "alice")
            ),
        ),
        prefix="/v1",
    )
    return TestClient(app), store, conversations, create_mock


def bootstrap(client):
    response = client.post("/v1/jarvis", json={"host_id": "host", "workspace": "/test"})
    assert response.status_code == 200, response.text
    return response.json()["session_id"]


def test_bootstrap_reuses_and_pins_agent(harness):
    client, store, _, create = harness
    assert client.get("/v1/jarvis").json()["session_id"] is None
    sid = bootstrap(client)
    assert bootstrap(client) == sid
    assert create.call_args.args[1]["agent_id"] == "jarvis-agent"
    assert (
        client.post("/v1/jarvis", json={"host_id": "other", "workspace": "/else"}).status_code
        == 409
    )
    assert store.get("alice")["session_id"] == sid


def test_invalid_bootstrap_does_not_reserve_permanent_binding(harness):
    client, store, _, _ = harness
    assert (
        client.post("/v1/jarvis", json={"host_id": "invalid", "workspace": "/bad"}).status_code
        == 422
    )
    assert store.get("alice") is None
    assert bootstrap(client)


def test_owner_boundary_memory_and_empty_foreign_profile(harness):
    client, _, _, _ = harness
    sid = bootstrap(client)
    path = f"/v1/jarvis/{sid}/manage"
    assert (
        client.post(
            path,
            headers={"user": "bob"},
            json={"action": "remember", "payload": {"text": "secret"}},
        ).status_code
        == 404
    )
    response = client.post(path, json={"action": "remember", "payload": {"text": "preference"}})
    assert response.json()["memory"][0]["text"] == "preference"
    assert client.get("/v1/jarvis", headers={"user": "bob"}).json()["memory"] == []


def test_projects_are_independent_and_acl_filtered(harness):
    client, store, conversations, create = harness
    sid = bootstrap(client)
    response = client.post(
        f"/v1/jarvis/{sid}/projects",
        json={"title": "Test", "message": "Build", "workspace": "/project"},
    )
    assert response.status_code == 200, response.text
    project = response.json()["session_id"]
    assert create.call_args.args[1]["agent_id"] == "omni-agent"
    assert not create.call_args.args[1].get("parent_conversation_id")
    assert store.is_managed_project(project)
    manager = store.get("alice")["projects"][0]["jarvis_session_id"]
    assert manager != sid
    assert store.is_jarvis_session(manager)
    assert create.call_args_list[-2].args[1]["agent_id"] == "jarvis-agent"
    assert "initial_items" not in create.call_args_list[-2].args[1]
    conversations["forbidden"] = SimpleNamespace(id="forbidden", parent_conversation_id=None)
    store.track(
        "alice",
        {"session_id": "forbidden", "title": "Hidden", "workspace": "/secret", "host_id": None},
    )
    store.enqueue("alice", "forbidden", "x", "failed", "Secret")
    result = client.get("/v1/jarvis").json()
    assert all(p["session_id"] != "forbidden" for p in result["projects"])
    assert result["events"] == []
    assert (
        client.post(
            f"/v1/jarvis/{sid}/manage",
            json={"action": "track", "payload": {"session_id": "forbidden"}},
        ).status_code
        == 404
    )


def test_identical_project_request_reuses_trusted_reservation(harness):
    client, store, _, _ = harness
    sid = bootstrap(client)
    body = {"title": "Test", "message": "Build", "workspace": "/project"}
    first = client.post(f"/v1/jarvis/{sid}/projects", json=body)
    second = client.post(f"/v1/jarvis/{sid}/projects", json=body)
    assert first.json()["session_id"] == second.json()["session_id"]
    assert len(store.get("alice")["projects"]) == 1


def test_send_requires_current_tracked_project_and_edit_acl(harness):
    client, store, conversations, create = harness
    sid = bootstrap(client)
    path = f"/v1/jarvis/{sid}/manage"
    body = {"action": "send", "payload": {"session_id": "project", "message": "Continue"}}
    assert client.post(path, json=body).status_code == 404
    create.send_message.assert_not_awaited()
    conversations["project"] = SimpleNamespace(id="project", parent_conversation_id=None)
    store.track(
        "alice", {"session_id": "project", "title": "Test", "workspace": "/p", "host_id": None}
    )
    assert client.post(path, json=body).json()["outcome"] == "delivered"
    create.send_message.assert_awaited_once()
    result = client.post(
        path, json={"action": "read_project", "payload": {"session_id": "project"}}
    )
    assert result.json()["project"]["session_id"] == "project"


def discussion(client, request_id="one", **changes):
    return client.post(
        "/v1/jarvis/discussions",
        json={
            "request_id": request_id,
            "title": request_id,
            "host_id": "host",
            "workspace": "/test",
            **changes,
        },
    )


def test_discussions_are_idempotent_without_dispatch_and_isolate_memory(harness):
    client, store, _, create = harness
    global_id = bootstrap(client)
    first = discussion(client)
    assert first.status_code == 200, first.text
    a = first.json()["session_id"]
    b = discussion(client, "two").json()["session_id"]
    assert a != b != global_id
    assert discussion(client).json()["session_id"] == a
    assert discussion(client, workspace="/other").status_code == 409
    assert "initial_items" not in create.call_args.args[1]
    assert store.is_jarvis_session(a)
    assert not store.is_managed_project(a)
    response = client.post(
        f"/v1/jarvis/{a}/manage",
        json={
            "action": "remember",
            "payload": {"text": "only A"},
        },
    )
    assert response.json()["memory"][0]["text"] == "only A"
    for sid in (b, global_id):
        assert client.get("/v1/jarvis", params={"session_id": sid}).json()["memory"] == []
    assert (
        client.get("/v1/jarvis", params={"session_id": a}, headers={"user": "bob"}).status_code
        == 404
    )
    result = client.get("/v1/jarvis", params={"session_id": a}).json()
    assert result["scope"] == "project"
    assert result["global_session_id"] == global_id
    assert result["projects"] == []


def test_discussion_council_and_events_cannot_cross_project_boundary(harness):
    client, store, _, create = harness
    bootstrap(client)
    a = discussion(client).json()["session_id"]
    b = discussion(client, "two").json()["session_id"]
    body = {"title": "Build", "message": "Implement", "workspace": "/test"}
    first = client.post(f"/v1/jarvis/{a}/projects", json=body)
    assert first.status_code == 200, first.text
    council = first.json()["session_id"]
    assert client.post(f"/v1/jarvis/{a}/projects", json=body).json()["session_id"] == council
    assert (
        client.post(f"/v1/jarvis/{a}/projects", json={**body, "message": "Different"}).status_code
        == 409
    )
    assert store.is_managed_project(council)
    event = store.enqueue("alice", council, "failed", "failure", "Only A")
    assert client.get("/v1/jarvis", params={"session_id": a}).json()["events"][0]["id"] == event
    assert client.get("/v1/jarvis", params={"session_id": b}).json()["events"] == []
    for action in ("send", "read_project", "track", "untrack", "acknowledge"):
        response = client.post(
            f"/v1/jarvis/{b}/manage",
            json={
                "action": action,
                "payload": {"session_id": council, "message": "bad", "event_id": event},
            },
        )
        assert response.status_code in (403, 404), (action, response.text)
    client.post(f"/v1/jarvis/{a}/manage", json={"action": "pause"})
    assert client.get("/v1/jarvis").json()["paused"] is False
    assert client.get("/v1/jarvis", params={"session_id": b}).json()["paused"] is False
    create.send_message.assert_not_awaited()


def test_discussion_validation_and_partial_council_keep_recoverable_portfolio(harness):
    client, store, conversations, _ = harness
    bootstrap(client)
    assert discussion(client, host_id="invalid").status_code == 422
    assert store.get("alice").get("discussions", {}) == {}
    a = discussion(client).json()["session_id"]
    body = {"title": "Test", "message": "Build", "workspace": "/test"}
    council = client.post(f"/v1/jarvis/{a}/projects", json=body).json()["session_id"]
    del conversations[council]  # the independently reserved council is unavailable
    project = client.get("/v1/jarvis").json()["projects"][0]
    assert project["jarvis_session_id"] == a
    assert project["phase"] == "unavailable"
    assert project["council_session_id"] is None
    # The blank discussion remains addressable and its durable council ID is reused.
    assert client.get("/v1/jarvis", params={"session_id": a}).status_code == 200
    assert client.post(f"/v1/jarvis/{a}/projects", json=body).json()["session_id"] == council


def test_legacy_project_creation_replay_keeps_original_manager_and_id(harness):
    client, store, _, create = harness
    sid = bootstrap(client)
    body = {"title": "Legacy", "message": "Build", "workspace": "/test"}
    council = client.post(f"/v1/jarvis/{sid}/projects", json=body).json()["session_id"]

    def legacy(state):
        state.pop("discussions")
        state["projects"][0].pop("jarvis_session_id")
        state["projects"][0].pop("council_session_id")

    store.mutate("alice", legacy)
    create.reset_mock()
    assert client.post(f"/v1/jarvis/{sid}/projects", json=body).json()["session_id"] == council
    create.assert_awaited_once()
    assert store.managers(store.get("alice"))[0]["projects"][0]["session_id"] == council


def test_post_reservation_validation_is_recoverable_conflict(harness):
    client, store, _, create = harness
    bootstrap(client)
    create.side_effect = HTTPException(422, "Changed validation")
    assert discussion(client).status_code == 409
    reserved = store.get("alice")["discussions"]
    assert len(reserved) == 1
    assert next(iter(reserved.values()))["active"] is False


def test_reserved_discussion_retry_preflight_failure_never_claims_no_creation(harness):
    client, store, _, create = harness
    bootstrap(client)
    first = discussion(client).json()["session_id"]
    create.preflight.side_effect = HTTPException(422, "Host changed after response was lost")
    retry = discussion(client)
    assert retry.status_code == 409, retry.text
    assert list(store.get("alice")["discussions"]) == [first]
    # Identity conflicts precede environment validation too.
    assert discussion(client, workspace="/changed").status_code == 409


@pytest.mark.asyncio
async def test_concurrent_discussion_validation_serializes_against_reservation(harness):
    import asyncio

    from httpx import ASGITransport, AsyncClient

    client, store, _, create = harness
    bootstrap(client)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def changing_preflight(_request, _payload):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()
        else:
            raise HTTPException(422, "Host unavailable")

    create.preflight.side_effect = changing_preflight
    body = {"request_id": "race", "title": "Race", "host_id": "host", "workspace": "/test"}
    async with AsyncClient(
        transport=ASGITransport(app=client.app), base_url="http://test"
    ) as http:
        first = asyncio.create_task(http.post("/v1/jarvis/discussions", json=body))
        await entered.wait()
        second = asyncio.create_task(http.post("/v1/jarvis/discussions", json=body))
        await asyncio.sleep(0)
        release.set()
        responses = await asyncio.gather(first, second)
    assert [r.status_code for r in responses] == [200, 409]
    assert len(store.get("alice")["discussions"]) == 1
