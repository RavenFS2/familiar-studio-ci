"""Tests for the ``stop_session`` / ``interrupt`` branches of
``POST /v1/sessions/{id}/events`` (FS-SESSION-STOP-02).

Live-proven defects (2026-08-26, session 2088de91):

- ``stop_session`` returned HTTP 503 straight from the runner-relay
  helper and, because the handler re-raised BEFORE the host-runner
  teardown block, never attempted the host-level stop that could still
  have landed — the session kept executing.
- ``interrupt`` returned 202 ``{"queued": false}`` with no delivery
  signal at all, so a completely failed forward was indistinguishable
  from a delivered one.

These tests drive the real route mounted on a minimal app (real
file-backed stores, header auth), monkeypatching only the two relay
helpers at the ``routes_events`` module seam — the exact boundary the
route calls — to simulate an unreachable runner and a reachable /
unreachable host.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

import omnigent.server.routes.sessions.routes_events as routes_events_module
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.routes.sessions import create_sessions_router
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore

ALICE = "alice@example.com"

_AGENT_ID = "0a7b7cb7ac30abf4debfaa578d052ec7"
# hosts.id is a 32-char hex uuid column; a readable prefix keeps failures
# diagnosable while satisfying the codec.
_HOST_ID = "aaaa0000aaaa0000aaaa0000aaaa0001"


@pytest.mark.parametrize("relay_ok", [True, False])
def test_emergency_stop_terminates_dedicated_host_runner(app, stores, monkeypatch, relay_ok):
    """A relay 204 (or failure) must not leave the host process executing."""
    from omnigent.server.routes._sessions import helpers

    sid = _seed_session(stores, host_id=_HOST_ID, runner_id="emergency_runner")
    calls: list[tuple[str, ...]] = []

    async def relay(session_id, router):
        calls.append(("relay", session_id))
        if not relay_ok:
            raise OmnigentError("unreachable", code=ErrorCode.RUNNER_UNAVAILABLE)
        return True

    async def teardown(session_id, host_id, runner_id, registry):
        calls.append(("host", session_id, host_id, runner_id))
        return True

    monkeypatch.setattr(helpers, "_stop_session_via_runner", relay)
    monkeypatch.setattr(helpers, "_stop_session_host_runner", teardown)
    response = TestClient(app).post(
        f"/v1/sessions/{sid}/emergency-stop",
        json={"scope": "session"},
        headers={"X-Forwarded-Email": ALICE},
    )
    assert response.status_code == 200, response.text
    assert calls == [("relay", sid), ("host", sid, _HOST_ID, "emergency_runner")]
    assert response.json()["stopped_session_ids"] == [sid]
    assert response.json()["incomplete"] is False


def test_emergency_stop_host_failure_is_retryable_despite_relay_204(app, stores, monkeypatch):
    from omnigent.server.routes._sessions import helpers

    sid = _seed_session(stores, host_id=_HOST_ID, runner_id="emergency_runner")

    async def relay(*args):
        return True

    async def teardown(*args):
        return False

    monkeypatch.setattr(helpers, "_stop_session_via_runner", relay)
    monkeypatch.setattr(helpers, "_stop_session_host_runner", teardown)
    response = TestClient(app).post(
        f"/v1/sessions/{sid}/emergency-stop",
        headers={"X-Forwarded-Email": ALICE},
    )
    assert response.status_code == 200, response.text
    assert response.json()["failed_session_ids"] == [sid]
    assert response.json()["incomplete"] is True
    from omnigent.server.emergency_stop import EMERGENCY_STOP_LABEL

    assert stores[0].get_conversation(sid).labels[EMERGENCY_STOP_LABEL].startswith("retry:")


def test_emergency_stop_never_kills_another_session_on_shared_runner(app, stores, monkeypatch):
    from omnigent.server.routes._sessions import helpers

    sid = _seed_session(stores, host_id=_HOST_ID, runner_id="shared_runner")
    sibling = _seed_session(stores, host_id=_HOST_ID, runner_id="shared_runner")

    async def relay(*args):
        return True

    async def teardown(*args):
        pytest.fail("scope=session must not kill a shared process")

    monkeypatch.setattr(helpers, "_stop_session_via_runner", relay)
    monkeypatch.setattr(helpers, "_stop_session_host_runner", teardown)
    response = TestClient(app).post(
        f"/v1/sessions/{sid}/emergency-stop",
        json={"scope": "session"},
        headers={"X-Forwarded-Email": ALICE},
    )
    assert response.status_code == 200, response.text
    assert response.json()["planned_session_ids"] == [sid]
    from omnigent.server.emergency_stop import EMERGENCY_STOP_LABEL

    assert EMERGENCY_STOP_LABEL not in stores[0].get_conversation(sibling).labels


@pytest.mark.parametrize("active", [False, True, None])
@pytest.mark.parametrize("binding", ["shared", None])
def test_stop_requires_execution_confirmation(app, stores, monkeypatch, active, binding):
    from omnigent.server.routes._sessions import helpers

    sid = _seed_session(stores, host_id=_HOST_ID if binding else None, runner_id=binding)
    other = _seed_session(stores, host_id=_HOST_ID, runner_id="shared")
    task_id = _running_task(app, sid)
    neighbor_task = _running_task(app, other)
    requests = []

    def handler(request):
        requests.append(request.url.path)
        return httpx.Response(
            200, json={"active": active, "os_shells_drained": True, "os_admission_stopped": True}
        )

    async def relay(*args):
        return True

    local_runner = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://runner"
    )

    async def get_client(*args):
        return local_runner if binding else None

    monkeypatch.setattr(helpers, "_stop_session_via_runner", relay)
    monkeypatch.setattr(helpers, "_get_runner_client", get_client)
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: local_runner)
    response = TestClient(app).post(
        f"/v1/sessions/{sid}/emergency-stop",
        json={"scope": "session"},
        headers={"X-Forwarded-Email": ALICE},
    )
    assert response.status_code == 200, response.text
    assert requests == [f"/v1/sessions/{sid}/execution-status"]
    assert response.json()["incomplete"] is (active is not False)
    assert app.state.task_store.get(task_id).state == (
        "abandoned" if active is False else "running"
    )
    assert app.state.task_store.get(neighbor_task).state == "running"


@pytest.mark.parametrize("verdict", ["dead", "unknown", "alive", None])
def test_repeated_stop_uses_authoritative_host_death(app, stores, monkeypatch, verdict):
    import asyncio
    from types import SimpleNamespace

    from omnigent.server.emergency_stop_execution import stop_emergency_session
    from omnigent.server.routes._sessions import helpers

    sid = _seed_session(stores, host_id=_HOST_ID, runner_id="old_runner")
    connection = object()
    registry: Any = SimpleNamespace(get=lambda host: connection)

    async def relay(*args):
        raise OmnigentError("runner offline", code=ErrorCode.RUNNER_UNAVAILABLE)

    async def teardown(*args):
        return False

    async def query(*args):
        return verdict

    async def offline_client(*args):
        return None

    monkeypatch.setattr(helpers, "_stop_session_via_runner", relay)
    monkeypatch.setattr(helpers, "_stop_session_host_runner", teardown)
    monkeypatch.setattr(helpers, "_query_host_runner_status", query)
    monkeypatch.setattr(helpers, "_get_runner_client", offline_client)
    # A dead runner PID says nothing about its orphaned shell commands.
    with pytest.raises(OmnigentError):
        asyncio.run(stop_emergency_session(sid, stores[0], None, registry))


@pytest.mark.parametrize("legacy_latch", [False, True])
def test_emergency_host_stop_without_cleanup_proof_is_incomplete(
    app, stores, monkeypatch, legacy_latch
):
    from omnigent.server.routes._sessions import helpers

    sid = _seed_session(stores, host_id=_HOST_ID, runner_id="no_cleanup_runner")
    if legacy_latch:
        stores[0].compare_and_set_label(
            sid, "omnigent.emergency_stop", {None}, f"stopped:{sid}:legacy"
        )
    calls = []

    async def relay(*args):
        return True

    async def teardown(*args):
        calls.append("contained")
        return True

    async def unavailable(*args):
        return None

    monkeypatch.setattr(helpers, "_stop_session_via_runner", relay)
    monkeypatch.setattr(helpers, "_stop_session_host_runner", teardown)
    monkeypatch.setattr(helpers, "_get_runner_client", unavailable)
    # The unrelated global client must not prove a bound runner stopped.
    response = TestClient(app).post(
        f"/v1/sessions/{sid}/emergency-stop",
        headers={"X-Forwarded-Email": ALICE},
    )
    assert calls == ["contained"]
    assert response.json()["incomplete"] is True


def test_cleanup_receipt_survives_host_ack_loss_but_not_restart(app, stores, monkeypatch):
    from omnigent.server.routes._sessions import helpers

    sid = _seed_session(stores, host_id=_HOST_ID, runner_id="receipt_runner")
    online = True
    host_stopped = False

    async def relay(*args):
        if not online:
            raise OmnigentError("offline", code=ErrorCode.RUNNER_UNAVAILABLE)
        return True

    async def teardown(*args):
        return host_stopped

    local_runner = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"active": False, "os_shells_drained": True, "os_admission_stopped": True},
            )
        ),
        base_url="http://captured-runner",
    )

    async def client(*args):
        return local_runner if online else None

    monkeypatch.setattr(helpers, "_stop_session_via_runner", relay)
    monkeypatch.setattr(helpers, "_stop_session_host_runner", teardown)
    monkeypatch.setattr(helpers, "_get_runner_client", client)
    http = TestClient(app)
    url = f"/v1/sessions/{sid}/emergency-stop"
    headers = {"X-Forwarded-Email": ALICE}
    assert http.post(url, headers=headers).json()["incomplete"] is True
    online = False
    host_stopped = True
    assert http.post(url, headers=headers).json()["incomplete"] is False
    # A repeated completed stop retains the same uninterrupted authority.
    assert http.post(url, headers=headers).json()["incomplete"] is False
    restarted = http.post(
        f"/v1/sessions/{sid}/emergency-restart", json={"confirmed": True}, headers=headers
    )
    assert restarted.status_code == 200, restarted.text
    assert http.post(url, headers=headers).json()["incomplete"] is True


@pytest.mark.parametrize("admission_stopped", [None, False, True])
def test_failed_stop_relay_requires_fenced_cleanup_proof(
    app, stores, monkeypatch, admission_stopped
):
    from omnigent.server.routes._sessions import helpers

    sid = _seed_session(stores, host_id=_HOST_ID, runner_id="admission_runner")
    payload = {"active": False, "os_shells_drained": True}
    if admission_stopped is not None:
        payload["os_admission_stopped"] = admission_stopped
    runner = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)),
        base_url="http://captured-runner",
    )

    async def relay(*args):
        raise OmnigentError("relay failed", code=ErrorCode.RUNNER_UNAVAILABLE)

    async def teardown(*args):
        return True

    async def captured_client(*args):
        return runner

    monkeypatch.setattr(helpers, "_stop_session_via_runner", relay)
    monkeypatch.setattr(helpers, "_stop_session_host_runner", teardown)
    monkeypatch.setattr(helpers, "_get_runner_client", captured_client)
    response = TestClient(app).post(
        f"/v1/sessions/{sid}/emergency-stop", headers={"X-Forwarded-Email": ALICE}
    )
    assert response.json()["incomplete"] is (admission_stopped is not True)


@pytest.mark.asyncio
@pytest.mark.parametrize("shells_drained", [None, False, True])
async def test_execution_proof_requires_explicit_shell_cleanup(monkeypatch, shells_drained):
    from omnigent.server.emergency_stop_execution import _session_execution_stopped
    from omnigent.server.routes._sessions import helpers

    payload = {"active": False, "os_admission_stopped": True}
    if shells_drained is not None:
        payload["os_shells_drained"] = shells_drained
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    async with httpx.AsyncClient(transport=transport, base_url="http://captured") as client:

        async def captured_client(*args):
            return client

        monkeypatch.setattr(helpers, "_get_runner_client", captured_client)
        assert await _session_execution_stopped(
            "session", None, expected_runner_id="captured"
        ) is (shells_drained is True)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["server_restart", "binding", "generation", "valid_retry"])
async def test_cleanup_receipt_cannot_cross_authority_boundaries(stores, monkeypatch, change):
    from types import SimpleNamespace

    from omnigent.server.emergency_stop import EmergencyStopService
    from omnigent.server.emergency_stop_execution import stop_emergency_session
    from omnigent.server.routes._sessions import helpers

    monkeypatch.setattr("omnigent.runner.binding_fence._states", {})
    sid = _seed_session(stores, host_id=_HOST_ID, runner_id="old_binding")
    online = True

    async def relay(*args):
        return online

    async def teardown(*args):
        return False

    async def host_status(*args):
        return "alive" if online else "dead"

    connection = object()
    registry: Any = SimpleNamespace(get=lambda host: connection)

    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200, json={"active": False, "os_shells_drained": True, "os_admission_stopped": True}
        )
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as local:

        async def get_client(*args):
            return local if online else None

        async def stop(session_id):
            await stop_emergency_session(session_id, stores[0], None, registry)

        monkeypatch.setattr(helpers, "_stop_session_via_runner", relay)
        monkeypatch.setattr(helpers, "_stop_session_host_runner", teardown)
        monkeypatch.setattr(helpers, "_get_runner_client", get_client)
        monkeypatch.setattr(helpers, "_query_host_runner_status", host_status)
        service = EmergencyStopService(stores[0], stop_session=stop)
        assert (await service.stop(sid, scope="session")).incomplete is True
        online = False
        if change == "server_restart":
            service = EmergencyStopService(stores[0], stop_session=stop)
        elif change == "binding":
            stores[0].replace_runner_id(sid, "new_binding")
        elif change == "generation":
            old = stores[0].get_conversation(sid).labels["omnigent.emergency_stop"]
            stores[0].compare_and_set_label(
                sid, "omnigent.emergency_stop", {old}, f"retry:{sid}:another-generation"
            )
        assert (await service.stop(sid, scope="session")).incomplete is (
            change not in {"valid_retry", "server_restart"}
        )


@pytest.fixture
def stores(
    db_uri: str,
) -> tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore]:
    """Real file-backed stores, mirroring the WS-updates test setup."""
    return (
        SqlAlchemyConversationStore(db_uri),
        SqlAlchemyAgentStore(db_uri),
        SqlAlchemyPermissionStore(db_uri),
    )


@pytest.fixture
def app(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> FastAPI:
    """Minimal app mounting the sessions router with header auth plus the
    production ``OmnigentError`` → JSON mapping, so a raised
    ``RUNNER_UNAVAILABLE`` surfaces as the same 503 the real server
    returns instead of an unhandled exception."""
    conversation_store, agent_store, permission_store = stores
    monkeypatch.setattr("omnigent.runner.binding_fence._states", {})
    app = FastAPI()
    app.state.task_store = SqlAlchemyTaskStore(db_uri)

    # The local test runner confirms cessation separately from accepting stop.
    def execution_status(request):
        assert request.url.path.endswith("/execution-status")
        return httpx.Response(
            200, json={"active": False, "os_shells_drained": True, "os_admission_stopped": True}
        )

    local_runner = httpx.AsyncClient(
        transport=httpx.MockTransport(execution_status), base_url="http://runner"
    )

    async def captured_client(*args):
        return local_runner

    from omnigent.server.routes._sessions import helpers

    monkeypatch.setattr(helpers, "_get_runner_client", captured_client)
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: local_runner)
    app.include_router(
        create_sessions_router(
            conversation_store=conversation_store,
            agent_store=agent_store,
            auth_provider=UnifiedAuthProvider(source="header"),
            permission_store=permission_store,
            task_store=app.state.task_store,
        ),
        prefix="/v1",
    )

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(request: Request, exc: OmnigentError) -> JSONResponse:
        """Mirror ``create_app``'s handler: code + message at ``http_status``."""
        del request
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    return app


def test_emergency_host_stop_fences_new_attachment_through_uncertain_retry(
    app, stores, monkeypatch
):
    from omnigent.runner.binding_fence import RunnerBindingFenced
    from omnigent.server.routes._sessions import helpers

    sid = _seed_session(stores, host_id=_HOST_ID, runner_id="fenced_runner")
    neighbor = _seed_session(stores)
    outcome = {"stopped": False}

    async def relay(*args):
        return True

    async def teardown(*args):
        # The actual store mutation races the network await in the real callback.
        with pytest.raises(RunnerBindingFenced):
            stores[0].replace_runner_id(neighbor, "fenced_runner")
        return outcome["stopped"]

    monkeypatch.setattr(helpers, "_stop_session_via_runner", relay)
    monkeypatch.setattr(helpers, "_stop_session_host_runner", teardown)
    client = TestClient(app)
    first = client.post(f"/v1/sessions/{sid}/emergency-stop", headers={"X-Forwarded-Email": ALICE})
    assert first.json()["incomplete"] is True
    with pytest.raises(RunnerBindingFenced):
        stores[0].replace_runner_id(neighbor, "fenced_runner")
    outcome["stopped"] = True
    second = client.post(
        f"/v1/sessions/{sid}/emergency-stop", headers={"X-Forwarded-Email": ALICE}
    )
    assert second.json()["incomplete"] is False
    assert stores[0].get_conversation(neighbor).runner_id is None
    stores[0].replace_runner_id(neighbor, "fenced_runner")


def _running_task(app, sid):
    store = app.state.task_store
    task = store.create(
        goal="Stop regression",
        conversation_id=sid,
        acceptance_kind="command",
        acceptance_spec={"command": "true", "expected_exit_code": 0},
    )
    store.transition(task.id, "ready")
    store.transition(task.id, "running")
    return task.id


@pytest.mark.parametrize("host_stopped", [True, False])
def test_emergency_route_reconciles_only_confirmed_session_and_late_task(
    app, stores, monkeypatch, host_stopped
):
    from omnigent.server.routes._sessions import helpers

    sid = _seed_session(stores, host_id=_HOST_ID, runner_id="stopped_runner")
    neighbor = _seed_session(stores, host_id=_HOST_ID, runner_id="neighbor_runner")
    task_id = _running_task(app, sid)
    neighbor_task = _running_task(app, neighbor)
    late = []

    async def relay(*args):
        late.append(_running_task(app, sid))
        return True

    async def teardown(*args):
        return host_stopped

    monkeypatch.setattr(helpers, "_stop_session_via_runner", relay)
    monkeypatch.setattr(helpers, "_stop_session_host_runner", teardown)
    response = TestClient(app).post(
        f"/v1/sessions/{sid}/emergency-stop",
        headers={"X-Forwarded-Email": ALICE},
    )
    assert response.status_code == 200, response.text
    assert response.json()["incomplete"] is not host_stopped
    for tid in [task_id, *late]:
        task = app.state.task_store.get(tid)
        assert task.state == ("abandoned" if host_stopped else "running")
        if host_stopped:
            assert task.terminal_reason == "emergency_stop"
    assert app.state.task_store.get(neighbor_task).state == "running"


def test_emergency_route_store_failure_remains_retryable(app, stores, monkeypatch):
    from omnigent.server.routes._sessions import helpers

    sid = _seed_session(stores)
    task_id = _running_task(app, sid)
    original = app.state.task_store.abandon_running_tasks_for_session

    def unavailable(*args, **kwargs):
        raise RuntimeError("storage unavailable")

    async def relay(*args):
        return True

    monkeypatch.setattr(helpers, "_stop_session_via_runner", relay)
    monkeypatch.setattr(app.state.task_store, "abandon_running_tasks_for_session", unavailable)
    client = TestClient(app)
    first = client.post(f"/v1/sessions/{sid}/emergency-stop", headers={"X-Forwarded-Email": ALICE})
    assert first.json()["incomplete"] is True
    assert app.state.task_store.get(task_id).state == "running"
    monkeypatch.setattr(app.state.task_store, "abandon_running_tasks_for_session", original)
    second = client.post(
        f"/v1/sessions/{sid}/emergency-stop", headers={"X-Forwarded-Email": ALICE}
    )
    assert second.json()["incomplete"] is False
    assert app.state.task_store.get(task_id).state == "abandoned"


@pytest.mark.parametrize("body", [{"dry_run": True}, {"scope": "turn"}])
def test_emergency_preview_and_turn_preserve_durable_task(app, stores, monkeypatch, body):
    from omnigent.server.routes._sessions import helpers

    sid = _seed_session(stores)
    task_id = _running_task(app, sid)

    async def no_client(*args):
        return None

    monkeypatch.setattr(helpers, "_get_runner_client", no_client)
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: None)
    response = TestClient(app).post(
        f"/v1/sessions/{sid}/emergency-stop",
        json=body,
        headers={"X-Forwarded-Email": ALICE},
    )
    assert response.status_code == 200, response.text
    assert app.state.task_store.get(task_id).state == "running"


def _seed_session(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
    *,
    host_id: str | None = None,
    runner_id: str | None = None,
) -> str:
    """Create an ALICE-owned session, optionally bound to a host/runner."""
    conversation_store, agent_store, permission_store = stores
    if agent_store.get(_AGENT_ID) is None:
        agent_store.create(
            agent_id=_AGENT_ID,
            name="stop-test-agent",
            bundle_location=f"{_AGENT_ID}/bundle",
        )
    conv = conversation_store.create_conversation(
        title="stop target",
        agent_id=_AGENT_ID,
        host_id=host_id,
        # The metadata table enforces workspace-required-for-host.
        workspace="/work/stop-test" if host_id is not None else None,
    )
    if runner_id is not None:
        assert conversation_store.set_runner_id(conv.id, runner_id) is True
    permission_store.ensure_user(ALICE)
    permission_store.grant(ALICE, conv.id, LEVEL_OWNER)
    return conv.id


@pytest.fixture
def runner_path_raises(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Make the runner-relay stop helper raise the live-incident 503.

    Patched at the ``routes_events`` module seam — the name the route
    resolves at call time. Returns the list of session ids it was
    called with, so tests can assert the relay path WAS attempted."""
    calls: list[str] = []

    async def _raise(session_id: str, runner_router: object) -> bool:
        del runner_router
        calls.append(session_id)
        raise OmnigentError(
            "Runner did not accept stop_session",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )

    monkeypatch.setattr(routes_events_module, "_stop_session_via_runner", _raise)
    return calls


@pytest.fixture
def host_teardown(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """Record host-teardown attempts and control their outcome.

    ``state["result"]`` is what the patched ``_stop_session_host_runner``
    returns; ``state["calls"]`` collects ``(session_id, host_id,
    runner_id)`` tuples."""
    state: dict[str, object] = {"result": True, "calls": []}

    async def _teardown(
        session_id: str,
        host_id: str,
        runner_id: str,
        host_registry: object,
    ) -> bool:
        del host_registry
        state["calls"].append((session_id, host_id, runner_id))  # type: ignore[attr-defined]
        return bool(state["result"])

    monkeypatch.setattr(routes_events_module, "_stop_session_host_runner", _teardown)
    return state


# ── stop_session: runner path fails, host teardown must still run ────


def test_stop_falls_back_to_host_teardown_when_runner_path_raises(
    app: FastAPI,
    stores,
    runner_path_raises: list[str],
    host_teardown: dict[str, object],
) -> None:
    """An unreachable/broken runner relay must NOT abort the stop: the
    host-runner teardown can still land it. Live incident: the handler
    re-raised the 503 before ever reaching the teardown block, so a
    dead-pane session could not be stopped from the UI at all."""
    sid = _seed_session(stores, host_id=_HOST_ID, runner_id="rnr_bound")

    resp = TestClient(app).post(
        f"/v1/sessions/{sid}/events",
        json={"type": "stop_session", "data": {}},
        headers={"X-Forwarded-Email": ALICE},
    )

    # The relay path was attempted first (contract: runner stop remains
    # the primary path)...
    assert runner_path_raises == [sid]
    # ...and its failure fell through to the host teardown instead of
    # aborting the request.
    assert host_teardown["calls"] == [(sid, _HOST_ID, "rnr_bound")]
    # The stop landed via the host, so the request succeeds and reports
    # honest delivery.
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["queued"] is False
    assert body["delivered"] is True


def test_stop_returns_503_when_both_paths_fail(
    app: FastAPI,
    stores,
    runner_path_raises: list[str],
    host_teardown: dict[str, object],
) -> None:
    """When the host teardown ALSO fails, the original 503 must surface
    — a stop that landed nowhere must never read as success — and the
    interrupt fence must be lifted so the still-running turn's output
    is not dropped forever."""
    host_teardown["result"] = False
    sid = _seed_session(stores, host_id=_HOST_ID, runner_id="rnr_bound")

    resp = TestClient(app).post(
        f"/v1/sessions/{sid}/events",
        json={"type": "stop_session", "data": {}},
        headers={"X-Forwarded-Email": ALICE},
    )

    assert host_teardown["calls"] == [(sid, _HOST_ID, "rnr_bound")]
    assert resp.status_code == 503, resp.text
    assert resp.json()["error"]["code"] == "runner_unavailable"
    # Failed stop ⇒ the turn keeps running ⇒ fence must not linger.
    assert sid not in routes_events_module._interrupt_fenced_sessions


def test_stop_returns_503_when_runner_raises_and_no_host_binding(
    app: FastAPI,
    stores,
    runner_path_raises: list[str],
    host_teardown: dict[str, object],
) -> None:
    """Without a host/runner binding there is no fallback to try: the
    503 surfaces unchanged (pinned pre-existing behavior) and the host
    teardown is never invoked."""
    sid = _seed_session(stores)

    resp = TestClient(app).post(
        f"/v1/sessions/{sid}/events",
        json={"type": "stop_session", "data": {}},
        headers={"X-Forwarded-Email": ALICE},
    )

    assert resp.status_code == 503, resp.text
    assert host_teardown["calls"] == []
    assert sid not in routes_events_module._interrupt_fenced_sessions


def test_stop_reports_delivery_when_runner_path_succeeds(
    app: FastAPI,
    stores,
    monkeypatch: pytest.MonkeyPatch,
    host_teardown: dict[str, object],
) -> None:
    """Happy path control: a delivered runner stop reports
    ``delivered: true`` and still runs the host teardown for
    host-spawned sessions (pre-existing behavior, now with an honest
    response body)."""

    async def _delivered(session_id: str, runner_router: object) -> bool:
        del session_id, runner_router
        return True

    monkeypatch.setattr(routes_events_module, "_stop_session_via_runner", _delivered)
    sid = _seed_session(stores, host_id=_HOST_ID, runner_id="rnr_bound")

    resp = TestClient(app).post(
        f"/v1/sessions/{sid}/events",
        json={"type": "stop_session", "data": {}},
        headers={"X-Forwarded-Email": ALICE},
    )

    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["queued"] is False
    assert body["delivered"] is True
    assert host_teardown["calls"] == [(sid, _HOST_ID, "rnr_bound")]


# ── interrupt: response must carry an honest delivery signal ─────────


def test_interrupt_reports_delivery_failure(
    app: FastAPI,
    stores,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No runner client resolves ⇒ the interrupt provably went nowhere.
    The live incident returned a bare ``{"queued": false}`` for this
    state — indistinguishable from success. The response must say
    ``delivered: false`` so clients can show the turn was NOT stopped."""

    published: list[str] = []

    async def _no_client(session_id: str, runner_router: object) -> None:
        del session_id, runner_router

    monkeypatch.setattr(routes_events_module, "_get_runner_client", _no_client)
    monkeypatch.setattr(
        routes_events_module,
        "_publish_interrupted",
        lambda session_id, response_id=None: published.append(session_id),
    )
    sid = _seed_session(stores)

    resp = TestClient(app).post(
        f"/v1/sessions/{sid}/events",
        json={"type": "interrupt", "data": {}},
        headers={"X-Forwarded-Email": ALICE},
    )

    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["queued"] is False
    assert body["delivered"] is False
    # Nothing accepted the interrupt, so publishing a cancellation event would
    # make connected clients render a false stopped state while the turn keeps
    # running.
    assert published == []
    # Undelivered interrupt ⇒ fence lifted (pre-existing contract).
    assert sid not in routes_events_module._interrupt_fenced_sessions


def test_interrupt_reports_delivery_success(
    app: FastAPI,
    stores,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 2xx from the runner reads as ``delivered: true`` and keeps the
    interrupt fence in place for the cancelled turn."""

    published: list[tuple[str, str | None]] = []

    class _FakeResponse:
        status_code = 204

    class _FakeClient:
        async def post(self, url: str, json: dict, timeout: float) -> _FakeResponse:
            del url, json, timeout
            # The server may announce cancellation only after the runner has
            # accepted it, never optimistically before this boundary.
            assert published == []
            return _FakeResponse()

    async def _client(session_id: str, runner_router: object) -> _FakeClient:
        del session_id, runner_router
        return _FakeClient()

    monkeypatch.setattr(routes_events_module, "_get_runner_client", _client)
    monkeypatch.setattr(
        routes_events_module,
        "_publish_interrupted",
        lambda session_id, response_id=None: published.append((session_id, response_id)),
    )
    sid = _seed_session(stores)
    routes_events_module._session_active_response_cache[sid] = "resp_1"
    routes_events_module._interrupt_fenced_sessions.discard(sid)

    resp = TestClient(app).post(
        f"/v1/sessions/{sid}/events",
        json={"type": "interrupt", "data": {}},
        headers={"X-Forwarded-Email": ALICE},
    )

    try:
        assert resp.status_code == 202, resp.text
        body = resp.json()
        assert body["queued"] is False
        assert body["delivered"] is True
        assert published == [(sid, "resp_1")]
        assert sid in routes_events_module._interrupt_fenced_sessions
    finally:
        routes_events_module._session_active_response_cache.pop(sid, None)
        routes_events_module._interrupt_fenced_sessions.discard(sid)


def test_interrupt_scopes_delayed_publication_to_response_active_at_request(
    app: FastAPI,
    stores,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delayed runner ACK must not retarget cancellation to a newer turn."""

    published: list[tuple[str, str | None]] = []

    class _FakeResponse:
        status_code = 204

    class _FakeClient:
        async def post(self, url: str, json: dict, timeout: float) -> _FakeResponse:
            del url, json, timeout
            routes_events_module._session_active_response_cache[sid] = "resp_new"
            return _FakeResponse()

    async def _client(session_id: str, runner_router: object) -> _FakeClient:
        del session_id, runner_router
        return _FakeClient()

    monkeypatch.setattr(routes_events_module, "_get_runner_client", _client)
    monkeypatch.setattr(
        routes_events_module,
        "_publish_interrupted",
        lambda session_id, response_id=None: published.append((session_id, response_id)),
    )
    sid = _seed_session(stores)
    routes_events_module._session_active_response_cache[sid] = "resp_old"
    routes_events_module._interrupt_fenced_sessions.discard(sid)

    try:
        resp = TestClient(app).post(
            f"/v1/sessions/{sid}/events",
            json={"type": "interrupt", "data": {}},
            headers={"X-Forwarded-Email": ALICE},
        )

        assert resp.status_code == 202, resp.text
        assert resp.json() == {"queued": False, "delivered": True}
        assert published == [(sid, "resp_old")]
    finally:
        routes_events_module._session_active_response_cache.pop(sid, None)
        routes_events_module._interrupt_fenced_sessions.discard(sid)


def test_interrupt_suppresses_unscoped_publication_when_new_response_appears(
    app: FastAPI,
    stores,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No captured response id means a delayed SSE cannot be routed safely."""

    published: list[tuple[str, str | None]] = []

    class _FakeResponse:
        status_code = 204

    class _FakeClient:
        async def post(self, url: str, json: dict, timeout: float) -> _FakeResponse:
            del url, json, timeout
            routes_events_module._session_active_response_cache[sid] = "resp_new"
            return _FakeResponse()

    async def _client(session_id: str, runner_router: object) -> _FakeClient:
        del session_id, runner_router
        return _FakeClient()

    monkeypatch.setattr(routes_events_module, "_get_runner_client", _client)
    monkeypatch.setattr(
        routes_events_module,
        "_publish_interrupted",
        lambda session_id, response_id=None: published.append((session_id, response_id)),
    )
    sid = _seed_session(stores)
    routes_events_module._session_active_response_cache.pop(sid, None)
    routes_events_module._interrupt_fenced_sessions.discard(sid)

    try:
        resp = TestClient(app).post(
            f"/v1/sessions/{sid}/events",
            json={"type": "interrupt", "data": {}},
            headers={"X-Forwarded-Email": ALICE},
        )

        assert resp.status_code == 202, resp.text
        assert resp.json() == {"queued": False, "delivered": True}
        assert published == []
    finally:
        routes_events_module._session_active_response_cache.pop(sid, None)
        routes_events_module._interrupt_fenced_sessions.discard(sid)
