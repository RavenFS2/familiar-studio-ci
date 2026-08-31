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

ALICE = "alice@example.com"

_AGENT_ID = "0a7b7cb7ac30abf4debfaa578d052ec7"
# hosts.id is a 32-char hex uuid column; a readable prefix keeps failures
# diagnosable while satisfying the codec.
_HOST_ID = "aaaa0000aaaa0000aaaa0000aaaa0001"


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
) -> FastAPI:
    """Minimal app mounting the sessions router with header auth plus the
    production ``OmnigentError`` → JSON mapping, so a raised
    ``RUNNER_UNAVAILABLE`` surfaces as the same 503 the real server
    returns instead of an unhandled exception."""
    conversation_store, agent_store, permission_store = stores
    app = FastAPI()
    app.include_router(
        create_sessions_router(
            conversation_store=conversation_store,
            agent_store=agent_store,
            auth_provider=UnifiedAuthProvider(source="header"),
            permission_store=permission_store,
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
