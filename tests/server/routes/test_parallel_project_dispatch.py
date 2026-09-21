"""Independent dispatches use the real authenticated HTTP and SQLite consumer."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import httpx
import pytest

from omnigent.orchestration.project_work_queue import compile_graph
from tests.server.routes.test_project_governance import (
    conversation,
    send,
    start_payload,
)
from tests.server.routes.test_project_governance import (
    harness as governance_harness,
)

harness = governance_harness


def start(harness, max_active=3):
    client, store, conversations = harness
    payload = start_payload()
    payload["limits"]["max_active"] = max_active
    response = send(client, "root", "start", payload, 0)
    assert response.status_code == 200, response.text
    return client, store, conversations


def parallel(client, action, payloads, revision):
    barrier = Barrier(len(payloads))

    def call(payload):
        barrier.wait(timeout=10)
        return send(client, "root", action, payload, revision)

    with ThreadPoolExecutor(max_workers=len(payloads)) as pool:
        return list(pool.map(call, payloads))


def test_independent_council_reserves_and_binds_share_a_revision(harness):
    client, store, conversations = start(harness)
    roles = ("product", "technical", "delivery")
    reserved = parallel(
        client, "reserve", [{"member_id": role, "reservation_id": role} for role in roles], 0
    )
    assert [r.status_code for r in reserved] == [200, 200, 200]
    state = store.get_for_session("root")
    assert len(state["reservations"]) == 3
    for member in state["members"][:3]:
        conversations[member["id"]] = conversation(
            member["id"],
            parent_conversation_id="root",
            root_conversation_id="root",
            sub_agent_name=member["route"],
        )
    bound = parallel(
        client,
        "bind",
        [{"reservation_id": role, "session_id": role} for role in roles],
        state["revision"],
    )
    assert [r.status_code for r in bound] == [200, 200, 200]
    final = store.get_for_session("root")
    assert final["revision"] == 6
    assert all(
        r["status"] == "bound" and "bound_after_item_id" in r
        for r in final["reservations"].values()
    )
    assert all(store.get_for_session(role)["revision"] == 6 for role in roles)


def test_stale_independent_reserve_still_checks_fresh_capacity(harness):
    client, store, _ = start(harness, max_active=1)
    assert (
        send(
            client, "root", "reserve", {"member_id": "product", "reservation_id": "a"}, 0
        ).status_code
        == 200
    )
    result = send(client, "root", "reserve", {"member_id": "technical", "reservation_id": "b"}, 0)
    assert result.status_code == 422
    assert "concurrency exhausted" in result.text
    assert len(store.get_for_session("root")["reservations"]) == 1


@pytest.mark.parametrize("change", ["same_member", "roster", "missing_route"])
def test_stale_dispatch_does_not_bypass_changed_context(harness, change):
    client, store, _ = start(harness)
    if change == "roster":
        assert send(client, "root", "revise", start_payload(), 0).status_code == 200
    else:
        assert (
            send(
                client, "root", "reserve", {"member_id": "product", "reservation_id": "a"}, 0
            ).status_code
            == 200
        )
    member = "product" if change == "same_member" else "technical"
    if change == "missing_route":
        current = store.get_for_session("root")
        current["members"][1]["route"] = "missing"
        current["revision"] += 1
        store.save(current, expected_revision=current["revision"] - 1)
    result = send(client, "root", "reserve", {"member_id": member, "reservation_id": "b"}, 0)
    assert result.status_code == 409
    assert "b" not in store.get_for_session("root")["reservations"]


async def test_real_delegate_consumer_starts_the_whole_council_before_completion(
    harness, monkeypatch
):
    from omnigent.runner.project_governance import execute_delegate

    client, store, conversations = start(harness)
    launched = []
    all_started = asyncio.Event()
    monkeypatch.setattr(
        "omnigent.runner.project_governance.preflight_routes",
        lambda routes: {key: {"readiness": {"status": "available"}} for key in routes},
    )

    @client.app.get("/v1/sessions/root")
    def root_workspace():
        return {"workspace": conversations["root"].workspace}

    async def launch(args, **kwargs):
        route = args["agent"]
        child_id = "child-" + route
        conversations[child_id] = conversation(
            child_id,
            parent_conversation_id="root",
            root_conversation_id="root",
            sub_agent_name=route,
            workspace=args["args"]["workspace"],
        )
        await kwargs["before_send"](child_id)
        launched.append(child_id)
        if len(launched) == 3:
            all_started.set()
        # Hold each simulated harness until every independent peer is bound.
        await asyncio.wait_for(all_started.wait(), timeout=5)
        return json.dumps({"work_id": child_id, "status": "launching"})

    monkeypatch.setattr("omnigent.runner.tool_dispatch._execute_subagent_tool", launch)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=client.app), base_url="http://server"
    ) as server:
        handles = await asyncio.gather(
            *[
                execute_delegate(
                    {"member_id": role, "input": "Propose independently", "expected_revision": 0},
                    server_client=server,
                    conversation_id="root",
                )
                for role in ("product", "technical", "delivery")
            ]
        )
    assert len(launched) == 3
    assert all(json.loads(handle).get("status") == "launching" for handle in handles), handles
    assert all(
        r["status"] == "bound" for r in store.get_for_session("root")["reservations"].values()
    )


def test_parallel_same_account_cannot_overbook(harness):
    client, store, _ = harness
    payload = start_payload()
    # Council routes have different account keys; add two workers on the same account.
    payload["members"].append({**payload["members"][-1], "id": "frontend", "scope": "ui"})
    payload["limits"]["max_per_account"] = 1
    assert send(client, "root", "start", payload, 0).status_code == 200
    current = store.get_for_session("root")
    current.pop("delivery_protocol")  # Persisted manual-delegation project compatibility.
    current["phase"] = "ready"
    # Worker dispatch requires the project to have a runnable plan. The plan
    # here deliberately covers other seats: a member the queue owns is
    # dispatched by the queue, not by reserve, and this test is about the
    # account ceiling on manual dispatch.
    current["work_queue"] = compile_graph(
        [
            {
                "id": member,
                "member_id": member,
                "input": "work",
                "acceptance": {"kind": "command", "spec": {"command": "pytest -q"}},
            }
            for member in ("product", "technical")
        ],
        {"product", "technical"},
    )
    current["revision"] += 1
    store.save(current, expected_revision=0)
    results = parallel(
        client,
        "reserve",
        [{"member_id": member, "reservation_id": member} for member in ("backend", "frontend")],
        1,
    )
    assert sorted(r.status_code for r in results) == [200, 422]
    assert "account concurrency exhausted" in next(r.text for r in results if r.status_code == 422)
    assert len(store.get_for_session("root")["reservations"]) == 1


def test_missing_child_never_binds_after_independent_revision(harness):
    client, store, _ = start(harness)
    first = send(client, "root", "reserve", {"member_id": "product", "reservation_id": "a"}, 0)
    assert first.status_code == 200
    assert (
        send(
            client, "root", "reserve", {"member_id": "technical", "reservation_id": "b"}, 0
        ).status_code
        == 200
    )
    result = send(client, "root", "bind", {"reservation_id": "a", "session_id": "missing"}, 1)
    assert result.status_code == 403
    assert store.get_for_session("root")["reservations"]["a"]["status"] == "reserved"


@pytest.mark.parametrize("action", ["release", "abandon"])
def test_parallel_finished_members_free_slots_for_next_wave(harness, action):
    client, store, conversations = start(harness)
    roles = ("product", "technical", "delivery")
    revision = 0
    for role, route in zip(roles, ("claude", "codex", "goose"), strict=True):
        conversations[role] = conversation(
            role,
            parent_conversation_id="root",
            root_conversation_id="root",
            sub_agent_name=route,
        )
        result = send(
            client, "root", "reserve", {"member_id": role, "reservation_id": role}, revision
        )
        assert result.status_code == 200
        result = send(
            client,
            "root",
            "bind",
            {"reservation_id": role, "session_id": role},
            result.json()["revision"],
        )
        assert result.status_code == 200
        revision = result.json()["revision"]
    if action == "release":
        client.app.state.conversation_store.list_items = lambda *a, **k: SimpleNamespace(
            data=[
                SimpleNamespace(
                    status="completed", type="message", data=SimpleNamespace(role="assistant")
                )
            ]
        )
    results = parallel(
        client,
        action,
        [{"reservation_id": role, "reason": "terminal without output"} for role in roles],
        revision,
    )
    assert [result.status_code for result in results] == [200, 200, 200]
    final = store.get_for_session("root")
    assert all(r["status"] == "released" for r in final["reservations"].values())
    next_wave = parallel(
        client,
        "reserve",
        [{"member_id": role, "reservation_id": "next-" + role} for role in roles],
        final["revision"],
    )
    assert [result.status_code for result in next_wave] == [200, 200, 200]
