"""Chat governance HTTP authorization and real durable store wiring."""

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.server.routes.project_governance import create_project_governance_router
from omnigent.stores.project_governance_store import ProjectGovernanceStore


def conversation(id, **kwargs):
    values = {
        "id": id,
        "parent_conversation_id": None,
        "root_conversation_id": id,
        "agent_id": "agent",
        "project_id": "project",
        "sub_agent_name": None,
        "live_status": "idle",
    }
    return SimpleNamespace(**{**values, **kwargs})


@pytest.fixture
def harness(tmp_path, monkeypatch):
    store = ProjectGovernanceStore(f"sqlite:///{tmp_path / 'routes.db'}")
    conversations = {
        "root": conversation("root"),
        "child": conversation("child", parent_conversation_id="root", root_conversation_id="root"),
    }

    def get_conversation(session_id):
        conv = conversations.get(session_id)
        if conv is not None and not hasattr(conv, "workspace"):
            conv.workspace = str(tmp_path)
        return conv

    conv_store = SimpleNamespace(
        get_conversation=get_conversation,
        get_conversations=lambda ids: {
            id: get_conversation(id) for id in ids if id in conversations
        },
        list_items=lambda *a, **k: SimpleNamespace(data=[]),
    )
    spec = SimpleNamespace(
        sub_agents=[
            SimpleNamespace(
                name=name,
                executor=SimpleNamespace(
                    model=model, config={"harness": name}, type=name, auth=None
                ),
            )
            for name, model in [
                ("claude", "claude-opus-4"),
                ("codex", "gpt-5"),
                ("goose", "gemini-3"),
                ("grok", "grok-4"),
            ]
        ]
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._load_agent_spec_for_session_impl",
        lambda *_: spec,
    )
    app = FastAPI()
    app.state.conversation_store = conv_store
    app.include_router(
        create_project_governance_router(store, conv_store, SimpleNamespace()), prefix="/v1"
    )
    return TestClient(app), store, conversations


def start_payload():
    return {
        "passport": {
            key: "agreed " + key
            for key in (
                "goal",
                "outcome",
                "scope_in",
                "scope_out",
                "acceptance",
                "tools",
                "environment",
                "first_milestone",
            )
        },
        "members": [
            {
                "id": role,
                "role": role,
                "route": route,
                "charter": role,
                "scope": "",
                "provider_family": "forged",
                "account_key": "forged",
            }
            for role, route in [
                ("product", "claude"),
                ("technical", "codex"),
                ("delivery", "goose"),
            ]
        ]
        + [
            {
                "id": "backend",
                "role": "worker",
                "route": "codex",
                "charter": "implement",
                "supervisor_id": "technical",
                "scope": "src",
            }
        ],
        "limits": {"max_active": 3, "max_dispatches": 20, "max_per_account": 2},
    }


def send(client, actor, action, payload, revision):
    return client.post(
        f"/v1/project-governance/{actor}",
        json={"action": action, "payload": payload, "expected_revision": revision},
    )


def test_specialization_auto_route_is_server_owned_and_durable(harness, monkeypatch):
    from omnigent.inner.datamodel import OSEnvSpec
    from omnigent.orchestration.specializations import resolve_profile
    from omnigent.spec import AgentSpec
    from omnigent.spec.types import ExecutorSpec

    client, store, _ = harness
    spec = AgentSpec(
        spec_version=1,
        sub_agents=[
            AgentSpec(
                spec_version=1,
                name=name,
                executor=ExecutorSpec(model=model, config={"harness": harness_name}),
                os_env=OSEnvSpec(type="caller_process", cwd=".") if name == "codex" else None,
            )
            for name, model, harness_name in [
                ("claude", "claude-test", "claude-sdk"),
                ("codex", "gpt-test", "codex"),
                ("goose", "gemini-test", "pi"),
            ]
        ],
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._load_agent_spec_for_session_impl",
        lambda *_: spec,
    )
    payload = start_payload()
    payload["members"][-1].update(
        task_kind="design.ui", route="auto", specialization={"instructions": "forged"}
    )
    result = send(client, "root", "start", payload, 0)
    assert result.status_code == 200, result.text
    member = ProjectGovernanceStore(store.storage_location).get_for_session("root")["members"][-1]
    assert member["route"] == "codex"
    assert member["specialization"] == resolve_profile("design.ui").snapshot()
    # Tool disappearance is rejected even though the pinned model/route is unchanged.
    spec.sub_agents[1].os_env = None
    result = send(
        client, "root", "reserve", {"member_id": "backend", "reservation_id": "missing"}, 0
    )
    assert result.status_code == 409
    assert "missing_dependency" in result.text
    assert store.get_for_session("root")["reservations"] == {}


def test_unknown_specialization_cannot_create_project(harness):
    client, store, _ = harness
    payload = start_payload()
    payload["members"][-1].update(task_kind="unknown", route="auto")
    result = send(client, "root", "start", payload, 0)
    assert result.status_code == 422
    assert "unknown_specialization" in result.text
    assert store.get_for_session("root") is None


def bound_council(harness):
    client, store, conversations = harness
    from omnigent.orchestration.project_governance import transition

    current = send(client, "root", "start", start_payload(), 0).json()
    for role, route in [("product", "claude"), ("technical", "codex"), ("delivery", "goose")]:
        conversations[role] = conversation(
            role, parent_conversation_id="root", root_conversation_id="root", sub_agent_name=route
        )
        for action, payload in (
            ("reserve", {"member_id": role, "reservation_id": role}),
            ("bind", {"reservation_id": role, "session_id": role}),
            ("release", {"reservation_id": role}),
        ):
            updated = transition(current, "root", action, payload)
            store.save(updated, expected_revision=current["revision"])
            current = updated
    return current


def test_concurrent_independent_council_writes_preserve_all_answers(harness, monkeypatch):
    client, store, _ = harness
    current = bound_council(harness)
    original_save = store.save
    barrier, lock = Barrier(3), Lock()
    calls = 0

    def save(*args, **kwargs):
        nonlocal calls
        with lock:
            calls += 1
            first_wave = calls <= 3
        if first_wave:
            barrier.wait(timeout=10)
        return original_save(*args, **kwargs)

    monkeypatch.setattr(store, "save", save)
    roles = ("product", "technical", "delivery")
    for action in ("propose", "discuss", "remember"):
        calls = 0
        revision = current["revision"]
        with ThreadPoolExecutor(max_workers=3) as pool:
            responses = list(
                pool.map(
                    lambda role, action=action, revision=revision: send(
                        client, role, action, {"text": role}, revision
                    ),
                    roles,
                )
            )
        assert [r.status_code for r in responses] == [200, 200, 200], [r.text for r in responses]
        current = store.get_for_session("root")
    assert current["proposals"] == dict(zip(roles, roles, strict=True))
    assert {d["member_id"] for d in current["discussion"]} == set(roles)
    assert all(m["memory"] == [m["id"]] for m in current["members"][:3])


def test_stale_submission_survives_other_member_dispatch_churn(harness):
    client, store, _ = harness
    from omnigent.orchestration.project_governance import transition

    current = bound_council(harness)
    revision = current["revision"]
    for action, payload in (
        ("reserve", {"member_id": "delivery", "reservation_id": "new"}),
        ("bind", {"reservation_id": "new", "session_id": "delivery"}),
        ("release", {"reservation_id": "new"}),
    ):
        updated = transition(current, "root", action, payload)
        store.save(updated, expected_revision=current["revision"])
        current = updated
    response = send(client, "product", "propose", {"text": "survives"}, revision)
    assert response.status_code == 200, response.text


def test_stale_submissions_cannot_cross_revise_phase_or_own_write(harness):
    client, store, _ = harness
    current = bound_council(harness)
    old_revision = current["revision"]
    response = send(client, "root", "revise", {}, old_revision)
    assert response.status_code == 200, response.text
    assert (
        send(client, "product", "propose", {"text": "old round"}, old_revision).status_code == 409
    )
    revision = response.json()["revision"]
    assert send(client, "product", "remember", {"text": "one"}, revision).status_code == 200
    assert send(client, "product", "remember", {"text": "duplicate"}, revision).status_code == 409
    for role in ("product", "technical", "delivery"):
        response = send(
            client, role, "propose", {"text": role}, store.get_for_session("root")["revision"]
        )
        assert response.status_code == 200
    assert (
        send(client, "technical", "remember", {"text": "stale phase"}, revision).status_code == 409
    )


def test_read_projects_actual_status_and_server_clock_without_blind_leak(harness):
    client, store, conversations = harness
    current = bound_council(harness)
    send(client, "product", "propose", {"text": "private"}, current["revision"])
    conversations["product"].live_status = "running"
    conversations["technical"].live_status = "failed"
    conversations.pop("delivery")
    before = time.time()
    response = client.get("/v1/project-governance/technical")
    assert response.status_code == 200
    data = response.json()
    assert before <= data["server_time"] <= time.time()
    assert data["member_runtime"] == {
        "product": {"session_id": "product", "status": "running"},
        "technical": {"session_id": "technical", "status": "failed"},
        "delivery": {"session_id": "delivery", "status": "unknown"},
        "backend": {"session_id": None, "status": "unknown"},
    }
    assert data["proposals"] == {}
    assert store.get_for_session("root")["proposals"] == {"product": "private"}


def test_a_production_project_cannot_start_without_its_protocol(harness):
    client, store, _ = harness
    payload = start_payload()
    payload["passport"]["production_target"] = True
    response = send(client, "root", "start", payload, 0)
    assert response.status_code == 422
    assert "delivery_protocol" in response.text
    assert store.get_for_session("root") is None
    payload["passport"]["delivery_protocol"] = {
        "repository": "git@github.com:acme/shop.git",
        "branch": "main",
        "domain": "shop.example.com",
        "deploy_command": "make deploy",
        "status_command": "systemctl status shop",
        "logs_command": "journalctl -u shop -n 200",
        "rollback_command": "make rollback",
        "staging": "available",
        "acceptance_scenario": "GET /health returns 200.",
        "infrastructure_owner": "ops@acme.example",
    }
    response = send(client, "root", "start", payload, 0)
    assert response.status_code == 200, response.text
    stored = store.get_for_session("root")["passport"]
    assert stored["delivery_protocol"]["deploy_command"] == "make deploy"


def test_opening_a_decision_wakes_the_manager_with_its_draft(harness):
    client, store, _ = harness
    woken = []
    app = FastAPI()
    app.include_router(
        create_project_governance_router(
            store,
            client.app.state.conversation_store,
            SimpleNamespace(),
            notify_project_event=lambda *args: woken.append(args),
        ),
        prefix="/v1",
    )
    notifying = TestClient(app)
    current = bound_council(harness)
    payload = {
        "question": "Which payment provider may we charge?",
        "responsible": "user",
        "blocks": [],
        "draft_message": "We need the provider before checkout can be built.",
    }
    response = send(notifying, "root", "decision_open", payload, current["revision"])
    assert response.status_code == 200, response.text
    assert response.json()["decisions"]["decision-1"]["status"] == "open"
    assert woken == [
        (
            "root",
            "decision:decision-1",
            "decision",
            "We need the provider before checkout can be built.",
        )
    ]
    # A failing wake is an observation, never a lost decision.
    woken.clear()
    broken = FastAPI()

    def explode(*_args):
        raise RuntimeError("jarvis is down")

    broken.include_router(
        create_project_governance_router(
            store,
            client.app.state.conversation_store,
            SimpleNamespace(),
            notify_project_event=explode,
        ),
        prefix="/v1",
    )
    revision = store.get_for_session("root")["revision"]
    response = send(TestClient(broken), "root", "decision_open", payload, revision)
    assert response.status_code == 200, response.text
    assert "decision-2" in store.get_for_session("root")["decisions"]


def test_a_worker_cannot_answer_its_own_blocking_question(harness):
    client, store, _ = harness
    current = bound_council(harness)
    opened = send(
        client,
        "root",
        "decision_open",
        {"question": "Which provider?", "responsible": "user", "blocks": []},
        current["revision"],
    )
    assert opened.status_code == 200, opened.text
    revision = opened.json()["revision"]
    refused = send(
        client,
        "product",
        "decision_answer",
        {"decision_id": "decision-1", "answer": "Stripe"},
        revision,
    )
    assert refused.status_code == 422
    assert store.get_for_session("root")["decisions"]["decision-1"]["status"] == "open"


def test_get_state_reports_busy_and_free_members(harness):
    client, store, _ = harness
    current = bound_council(harness)
    data = client.get("/v1/project-governance/root").json()
    assert data["capacity"] == {
        "busy": [],
        "free": ["product", "technical", "delivery", "backend"],
        "limit": 3,
        "plan_width": None,
        "remaining": 3,
    }
    response = send(
        client,
        "root",
        "reserve",
        {"member_id": "product", "reservation_id": "p"},
        current["revision"],
    )
    assert response.status_code == 200, response.text
    updated = response.json()
    assert updated["capacity"]["busy"] == ["product"]
    assert updated["capacity"]["remaining"] == 2
    assert store.get_for_session("root")["revision"] == current["revision"] + 1
    # A member reads the same capacity: it is what tells it to stop waiting.
    assert client.get("/v1/project-governance/product").json()["capacity"]["busy"] == ["product"]


def test_server_deadline_uses_original_start_even_when_revised(harness):
    client, _, _ = harness
    payload = start_payload()
    payload["limits"]["time_budget_seconds"] = 300
    # Caller-supplied timing must never replace the authoritative server clock.
    payload["timing"] = {"started_at": 1, "deadline_at": 99999999999}
    before = time.time()
    response = send(client, "root", "start", payload, 0)
    assert response.status_code == 200, response.text
    current = response.json()
    origin = current["timing"]["started_at"]
    assert before <= origin <= time.time()
    assert current["timing"]["deadline_at"] == origin + 300
    revised = {**payload["limits"], "time_budget_seconds": 600}
    response = send(client, "root", "revise", {"limits": revised}, current["revision"])
    assert response.status_code == 200, response.text
    timing = response.json()["timing"]
    assert timing["started_at"] == origin and timing["deadline_at"] == origin + 600
    # A revision reopens the blind round; only the budget anchor stays put.
    assert origin <= timing["blind_opened_at"] <= time.time()
    assert set(timing) == {"started_at", "deadline_at", "blind_opened_at"}


def test_timing_records_when_each_council_round_opened(harness):
    client, _, _ = harness
    current = bound_council(harness)
    assert current["timing"]["blind_opened_at"] == current["timing"]["started_at"]
    for role in ("product", "technical", "delivery"):
        response = send(client, role, "propose", {"text": role}, current["revision"])
        assert response.status_code == 200, response.text
        current = response.json()
    assert current["phase"] == "debate"
    assert current["timing"]["started_at"] <= current["timing"]["debate_opened_at"] <= time.time()
    revised = send(client, "root", "revise", {}, current["revision"]).json()
    assert revised["phase"] == "blind"
    assert revised["timing"]["blind_opened_at"] >= current["timing"]["debate_opened_at"]
    assert "debate_opened_at" not in revised["timing"]


def test_replace_seat_takes_identity_from_the_catalog_not_the_caller(harness):
    client, store, _ = harness
    current = bound_council(harness)
    current = send(client, "delivery", "propose", {"text": "silent later"}, current["revision"])
    current = current.json()
    forged = {
        "member_id": "delivery",
        "route": "grok",
        "model": "forged",
        "provider_family": "forged",
        "account_key": "forged",
    }
    assert send(client, "product", "replace_seat", forged, current["revision"]).status_code == 403
    assert (
        send(
            client, "root", "replace_seat", {**forged, "route": "nowhere"}, current["revision"]
        ).status_code
        == 422
    )
    response = send(client, "root", "replace_seat", forged, current["revision"])
    assert response.status_code == 200, response.text
    seat = next(m for m in response.json()["members"] if m["id"] == "delivery")
    assert seat["route"] == "grok" and seat["model"] == "grok-4"
    assert seat["provider_family"] == "xai" and seat["account_key"] != "forged"
    assert seat["session_id"] is None
    assert store.get_for_session("root")["proposals"] == {}
    # The retired seat session stays indexed but is no longer a member.
    assert client.get("/v1/project-governance/delivery").status_code == 403


@pytest.mark.parametrize("budget", [0, -1, True, 86401, 1.5, "300"])
def test_invalid_server_time_budget_rejected(harness, budget):
    client, _, _ = harness
    payload = start_payload()
    payload["limits"]["time_budget_seconds"] = budget
    response = send(client, "root", "start", payload, 0)
    assert response.status_code == 422, response.text


def test_own_rebinding_invalidates_stale_member_submission(harness):
    client, store, _ = harness
    from omnigent.orchestration.project_governance import transition

    current = bound_council(harness)
    revision = current["revision"]
    for action, payload in (
        ("reserve", {"member_id": "product", "reservation_id": "resume"}),
        ("bind", {"reservation_id": "resume", "session_id": "product"}),
    ):
        updated = transition(current, "root", action, payload)
        store.save(updated, expected_revision=current["revision"])
        current = updated
    assert (
        send(client, "product", "remember", {"text": "before resume"}, revision).status_code == 409
    )


def test_concurrent_same_member_memory_has_one_winner(harness, monkeypatch):
    client, store, _ = harness
    current = bound_council(harness)
    original_save = store.save
    barrier = Barrier(2)

    def save(*args, **kwargs):
        barrier.wait(timeout=10)
        return original_save(*args, **kwargs)

    monkeypatch.setattr(store, "save", save)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(
            pool.map(
                lambda text: send(
                    client, "product", "remember", {"text": text}, current["revision"]
                ),
                ("first", "second"),
            )
        )
    assert sorted(r.status_code for r in responses) == [200, 409]
    member = store.get_for_session("root")["members"][0]
    assert len(member["memory"]) == 1


def test_legacy_state_requires_refresh_before_stale_submission(harness):
    client, store, _ = harness
    from omnigent.orchestration.project_governance import transition

    current = bound_council(harness)
    revision = current["revision"]
    updated = transition(current, "product", "remember", {"text": "legacy"})
    updated.pop("_write_versions")
    store.save(updated, expected_revision=revision)
    assert (
        send(client, "technical", "propose", {"text": "old snapshot"}, revision).status_code == 409
    )
    assert (
        send(client, "technical", "propose", {"text": "fresh"}, updated["revision"]).status_code
        == 200
    )


def test_http_council_recovers_blind_round_and_rejects_bad_bindings(harness):
    client, store, conversations = harness
    response = send(client, "root", "start", start_payload(), 0)
    assert response.status_code == 200, response.text
    current = response.json()
    assert [member["provider_family"] for member in current["members"][:3]] == [
        "anthropic",
        "openai",
        "google",
    ]
    assert (
        send(
            client, "root", "reserve", {"member_id": "backend", "reservation_id": "early"}, 0
        ).status_code
        == 422
    )
    assert send(client, "root", "remember", {"text": "stale"}, 99).status_code == 409

    for role, route in [("product", "claude"), ("technical", "codex"), ("delivery", "goose")]:
        response = send(
            client,
            "root",
            "reserve",
            {"member_id": role, "reservation_id": role},
            current["revision"],
        )
        assert response.status_code == 200, response.text
        current = response.json()
        conversations[role] = conversation(
            role,
            parent_conversation_id="root",
            root_conversation_id="root",
            sub_agent_name=route,
            project_id="wrong",
        )
        assert (
            send(
                client,
                "root",
                "bind",
                {"reservation_id": role, "session_id": role},
                current["revision"],
            ).status_code
            == 403
        )
        conversations[role].project_id = "project"
        response = send(
            client,
            "root",
            "bind",
            {"reservation_id": role, "session_id": role},
            current["revision"],
        )
        assert response.status_code == 200, response.text
        current = response.json()
        response = send(client, role, "propose", {"text": "proposal " + role}, current["revision"])
        assert response.status_code == 200, response.text
        current = response.json()
        if role == "technical":
            assert current["proposals"] == {"technical": "proposal technical"}
            reopened = ProjectGovernanceStore(store.storage_location)
            assert len(reopened.get_for_session(role)["proposals"]) == 2
    assert current["phase"] == "debate"
    for role in ("product", "technical", "delivery"):
        response = send(
            client, role, "discuss", {"text": "agree", "objection": False}, current["revision"]
        )
        assert response.status_code == 200, response.text
        current = response.json()
    response = send(
        client,
        "root",
        "decide",
        {"summary": "ship bounded scope", "resolutions": {}},
        current["revision"],
    )
    assert response.status_code == 200, response.text
    assert response.json()["phase"] == "ready"


def test_start_cannot_forge_council_family_or_session(harness):
    client, _, _ = harness
    payload = start_payload()
    payload["members"][1]["route"] = "claude"
    assert send(client, "root", "start", payload, 0).status_code == 422
    payload = start_payload()
    payload["members"][0]["session_id"] = "child"
    assert send(client, "root", "start", payload, 0).status_code == 403


def test_running_dispatch_cannot_release_capacity(harness):
    client, store, conversations = harness
    from omnigent.orchestration.project_governance import initial_state, transition
    from omnigent.server.routes._sessions.helpers import _load_agent_spec_for_session_impl
    from omnigent.server.routes.project_governance import _enrich_members

    payload = _enrich_members(start_payload(), _load_agent_spec_for_session_impl(None, None))
    current = initial_state("root", payload["passport"], payload["members"], payload["limits"])
    store.create(current)
    current = transition(
        current, "root", "reserve", {"member_id": "product", "reservation_id": "dispatch"}
    )
    store.save(current, expected_revision=0)
    current = transition(
        current, "root", "bind", {"reservation_id": "dispatch", "session_id": "product"}
    )
    store.save(current, expected_revision=1)
    conversations["product"] = conversation(
        "product",
        parent_conversation_id="root",
        root_conversation_id="root",
        sub_agent_name="claude",
        live_status="running",
    )
    assert send(client, "root", "release", {"reservation_id": "dispatch"}, 2).status_code == 409


def test_unmanaged_existing_session_returns_null(harness):
    client, _, _ = harness
    response = client.get("/v1/project-governance/root")
    assert response.status_code == 200
    assert response.json() is None
    assert client.get("/v1/project-governance/missing").status_code == 404


def test_idle_newborn_requires_new_output_before_release(harness):
    client, _, conversations = harness
    current = send(client, "root", "start", start_payload(), 0).json()
    current = send(
        client,
        "root",
        "reserve",
        {"member_id": "product", "reservation_id": "dispatch"},
        current["revision"],
    ).json()
    conversations["product"] = conversation(
        "product",
        parent_conversation_id="root",
        root_conversation_id="root",
        sub_agent_name="claude",
    )
    current = send(
        client,
        "root",
        "bind",
        {"reservation_id": "dispatch", "session_id": "product"},
        current["revision"],
    ).json()
    assert current["reservations"]["dispatch"]["bound_after_item_id"] is None
    assert (
        send(
            client, "root", "release", {"reservation_id": "dispatch"}, current["revision"]
        ).status_code
        == 409
    )
    client.app.state.conversation_store.list_items = lambda *a, **k: SimpleNamespace(
        data=[
            SimpleNamespace(
                type="message", status="completed", data=SimpleNamespace(role="assistant")
            )
        ]
    )
    assert (
        send(
            client, "root", "release", {"reservation_id": "dispatch"}, current["revision"]
        ).status_code
        == 200
    )


def test_terminal_dispatch_without_output_can_be_explicitly_abandoned(harness):
    client, _, conversations = harness
    current = send(client, "root", "start", start_payload(), 0).json()
    current = send(
        client,
        "root",
        "reserve",
        {"member_id": "product", "reservation_id": "dispatch"},
        current["revision"],
    ).json()
    conversations["product"] = conversation(
        "product",
        parent_conversation_id="root",
        root_conversation_id="root",
        sub_agent_name="claude",
        live_status="idle",
    )
    current = send(
        client,
        "root",
        "bind",
        {"reservation_id": "dispatch", "session_id": "product"},
        current["revision"],
    ).json()

    missing_reason = send(
        client,
        "root",
        "abandon",
        {"reservation_id": "dispatch"},
        current["revision"],
    )
    assert missing_reason.status_code == 422

    client.app.state.conversation_store.list_items = lambda *a, **k: SimpleNamespace(
        data=[
            SimpleNamespace(
                type="message", status="completed", data=SimpleNamespace(role="assistant")
            )
        ]
    )
    has_output = send(
        client,
        "root",
        "abandon",
        {"reservation_id": "dispatch", "reason": "should use normal release"},
        current["revision"],
    )
    assert has_output.status_code == 409
    assert "use release" in has_output.text

    client.app.state.conversation_store.list_items = lambda *a, **k: SimpleNamespace(
        data=[], has_more=True
    )
    truncated_history = send(
        client,
        "root",
        "abandon",
        {"reservation_id": "dispatch", "reason": "bounded proof is incomplete"},
        current["revision"],
    )
    assert truncated_history.status_code == 409
    assert "bounded proof" in truncated_history.text

    client.app.state.conversation_store.list_items = lambda *a, **k: SimpleNamespace(
        data=[], has_more=False
    )

    abandoned = send(
        client,
        "root",
        "abandon",
        {"reservation_id": "dispatch", "reason": "cancelled after artifact recovery"},
        current["revision"],
    )
    assert abandoned.status_code == 200, abandoned.text
    reservation = abandoned.json()["reservations"]["dispatch"]
    assert reservation["status"] == "released"
    assert reservation["release_outcome"] == "abandoned"
    assert reservation["release_reason"] == "cancelled after artifact recovery"


def test_running_dispatch_cannot_be_abandoned(harness):
    client, _, conversations = harness
    current = send(client, "root", "start", start_payload(), 0).json()
    current = send(
        client,
        "root",
        "reserve",
        {"member_id": "product", "reservation_id": "dispatch"},
        current["revision"],
    ).json()
    conversations["product"] = conversation(
        "product",
        parent_conversation_id="root",
        root_conversation_id="root",
        sub_agent_name="claude",
        live_status="running",
    )
    current = send(
        client,
        "root",
        "bind",
        {"reservation_id": "dispatch", "session_id": "product"},
        current["revision"],
    ).json()
    response = send(
        client,
        "root",
        "abandon",
        {"reservation_id": "dispatch", "reason": "still active"},
        current["revision"],
    )
    assert response.status_code == 409
    assert "still active" in response.text


def test_malformed_lookup_keys_are_validation_errors(harness):
    client, _, _ = harness
    payload = start_payload()
    payload["members"][0]["route"] = []
    assert send(client, "root", "start", payload, 0).status_code == 422
    send(client, "root", "start", start_payload(), 0)
    assert (
        send(client, "root", "bind", {"reservation_id": {}, "session_id": []}, 0).status_code
        == 422
    )
    payload = start_payload()
    payload["members"][0]["role"] = []
    # A fresh root is needed because the first one already has an organization.
    assert send(client, "root", "revise", payload, 0).status_code == 422


def test_binding_rejects_wrong_workspace_and_known_model_family_drift(harness):
    client, _, conversations = harness
    send(client, "root", "start", start_payload(), 0)
    send(client, "root", "reserve", {"member_id": "product", "reservation_id": "dispatch"}, 0)
    conversations["product"] = conversation(
        "product",
        parent_conversation_id="root",
        root_conversation_id="root",
        sub_agent_name="claude",
        workspace=conversations["root"].workspace + "/other",
    )
    assert (
        send(
            client, "root", "bind", {"reservation_id": "dispatch", "session_id": "product"}, 1
        ).status_code
        == 403
    )
    conversations["product"].workspace = conversations["root"].workspace
    assert (
        send(
            client, "root", "bind", {"reservation_id": "dispatch", "session_id": "product"}, 1
        ).status_code
        == 200
    )
    conversations["product"].reported_model = "gpt-5"
    assert (
        send(client, "product", "propose", {"text": "forged independent opinion"}, 2).status_code
        == 409
    )


def test_local_workspace_symlink_aliases_are_not_independent(tmp_path):
    from fastapi import HTTPException

    from omnigent.server.routes.project_governance import _workspace_targets

    actual = tmp_path / "actual"
    actual.mkdir()
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(actual, target_is_directory=True)
    except OSError:
        pytest.skip("Host does not permit creating test symlinks")
    members = [
        {"id": "one", "role": "worker", "scope": "actual"},
        {"id": "two", "role": "worker", "scope": "alias"},
    ]
    with pytest.raises(HTTPException, match="overlap"):
        _workspace_targets(SimpleNamespace(workspace=str(tmp_path)), members)


def test_changed_root_route_requires_new_plan(harness):
    from omnigent.server.routes._sessions.helpers import _load_agent_spec_for_session_impl

    client, _, _ = harness
    assert send(client, "root", "start", start_payload(), 0).status_code == 200
    _load_agent_spec_for_session_impl(None, None).sub_agents[0].executor.model = "claude-new"
    response = send(
        client, "root", "reserve", {"member_id": "product", "reservation_id": "drift"}, 0
    )
    assert response.status_code == 409


def test_unbound_descendant_of_managed_root_fails_closed(harness):
    client, _, _ = harness
    assert send(client, "root", "start", start_payload(), 0).status_code == 200
    assert client.get("/v1/project-governance/child").status_code == 403
    assert (
        send(
            client, "child", "reserve", {"member_id": "product", "reservation_id": "bypass"}, 0
        ).status_code
        == 403
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("parent_conversation_id", "other"),
        ("root_conversation_id", "other"),
        ("agent_id", "other"),
        ("model_override", "gpt-5"),
        ("harness_override", "codex"),
    ],
)
def test_bound_session_must_match_authoritative_dispatch(harness, field, value):
    client, _, conversations = harness
    send(client, "root", "start", start_payload(), 0)
    send(client, "root", "reserve", {"member_id": "product", "reservation_id": "dispatch"}, 0)
    conversations["product"] = conversation(
        "product",
        parent_conversation_id="root",
        root_conversation_id="root",
        sub_agent_name="claude",
    )
    setattr(conversations["product"], field, value)
    assert (
        send(
            client, "root", "bind", {"reservation_id": "dispatch", "session_id": "product"}, 1
        ).status_code
        == 403
    )


def test_child_cannot_start_an_independent_project(harness):
    client, _, _ = harness
    response = client.post(
        "/v1/project-governance/child",
        json={"action": "start", "payload": {}, "expected_revision": 0},
    )
    assert response.status_code == 403


def test_revision_required_and_input_bounded(harness):
    client, _, _ = harness
    assert (
        client.post(
            "/v1/project-governance/root", json={"action": "start", "payload": {}}
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/project-governance/root",
            json={"action": "start", "payload": {}, "expected_revision": True},
        ).status_code
        == 422
    )


def test_stale_revision_refusal_names_the_current_revision(harness):
    """Twenty ``project_manage``/``project_delegate`` calls in the live store
    were refused with a bare «Stale project revision; refresh before retrying»
    (2026-09-08..14); the caller then spent a turn on ``read`` to learn one
    integer the server already held. The 409 now states the expected and
    current revision and the phase, so the next call can be the retry."""
    client, _, _ = harness
    current = bound_council(harness)
    revision = current["revision"]

    response = send(client, "root", "decide", {"summary": "s", "resolutions": {}}, revision + 5)

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert "Stale project revision" in detail
    assert f"expected_revision {revision + 5}" in detail
    assert f"revision {revision}" in detail
    assert f"expected_revision={revision}" in detail
    assert current["phase"] in detail
