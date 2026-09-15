"""Authority and lifecycle tests for the durable admission API."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import Barrier
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.server.routes.admissions import create_admissions_router
from omnigent.stores.admission_store import AdmissionStore


@pytest.fixture(autouse=True)
def trusted_spec(monkeypatch):
    spec = SimpleNamespace(
        sub_agents=[
            SimpleNamespace(
                name="worker",
                executor=SimpleNamespace(
                    model="gpt-5",
                    config={"harness": "codex"},
                    type="native",
                    auth=None,
                ),
            )
        ]
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._load_agent_spec_for_session_impl",
        lambda *_: spec,
    )
    return spec


@dataclass
class _Conversation:
    id: str
    parent_conversation_id: str | None = None
    project_id: str | None = None
    runner_id: str | None = "runner-a"
    host_id: str | None = "20000000000000000000000000000001"


class _Conversations:
    def __init__(self) -> None:
        self.rows = {
            "10000000000000000000000000000001": _Conversation(
                "10000000000000000000000000000001",
                project_id="40000000000000000000000000000001",
            ),
            "30000000000000000000000000000001": _Conversation(
                "30000000000000000000000000000001",
                parent_conversation_id="10000000000000000000000000000001",
                project_id="40000000000000000000000000000001",
            ),
            "30000000000000000000000000000002": _Conversation(
                "30000000000000000000000000000002",
                parent_conversation_id="10000000000000000000000000000009",
                project_id="40000000000000000000000000000001",
            ),
        }

    def get_conversation(self, conversation_id: str):
        return self.rows.get(conversation_id)


@dataclass
class _Host:
    max_concurrent_admissions: int | None = 2


class _Hosts:
    def get_host(self, _host_id: str):
        return _Host()


def _app(db_uri: str, **kwargs) -> tuple[TestClient, AdmissionStore]:
    store = AdmissionStore(db_uri)
    app = FastAPI()
    app.include_router(
        create_admissions_router(
            store,
            _Conversations(),
            host_store=_Hosts(),
            agent_store=SimpleNamespace(),
            **kwargs,
        ),
        prefix="/v1",
    )
    return TestClient(app), store


def _body(reservation_id: str, **overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "reservation_id": reservation_id,
        "actor_session_id": "10000000000000000000000000000001",
        "seat_id": "worker:one",
        "agent_name": "worker",
        "provider_family": "openai",
        "provider_account": "subscription:openai",
        "purpose": "implement",
        "workspace": r"C:\repo\feature",
    }
    body.update(overrides)
    return body


def test_acquire_derives_actor_project_runner_host_and_host_limit(db_uri: str) -> None:
    client, store = _app(db_uri)
    reservation_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

    response = client.post("/v1/admissions/reservations", json=_body(reservation_id))

    assert response.status_code == 201
    row = store.get(reservation_id)
    assert row is not None
    assert row.project_id == "40000000000000000000000000000001"
    assert row.runner_id == "runner-a"
    assert row.host_id == "20000000000000000000000000000001"


def test_adaptive_isolation_cannot_escape_the_canonical_global_scope(db_uri, monkeypatch):
    from omnigent.orchestration.adaptive_delivery import packet_paths
    from omnigent.stores.admission_store import canonical_workspace_scope
    from omnigent.stores.project_governance_store import ProjectGovernanceStore

    client, store = _app(db_uri)
    actor = "10000000000000000000000000000001"
    node = {
        "member_id": "writer",
        "state": "launching",
        "reservation_id": "b" * 32,
        "packet": {
            "task_id": "c" * 32,
            "graph_id": "d" * 32,
            "role": "implementer",
            "scope": "src",
            "canonical_workspace": "C:/project",
        },
    }
    monkeypatch.setattr(
        ProjectGovernanceStore,
        "get_for_session",
        lambda *_: {
            "members": [{"id": "writer", "route": "worker"}],
            "work_queue": {"version": 2, "nodes": {"node": node}},
        },
    )
    args = {
        "workspace": packet_paths(node["packet"])["workspace"],
        "seat_id": f"{actor}:worker:project-writer-{'b' * 32}",
    }
    response = client.post("/v1/admissions/reservations", json=_body("a" * 32, **args))
    assert response.status_code == 201
    assert store.get("a" * 32).scope == canonical_workspace_scope("C:/project/src")
    wrong = client.post(
        "/v1/admissions/reservations", json=_body("e" * 32, **{**args, "seat_id": "foreign"})
    )
    assert wrong.status_code == 409
    wrong = client.post(
        "/v1/admissions/reservations", json=_body("f" * 32, **{**args, "workspace": "C:/other"})
    )
    assert wrong.status_code == 409


def test_acquire_returns_stable_conflict_detail(db_uri: str) -> None:
    client, _ = _app(db_uri)
    assert (
        client.post(
            "/v1/admissions/reservations",
            json=_body("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"),
        ).status_code
        == 201
    )

    response = client.post(
        "/v1/admissions/reservations",
        json=_body("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", seat_id="worker:two"),
    )

    assert response.status_code == 409
    assert response.json()["detail"] == {
        "code": "admission_refused",
        "reason_codes": ["SCOPE_HELD_BY_RUNNING_SEAT", "FAMILY_SEAT_LIMIT_REACHED"],
        "blocking_seats": ["worker:one"],
    }


def test_bind_requires_the_reserved_actors_real_direct_child(db_uri: str) -> None:
    client, store = _app(db_uri)
    reservation_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert (
        client.post("/v1/admissions/reservations", json=_body(reservation_id)).status_code == 201
    )

    wrong = client.post(
        f"/v1/admissions/reservations/{reservation_id}/bind",
        json={
            "actor_session_id": "10000000000000000000000000000001",
            "child_session_id": "30000000000000000000000000000002",
        },
    )
    assert wrong.status_code == 403
    assert store.get(reservation_id).status == "pending"

    accepted = client.post(
        f"/v1/admissions/reservations/{reservation_id}/bind",
        json={
            "actor_session_id": "10000000000000000000000000000001",
            "child_session_id": "30000000000000000000000000000001",
        },
    )
    assert accepted.status_code == 200
    assert store.get(reservation_id).status == "bound"


def test_release_is_owner_checked_and_idempotent(db_uri: str) -> None:
    client, store = _app(db_uri)
    reservation_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert (
        client.post("/v1/admissions/reservations", json=_body(reservation_id)).status_code == 201
    )

    denied = client.post(
        f"/v1/admissions/reservations/{reservation_id}/release",
        json={
            "actor_session_id": "10000000000000000000000000000009",
            "reason": "failed",
        },
    )
    assert denied.status_code in (403, 404)

    payload = {
        "actor_session_id": "10000000000000000000000000000001",
        "reason": "launch_failed",
    }
    assert (
        client.post(
            f"/v1/admissions/reservations/{reservation_id}/release", json=payload
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/v1/admissions/reservations/{reservation_id}/release", json=payload
        ).status_code
        == 200
    )
    assert store.get(reservation_id).release_reason == "launch_failed"


def test_terminal_child_identity_releases_bound_reservation_after_runner_restart(
    db_uri: str,
) -> None:
    client, store = _app(db_uri)
    reservation_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert (
        client.post("/v1/admissions/reservations", json=_body(reservation_id)).status_code == 201
    )
    assert (
        client.post(
            f"/v1/admissions/reservations/{reservation_id}/bind",
            json={
                "actor_session_id": "10000000000000000000000000000001",
                "child_session_id": "30000000000000000000000000000001",
            },
        ).status_code
        == 200
    )

    response = client.post(
        "/v1/admissions/children/30000000000000000000000000000001/release",
        json={"reason": "terminal:completed"},
    )

    assert response.status_code == 200
    assert response.json() == {"released": 1}
    assert store.get(reservation_id).release_reason == "terminal:completed"


def test_acquire_rejects_noncanonical_reservation_id(db_uri: str) -> None:
    client, _ = _app(db_uri)
    response = client.post(
        "/v1/admissions/reservations",
        json=_body("not-a-uuid", purpose="review", workspace=None),
    )
    assert response.status_code == 422


@pytest.mark.parametrize("requested", [None, 999])
def test_client_cannot_disable_or_raise_server_ceiling(db_uri: str, requested) -> None:
    first, _ = _app(db_uri)
    second, _ = _app(db_uri)
    assert (
        first.post(
            "/v1/admissions/reservations",
            json=_body(
                "a" * 32,
                purpose="review",
                workspace=None,
                provider_limit=requested,
            ),
        ).status_code
        == 201
    )
    response = second.post(
        "/v1/admissions/reservations",
        json=_body(
            "b" * 32,
            seat_id="worker:two",
            purpose="review",
            workspace=None,
            provider_limit=requested,
        ),
    )
    assert response.status_code == 409
    assert "FAMILY_SEAT_LIMIT_REACHED" in response.json()["detail"]["reason_codes"]


def test_host_without_declared_ceiling_is_bounded(db_uri: str) -> None:
    from omnigent.server.server_config import AdmissionLimitConfig

    app = FastAPI()
    app.include_router(
        create_admissions_router(
            AdmissionStore(db_uri),
            _Conversations(),
            agent_store=SimpleNamespace(),
            limits=AdmissionLimitConfig(default_provider_limit=10),
        ),
        prefix="/v1",
    )
    client = TestClient(app)
    codes = [
        client.post(
            "/v1/admissions/reservations",
            json=_body(
                f"{i:032x}",
                seat_id=f"worker:{i}",
                purpose="review",
                workspace=None,
                provider_account=f"subscription:{i}",
            ),
        ).status_code
        for i in range(5)
    ]
    assert codes == [201, 201, 201, 201, 409]


def test_forged_account_cannot_create_new_budget_bucket(db_uri: str) -> None:
    client, store = _app(db_uri)
    first = client.post(
        "/v1/admissions/reservations", json=_body("a" * 32, purpose="review", workspace=None)
    )
    assert first.status_code == 201
    response = client.post(
        "/v1/admissions/reservations",
        json=_body(
            "b" * 32,
            seat_id="other",
            purpose="review",
            workspace=None,
            provider_account="subscription:forged",
            provider_family="forged",
        ),
    )
    assert response.status_code == 409
    assert store.get("b" * 32) is None


def test_two_clients_race_under_server_ceiling_and_reopen_remembers(db_uri: str) -> None:
    from omnigent.server.server_config import AdmissionLimitConfig

    limits = AdmissionLimitConfig(default_provider_limit=2)
    clients = [_app(db_uri, limits=limits)[0] for _ in range(4)]
    barrier = Barrier(4)

    def acquire(index):
        barrier.wait()
        return clients[index].post(
            "/v1/admissions/reservations",
            json=_body(
                f"{index + 1:032x}",
                seat_id=f"worker:{index}",
                purpose="review",
                workspace=None,
                provider_limit=999,
            ),
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(acquire, range(4)))
    assert sorted(response.status_code for response in responses) == [201, 201, 409, 409]
    assert all(
        response.json()["detail"]["code"] == "admission_refused"
        for response in responses
        if response.status_code == 409
    )
    reopened, _ = _app(db_uri, limits=limits)
    assert (
        reopened.post(
            "/v1/admissions/reservations",
            json=_body(
                "e" * 32,
                seat_id="reopened",
                purpose="review",
                workspace=None,
            ),
        ).status_code
        == 409
    )


def test_missing_spec_cannot_acquire(db_uri: str, monkeypatch) -> None:
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._load_agent_spec_for_session_impl",
        lambda *_: None,
    )
    client, store = _app(db_uri)
    assert client.post("/v1/admissions/reservations", json=_body("a" * 32)).status_code == 409
    assert store.get("a" * 32) is None


def test_project_may_tighten_server_limit(db_uri: str) -> None:
    from omnigent.server.server_config import AdmissionLimitConfig

    client, _ = _app(db_uri, limits=AdmissionLimitConfig(default_provider_limit=4))
    for index, expected in [(1, 201), (2, 409)]:
        assert (
            client.post(
                "/v1/admissions/reservations",
                json=_body(
                    f"{index:032x}",
                    seat_id=str(index),
                    purpose="review",
                    workspace=None,
                    provider_limit=1,
                ),
            ).status_code
            == expected
        )
