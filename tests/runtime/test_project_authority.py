from types import SimpleNamespace

import pytest

from omnigent.runtime.project_authority import authorize_project_tool


@pytest.fixture
def authority(monkeypatch):
    state = {
        "root_session_id": "root",
        "members": [
            {"id": "c", "role": "product", "session_id": "council"},
            {"id": "w", "role": "worker", "session_id": "worker"},
        ],
    }
    monkeypatch.setattr(
        "omnigent.runtime.project_authority.ProjectGovernanceStore",
        lambda location: SimpleNamespace(
            get_for_session=lambda sid: None if sid == "outside" else state
        ),
    )
    return SimpleNamespace(storage_location="sqlite://")


@pytest.mark.parametrize("tool", ["Write", "NotebookEdit", "apply_patch", "unknown_write_plugin"])
def test_coordinators_cannot_mutate(authority, tool):
    assert authorize_project_tool(authority, "council", tool, {})
    assert authorize_project_tool(authority, "root", tool, {})
    assert authorize_project_tool(authority, "worker", "sys_os_read", {}) is None


def test_quality_specialization_cannot_write_even_with_bound_project_wide_scope(
    tmp_path, monkeypatch
):
    from omnigent.orchestration.specializations import resolve_profile

    state = {
        "root_session_id": "root",
        "phase": "ready",
        "members": [
            {
                "id": "w",
                "role": "worker",
                "session_id": "w",
                "scope": ".",
                "specialization": resolve_profile("quality").snapshot(),
            }
        ],
        "reservations": {"r": {"member_id": "w", "session_id": "w", "status": "bound"}},
    }
    monkeypatch.setattr(
        "omnigent.runtime.project_authority.ProjectGovernanceStore",
        lambda _: SimpleNamespace(get_for_session=lambda _: state),
    )
    source = SimpleNamespace(
        storage_location="sqlite://",
        get_conversation=lambda _: SimpleNamespace(workspace=str(tmp_path)),
    )
    conv = SimpleNamespace(workspace=str(tmp_path))
    assert authorize_project_tool(
        source, "w", "Write", {"file_path": "source.py"}, conversation=conv
    )
    assert (
        authorize_project_tool(
            source, "w", "sys_os_read", {"path": "source.py"}, conversation=conv
        )
        is None
    )


@pytest.mark.parametrize(
    "tool",
    ["sys_session_send", "sys_session_create", "sys_call_async", "Agent", "Task", "spawn_agent"],
)
def test_managed_workers_cannot_bypass_hierarchy(authority, tool):
    assert authorize_project_tool(authority, "worker", tool, {})
    assert authorize_project_tool(authority, "outside", tool, {}) is None


def test_alias_nested_call_and_retired_binding(authority):
    assert authorize_project_tool(authority, "council", "mcp__omnigent__sys_os_write", {})
    assert authorize_project_tool(
        authority, "council", "use_tool", {"tool_name": "Write", "arguments": {}}
    )
    assert authorize_project_tool(authority, "retired", "project_manage", {})
    assert authorize_project_tool(authority, "council", "project_manage", {}) is None
    assert authorize_project_tool(authority, "council", "sys_os_read", {}) is None
    assert authorize_project_tool(authority, "council", "Bash", {"command": "git status"}) is None
    assert authorize_project_tool(authority, "council", "Bash", {"command": "echo broken > file"})


def test_unbound_descendant_is_managed_before_binding(authority):
    assert authorize_project_tool(
        authority,
        "outside",
        "Write",
        {},
        conversation=SimpleNamespace(root_conversation_id="root"),
    )


def test_blind_members_cannot_read_peer_transcripts(monkeypatch):
    state = {
        "root_session_id": "root",
        "phase": "blind",
        "members": [{"id": "a", "role": "product", "session_id": "a"}],
    }
    monkeypatch.setattr(
        "omnigent.runtime.project_authority.ProjectGovernanceStore",
        lambda _: SimpleNamespace(get_for_session=lambda _: state),
    )
    source = SimpleNamespace(storage_location="sqlite://")
    for name in ("sys_session_get_history", "sys_read_inbox", "sys_council_send"):
        assert authorize_project_tool(source, "a", name, {"conversation_id": "other"})
        assert authorize_project_tool(source, "root", name, {"conversation_id": "other"}) is None
    assert (
        authorize_project_tool(source, "a", "sys_session_get_history", {"conversation_id": "a"})
        is None
    )


def test_worker_writes_confined_and_commands_fail_closed(tmp_path, monkeypatch):
    root = tmp_path / "project"
    owned = root / "src"
    owned.mkdir(parents=True)
    state = {
        "root_session_id": "root",
        "phase": "ready",
        "members": [{"id": "w", "role": "worker", "session_id": "w", "scope": "src"}],
        "reservations": {"work": {"member_id": "w", "session_id": "w", "status": "bound"}},
    }
    monkeypatch.setattr(
        "omnigent.runtime.project_authority.ProjectGovernanceStore",
        lambda _: SimpleNamespace(get_for_session=lambda _: state),
    )
    source = SimpleNamespace(
        storage_location="sqlite://",
        get_conversation=lambda _: SimpleNamespace(workspace=str(root)),
    )
    conv = SimpleNamespace(workspace=str(owned))
    assert (
        authorize_project_tool(source, "w", "Write", {"file_path": "good.py"}, conversation=conv)
        is None
    )
    assert authorize_project_tool(
        source, "w", "Write", {"file_path": "../bad.py"}, conversation=conv
    )
    assert authorize_project_tool(
        source, "w", "Bash", {"command": "python build.py"}, conversation=conv
    )
    assert (
        authorize_project_tool(source, "w", "Bash", {"command": "git status"}, conversation=conv)
        is None
    )
    assert authorize_project_tool(
        source,
        "w",
        "apply_patch",
        {"patch": "*** Begin Patch\n*** Add File: ../bad.py\n+x\n*** End Patch"},
        conversation=conv,
    )
    assert authorize_project_tool(
        source,
        "w",
        "apply_patch",
        {"changes": [{"path": "good.py"}, {"path": "../bad.py"}]},
        conversation=conv,
    )
    assert (
        authorize_project_tool(
            source,
            "w",
            "apply_patch",
            {"patch": "*** Begin Patch\n*** Add File: good.py\n+x\n*** End Patch"},
            conversation=conv,
        )
        is None
    )


def test_foreign_host_lexical_ownership_preserves_wsl_edits(monkeypatch):
    from pathlib import Path

    if Path("/home/user/project").is_absolute():
        pytest.skip("Foreign POSIX path test runs on Windows server")
    state = {
        "root_session_id": "root",
        "phase": "ready",
        "members": [{"id": "w", "role": "worker", "session_id": "w", "scope": "src"}],
        "reservations": {"work": {"member_id": "w", "session_id": "w", "status": "bound"}},
    }
    monkeypatch.setattr(
        "omnigent.runtime.project_authority.ProjectGovernanceStore",
        lambda _: SimpleNamespace(get_for_session=lambda _: state),
    )
    source = SimpleNamespace(
        storage_location="sqlite://",
        get_conversation=lambda _: SimpleNamespace(workspace="/home/user/project"),
    )
    conv = SimpleNamespace(workspace="/home/user/project/src")
    assert (
        authorize_project_tool(
            source, "w", "Write", {"file_path": "feature.py"}, conversation=conv
        )
        is None
    )
    assert authorize_project_tool(
        source, "w", "Write", {"file_path": "/home/user/project/other.py"}, conversation=conv
    )
    assert authorize_project_tool(
        source, "w", "Write", {"file_path": "../../other.py"}, conversation=conv
    )


def test_released_worker_cannot_write_during_integration(tmp_path, monkeypatch):
    owned = tmp_path / "src"
    owned.mkdir()
    state = {
        "root_session_id": "root",
        "phase": "ready",
        "members": [{"id": "w", "role": "worker", "session_id": "w", "scope": "src"}],
        "reservations": {"work": {"member_id": "w", "session_id": "w", "status": "bound"}},
    }
    monkeypatch.setattr(
        "omnigent.runtime.project_authority.ProjectGovernanceStore",
        lambda _: SimpleNamespace(get_for_session=lambda _: state),
    )
    source = SimpleNamespace(
        storage_location="sqlite://",
        get_conversation=lambda _: SimpleNamespace(workspace=str(tmp_path)),
    )
    conv = SimpleNamespace(workspace=str(owned))
    assert (
        authorize_project_tool(source, "w", "Write", {"file_path": "good.py"}, conversation=conv)
        is None
    )
    state["reservations"]["work"]["status"] = "released"
    state["reservations"]["integration"] = {
        "member_id": "integrator",
        "session_id": "integration",
        "status": "bound",
    }
    assert authorize_project_tool(
        source, "w", "Write", {"file_path": "late.py"}, conversation=conv
    )
    assert (
        authorize_project_tool(source, "w", "Read", {"file_path": "good.py"}, conversation=conv)
        is None
    )


@pytest.mark.asyncio
async def test_native_hook_denies_before_no_agent_fastpath(authority, monkeypatch):
    import httpx
    from fastapi import APIRouter, FastAPI

    from omnigent.server.routes import sessions
    from omnigent.server.routes.sessions import routes_hooks

    async def access(*args):
        return SimpleNamespace(level=None, conversation=SimpleNamespace(agent_id=None))

    monkeypatch.setattr(routes_hooks, "_require_access_and_level", access)
    monkeypatch.setattr(sessions, "_get_user_id", lambda *args: "test-user")
    router = APIRouter()
    routes_hooks.register_hooks_routes(router, conversation_store=authority, agent_store=None)
    app = FastAPI()
    app.include_router(router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for session_id, expected in (
            ("council", "POLICY_ACTION_DENY"),
            ("outside", "POLICY_ACTION_UNSPECIFIED"),
        ):
            response = await client.post(
                f"/sessions/{session_id}/policies/evaluate",
                json={
                    "event": {
                        "type": "PHASE_TOOL_CALL",
                        "data": {
                            "name": "Write",
                            "arguments": {"file_path": "src.py", "content": "bad"},
                        },
                    }
                },
            )
            assert response.status_code == 200, response.text
            assert response.json()["result"] == expected


@pytest.mark.asyncio
async def test_relay_denies_before_spec_lookup(authority):
    from omnigent.server.routes._sessions.orchestration import _evaluate_tool_call_policy

    result = await _evaluate_tool_call_policy(
        "council",
        SimpleNamespace(agent_id=None),
        SimpleNamespace(data={"name": "apply_patch", "arguments": "{}"}),
        authority,
        None,
        None,
    )
    assert result["verdict"] == "deny"
