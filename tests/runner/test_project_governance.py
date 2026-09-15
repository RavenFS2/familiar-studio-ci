import json
from pathlib import Path

import httpx
import pytest

from omnigent.orchestration.project_governance import PASSPORT_FIELDS, initial_state
from omnigent.runner.project_governance import execute_manage
from omnigent.runtime.capability_activation import compile_capability_plan
from omnigent.spec import AgentSpec
from omnigent.tools.builtins import get_builtin_tool


def test_project_members_keep_participation_but_only_coordinators_delegate():
    from omnigent.runner.tool_dispatch import _ALL_LOCAL_TOOLS, _NATIVE_RELAY_BUILTIN_TOOLS

    worker = compile_capability_plan(AgentSpec(spec_version=1))
    chair = compile_capability_plan(AgentSpec(spec_version=1, spawn=True))
    assert "project_manage" in worker.builtin_tools
    assert "project_delegate" not in worker.builtin_tools
    for name in ("project_manage", "project_delegate"):
        assert name in chair.builtin_tools
        assert name in _ALL_LOCAL_TOOLS
        assert name in _NATIVE_RELAY_BUILTIN_TOOLS
        assert get_builtin_tool(name).get_schema()["function"]["name"] == name


def test_project_manage_exposes_audited_abandon_action():
    tool = get_builtin_tool("project_manage")
    schema = tool.get_schema()["function"]
    assert "abandon" in schema["parameters"]["properties"]["action"]["enum"]
    assert "terminal" in schema["description"]
    assert "reason" in schema["description"]


async def test_manage_uses_caller_and_explicit_revision():
    seen = []

    def handler(request):
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"revision": 2})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        result = await execute_manage(
            {"action": "propose", "payload": {"text": "plan"}, "expected_revision": 1},
            server_client=client,
            conversation_id="member",
        )
    reply = json.loads(result)
    assert reply["revision"] == 2 and reply["action"] == "propose" and reply["applied"] is True
    assert seen == [
        (
            "/v1/project-governance/member",
            {"action": "propose", "payload": {"text": "plan"}, "expected_revision": 1},
        )
    ]


async def test_missing_server_does_not_claim_success():
    assert "error" in json.loads(
        await execute_manage({"action": "read"}, server_client=None, conversation_id="root")
    )


async def test_failed_delegate_attempts_governance_release(tmp_path, monkeypatch):
    from omnigent.runner import tool_dispatch
    from omnigent.runner.project_governance import execute_delegate

    member = {
        "id": "backend",
        "role": "worker",
        "route": "codex",
        "provider_family": "openai",
        "account_key": "openai-main",
        "harness": "codex-native",
        "scope": "src",
        "charter": "Implement backend",
        "memory": [],
        "session_id": None,
    }
    state = {
        "root_session_id": "root",
        "revision": 4,
        "phase": "ready",
        "passport": dict.fromkeys(PASSPORT_FIELDS, "specified"),
        "members": [member],
        "limits": {"max_active": 1, "max_dispatches": 4, "max_per_account": 1},
        "timing": {},
        "dispatch_target": member,
    }
    actions: list[str] = []

    async def fake_read(_client, _session_id):
        return state

    async def fake_post(_client, _session_id, action, _payload, _revision):
        actions.append(action)
        return state

    async def refused_dispatch(*_args, **_kwargs):
        return "Error: sys_session_send durable admission refused"

    monkeypatch.setattr("omnigent.runner.project_governance._read", fake_read)
    monkeypatch.setattr("omnigent.runner.project_governance._post", fake_post)
    monkeypatch.setattr(
        "omnigent.runner.project_governance.preflight_routes",
        lambda routes: {
            name: {**route, "readiness": {"status": "verified_catalog"}}
            for name, route in routes.items()
        },
    )
    monkeypatch.setattr(tool_dispatch, "_execute_subagent_tool", refused_dispatch)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/sessions/root":
            return httpx.Response(200, json={"workspace": str(tmp_path)})
        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_delegate(
                {
                    "member_id": "backend",
                    "input": "implement",
                    "expected_revision": 3,
                },
                server_client=client,
                conversation_id="root",
                runner_workspace=tmp_path,
            )
        )

    assert "durable admission refused" in result["error"]
    assert actions == ["reserve", "release"]


def _oversized_read_state():
    return {
        "root_session_id": "root",
        "revision": 38,
        "phase": "debate",
        "passport": {"goal": "g" * 12000, "scope_in": "s" * 12000},
        "members": [
            {
                "id": role,
                "role": role,
                "session_id": f"s-{role}",
                "charter": "c" * 4000,
                "memory": [],
                "route": role,
            }
            for role in ("product", "technical", "delivery")
        ],
        "limits": {"max_active": 2, "max_dispatches": 16, "max_per_account": 1},
        "timing": {"started_at": 1.0, "deadline_at": 2.0},
        "server_time": 1.5,
        "proposals": {role: role[0] * 12000 for role in ("product", "technical", "delivery")},
        "discussion": [
            {
                "id": "discussion-technical",
                "member_id": "technical",
                "text": "d" * 12000,
                "objection": True,
            }
        ],
        "decision": None,
        "reservations": {
            f"r-{index}": {"member_id": "delivery", "status": "released"} for index in range(30)
        },
        "member_runtime": {
            role: {"session_id": f"s-{role}", "status": "idle"}
            for role in ("product", "technical", "delivery")
        },
    }


async def test_read_defaults_to_small_overview_instead_of_dumping_full_state():
    state = _oversized_read_state()

    def handler(request):
        return httpx.Response(200, json=state)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        raw = await execute_manage(
            {"action": "read"}, server_client=client, conversation_id="s-delivery"
        )

    result = json.loads(raw)
    assert len(raw) < 4000
    assert result["revision"] == 38
    assert result["phase"] == "debate"
    assert result["actor"] == {"id": "delivery", "role": "delivery"}
    assert result["counts"] == {
        "members": 3,
        "proposals": 3,
        "discussion": 1,
        "reservations": 30,
    }
    assert result["available_sections"] == [
        "overview",
        "proposals",
        "discussion",
        "decision",
        "members",
        "reservations",
        "passport",
        "memory",
    ]
    assert "passport" not in result
    assert "proposals" not in result


async def test_read_sections_are_bounded_and_do_not_require_internal_cache_access():
    state = _oversized_read_state()

    def handler(request):
        return httpx.Response(200, json=state)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        proposals_raw = await execute_manage(
            {"action": "read", "payload": {"section": "proposals"}},
            server_client=client,
            conversation_id="s-delivery",
        )
        one_proposal = json.loads(
            await execute_manage(
                {"action": "read", "payload": {"section": "proposals", "key": "product"}},
                server_client=client,
                conversation_id="s-delivery",
            )
        )
        members = json.loads(
            await execute_manage(
                {
                    "action": "read",
                    "payload": {"section": "members", "offset": 1, "limit": 1},
                },
                server_client=client,
                conversation_id="s-delivery",
            )
        )
        invalid = json.loads(
            await execute_manage(
                {"action": "read", "payload": {"section": "everything"}},
                server_client=client,
                conversation_id="s-delivery",
            )
        )

    proposals = json.loads(proposals_raw)
    assert len(proposals_raw) < 24000
    assert set(proposals["proposals"]) == {"product", "technical", "delivery"}
    assert all(len(text) < 6200 for text in proposals["proposals"].values())
    assert proposals["truncated"] == {
        "proposals.product": 12000,
        "proposals.technical": 12000,
        "proposals.delivery": 12000,
    }
    assert one_proposal["proposals"] == {"product": "p" * 12000}
    assert "truncated" not in one_proposal
    assert members["page"] == {"offset": 1, "limit": 1, "total": 3, "has_more": True}
    assert [member["id"] for member in members["members"]] == ["technical"]
    assert invalid["error"] == "Unknown project read section"


async def test_read_allowlists_fields_from_real_accepted_state():
    passport = dict.fromkeys(PASSPORT_FIELDS, "specified")
    passport["legacy_number"] = 42
    members = [
        {
            "id": role,
            "role": role,
            "provider_family": family,
            "route": role,
            "account_key": role,
            "supervisor_id": None,
            "charter": role,
            "scope": "",
            "legacy_blob": "m" * 100000,
        }
        for role, family in zip(
            ("product", "technical", "delivery"),
            ("anthropic", "openai", "xai"),
            strict=True,
        )
    ]
    state = initial_state(
        "root",
        passport,
        members,
        {
            "max_active": 2,
            "max_dispatches": 16,
            "max_per_account": 1,
            "legacy_blob": "l" * 100000,
        },
    )

    def handler(request):
        return httpx.Response(200, json=state)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        overview_raw = await execute_manage(
            {"action": "read"}, server_client=client, conversation_id="root"
        )
        members_raw = await execute_manage(
            {"action": "read", "payload": {"section": "members"}},
            server_client=client,
            conversation_id="root",
        )
        passport_result = json.loads(
            await execute_manage(
                {"action": "read", "payload": {"section": "passport"}},
                server_client=client,
                conversation_id="root",
            )
        )

    overview = json.loads(overview_raw)
    members_result = json.loads(members_raw)
    assert len(overview_raw) < 4000
    assert overview["limits"] == {
        "max_active": 2,
        "max_dispatches": 16,
        "max_per_account": 1,
    }
    assert len(members_raw) < 24000
    assert all("legacy_blob" not in member for member in members_result["members"])
    assert set(passport_result["passport_fields"]) == set(PASSPORT_FIELDS)


@pytest.mark.parametrize("specialized", [None, "backend", "design.ui"])
async def test_actual_dispatch_binds_before_message_and_survives_store_reopen(
    tmp_path, monkeypatch, admission_stub, specialized
):
    import asyncio
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from omnigent.inner.datamodel import OSEnvSpec
    from omnigent.runner import app as runner_app
    from omnigent.runner.tool_dispatch import execute_tool
    from omnigent.server.routes.project_governance import create_project_governance_router
    from omnigent.spec.types import ExecutorSpec
    from omnigent.stores.project_governance_store import ProjectGovernanceStore

    location = f"sqlite:///{tmp_path / 'governance.db'}"
    store = ProjectGovernanceStore(location)
    root_spec = AgentSpec(
        spec_version=1,
        spawn=True,
        sub_agents=[
            AgentSpec(
                spec_version=1,
                name=name,
                executor=ExecutorSpec(model=model, config={"harness": "pi"}),
            )
            for name, model in [
                ("a", "claude-test"),
                ("b", "gpt-test"),
                ("c", "gemini-test"),
                ("d", "gpt-test"),
                ("e", "gpt-test"),
            ]
        ],
    )
    root = SimpleNamespace(
        id="root",
        parent_conversation_id=None,
        root_conversation_id="root",
        agent_id="agent",
        project_id=None,
        sub_agent_name=None,
        live_status="idle",
        workspace=str(tmp_path),
    )
    if specialized:
        root_spec.sub_agents[-1].os_env = OSEnvSpec(type="caller_process", cwd=str(tmp_path))
        root_spec.sub_agents[-1].executor.config["harness"] = "codex"
    sessions = {"root": root}
    created_counts: dict[str, int] = {}
    history = {}

    def list_items(session_id, **kwargs):
        items = history.get(session_id, [])
        if kwargs.get("after"):
            boundary = next(i for i, item in enumerate(items) if item.id == kwargs["after"])
            items = items[boundary + 1 :]
        if kwargs.get("type"):
            items = [item for item in items if item.type == kwargs["type"]]
        if kwargs.get("order") == "desc":
            items = list(reversed(items))
        return SimpleNamespace(data=items[: kwargs.get("limit", 1000)], has_more=False)

    conversations = SimpleNamespace(
        get_conversation=sessions.get,
        get_conversations=lambda ids: {sid: sessions[sid] for sid in ids if sid in sessions},
        list_items=list_items,
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._load_agent_spec_for_session_impl",
        lambda *a: root_spec,
    )
    monkeypatch.setattr("omnigent.onboarding.harness_install.missing_harness_cli", lambda h: None)
    monkeypatch.setattr(
        "omnigent.runner.tool_dispatch._disk_preflight_error", lambda workspace: None
    )
    monkeypatch.setattr(
        "omnigent.runner.project_governance.preflight_routes",
        lambda routes: {
            name: {**route, "readiness": {"status": "verified_catalog"}}
            for name, route in routes.items()
        },
    )
    monkeypatch.setattr(runner_app, "get_session_agent_id", lambda s: "agent")
    app = FastAPI()
    app.include_router(
        create_project_governance_router(store, conversations, SimpleNamespace()), prefix="/v1"
    )
    api = TestClient(app)
    members = [
        {
            "id": role,
            "role": role,
            "route": route,
            "supervisor_id": None,
            "scope": "",
            "charter": role,
        }
        for role, route in [("product", "a"), ("technical", "b"), ("delivery", "c")]
    ]
    members += [
        {
            "id": "backend-lead",
            "role": "manager",
            "route": "d",
            "supervisor_id": "technical",
            "scope": "src",
            "charter": "Backend lead",
        },
        {
            "id": "backend",
            "role": "worker",
            "route": "e",
            "supervisor_id": "backend-lead",
            "scope": "src/backend",
            "charter": "Implement backend",
        },
    ]
    passport = {
        k: "agreed " + k
        for k in [
            "goal",
            "outcome",
            "scope_in",
            "scope_out",
            "acceptance",
            "tools",
            "environment",
            "first_milestone",
        ]
    }
    events = []
    if specialized:
        members[-1]["task_kind"] = specialized
        members[-1]["route"] = "auto"

    async def transport(request):
        path = request.url.path
        if path.startswith("/v1/project-governance/"):
            response = api.request(
                request.method,
                path,
                content=request.content,
                headers={"content-type": "application/json"},
            )
            return httpx.Response(response.status_code, content=response.content)
        if path.endswith("/child_sessions"):
            return httpx.Response(200, json={"data": []})
        if request.method == "GET" and path.startswith("/v1/sessions/"):
            session = sessions.get(path.split("/")[-1])
            if session:
                return httpx.Response(
                    200,
                    json={**vars(session), "parent_session_id": session.parent_conversation_id},
                )
        if request.method == "POST" and path == "/v1/sessions":
            body = json.loads(request.content)
            assert "model_override" not in body
            route = body["sub_agent_name"]
            created_counts[route] = created_counts.get(route, 0) + 1
            suffix = "" if created_counts[route] == 1 else f"-{created_counts[route]}"
            child = "child-" + route + suffix
            sessions[child] = SimpleNamespace(
                id=child,
                parent_conversation_id=body["parent_session_id"],
                root_conversation_id="root",
                agent_id="agent",
                project_id=None,
                sub_agent_name=body["sub_agent_name"],
                live_status="idle",
                model_override=None,
                harness_override=None,
                workspace=body["workspace"],
                title=body["title"],
                runner_online=True,
                host_id=None,
                host_online=None,
            )
            return httpx.Response(201, json={"id": child})
        if request.method == "POST" and path.endswith("/events"):
            child = path.split("/")[-2]
            persisted = ProjectGovernanceStore(location).get_for_session(child)
            assert persisted is not None, (
                "child must be bound BEFORE it receives its first message"
            )
            actor = next(m for m in persisted["members"] if m["session_id"] == child)
            prompt = json.loads(request.content)["data"]["content"][0]["text"]
            packet = json.loads(
                prompt.split("\nProject context:\n", 1)[1].split("\nAssignment:\n", 1)[0]
            )
            if actor["role"] == "worker":
                personal = packet["worker_harness"]
                assert personal["owner"]["project"] == persisted["root_session_id"]
                assert personal["owner"]["member"] == actor["id"]
                assert personal["status"] == "ready"
                assert personal["cards"]
            else:
                assert "worker_harness" not in packet
            if specialized and actor["id"] == "backend":
                snapshot = actor["specialization"]
                assert snapshot["id"] == specialized
                reservation = next(
                    r for r in persisted["reservations"].values() if r.get("session_id") == child
                )
                assert reservation["specialization"] == snapshot
                content = json.loads(request.content)["data"]["content"]
                assert snapshot["instructions"] in content[0]["text"]
            assert actor["id"] in {m["id"] for m in members}
            events.append(json.loads(request.content))
            history.setdefault(child, []).append(
                SimpleNamespace(
                    id=f"output-{len(events)}",
                    type="message",
                    status="completed",
                    data=SimpleNamespace(role="assistant"),
                )
            )
            runner_app.unregister_subagent_work(child)
            return httpx.Response(202, json={"queued": True})
        return httpx.Response(404, json={"path": path})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(transport), base_url="http://server"
    ) as client:
        result = await execute_tool(
            tool_name="project_manage",
            arguments=json.dumps(
                {
                    "action": "start",
                    "expected_revision": 0,
                    "payload": {
                        "passport": passport,
                        "members": members,
                        "limits": {"max_active": 3, "max_dispatches": 20, "max_per_account": 1},
                    },
                }
            ),
            server_client=client,
            conversation_id="root",
            agent_spec=root_spec,
        )
        assert json.loads(result)["phase"] == "blind", result
        # This manual-delegation scenario exercises persisted pre-v2 projects.
        legacy = store.get_for_session("root")
        assert legacy.pop("delivery_protocol") == 2
        old_revision = legacy["revision"]
        legacy["revision"] += 1
        store.save(legacy, expected_revision=old_revision)

        async def manage(actor, action, payload):
            current = store.get_for_session("root")
            output = json.loads(
                await execute_tool(
                    tool_name="project_manage",
                    arguments=json.dumps(
                        {
                            "action": action,
                            "expected_revision": current["revision"],
                            "payload": payload,
                        }
                    ),
                    server_client=client,
                    conversation_id=actor,
                    agent_spec=root_spec,
                )
            )
            assert "error" not in output, output
            return output

        async def delegate(actor, member_id, prompt, *, with_inbox=True):
            current = store.get_for_session("root")

            async def resolve_root(root_id):
                assert root_id == "root"
                return root_spec

            output = json.loads(
                await execute_tool(
                    tool_name="project_delegate",
                    arguments=json.dumps(
                        {
                            "member_id": member_id,
                            "input": prompt,
                            "expected_revision": current["revision"],
                        }
                    ),
                    server_client=client,
                    conversation_id=actor,
                    agent_spec=(
                        AgentSpec(spec_version=1, spawn=True)
                        if specialized and actor == "child-d"
                        else root_spec
                    ),
                    specialization_spec_resolver=resolve_root,
                    runner_workspace=tmp_path,
                    session_inbox=asyncio.Queue() if with_inbox else None,
                )
            )
            assert output.get("status") == "launching", output
            return output

        for role, route in [("product", "a"), ("technical", "b"), ("delivery", "c")]:
            handle = await delegate("root", role, "Propose the smallest useful outcome")
            if role == "product":
                accepted = store.get_for_session("root")
                accepted_member = next(m for m in accepted["members"] if m["id"] == role)
                admission = admission_stub["acquired"][-1]
                assert admission["args"]["args"]["purpose"] == "implement"
                assert Path(admission["workspace"]).resolve() == tmp_path.resolve()
                assert admission["provider_family"] == accepted_member["provider_family"]
                assert admission["provider_account"] == accepted_member["account_key"]
                assert admission["provider_limit"] == 1
            await manage(
                "child-" + route, "propose", {"text": "My independent " + role + " proposal"}
            )
            await manage("child-" + route, "remember", {"text": "Keep the first milestone small"})
            await manage("root", "release", {"reservation_id": handle["reservation_id"]})
        assert store.get_for_session("root")["phase"] == "debate"
        assert ProjectGovernanceStore(location).get_for_session("child-a")["members"][0]["memory"]
        sessions["child-a"].runner_online = False
        for role, route in [("product", "a"), ("technical", "b"), ("delivery", "c")]:
            handle = await delegate("root", role, "Review all three proposals")
            expected_child = "child-a-2" if route == "a" else "child-" + route
            assert handle["conversation_id"] == expected_child, (
                "replace a hostless stale member, but reuse live members"
            )
            await manage(
                expected_child, "discuss", {"text": "Scope is feasible", "objection": False}
            )
            await manage("root", "release", {"reservation_id": handle["reservation_id"]})
        await manage(
            "root", "decide", {"summary": "Build the agreed first milestone", "resolutions": {}}
        )
        manager = await delegate(
            "child-b", "backend-lead", "Organize implementation", with_inbox=False
        )
        assert "child-b" in runner_app._session_inboxes_ref
        assert sessions["child-d"].parent_conversation_id == "child-b"
        assert (tmp_path / "src").is_dir(), "platform prepares a new manager workspace"
        await manage("child-b", "release", {"reservation_id": manager["reservation_id"]})
        worker = await delegate("child-d", "backend", "Implement the backend contract")
        assert sessions["child-e"].parent_conversation_id == "child-d"
        assert sessions["child-e"].workspace == str(tmp_path / "src" / "backend")
        assert (tmp_path / "src" / "backend").is_dir()
        await manage("child-d", "release", {"reservation_id": worker["reservation_id"]})
    try:
        assert len(events) == 8
        assert "Propose the smallest useful outcome" in json.dumps(events[0])
        recovered = ProjectGovernanceStore(location).get_for_session("child-a")
        assert recovered["phase"] == "ready"
        assert recovered["members"][0]["memory"] == ["Keep the first milestone small"]
        assert all(r["status"] == "released" for r in recovered["reservations"].values())
    finally:
        for child in sessions:
            runner_app.unregister_subagent_work(child)
            runner_app._session_inboxes_ref.pop(child, None)
