"""The wave-admission kernel is consulted before a child session is created (FS-WAVE-02).

``omnigent.orchestration.wave_admission`` had no caller outside its tests on
the 2026-09-10 tip. These tests pin the seam that made it binding: the runner
classifies a dispatch as a writer seat only for ``args.purpose == "implement"``
with a known workspace, refuses a second writer into an overlapping tree while
the first is live, and lets read-only and purpose-less dispatches through.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from omnigent.orchestration.wave_admission import (
    ADMITTED,
    REFUSED,
    SCOPE_HELD_BY_RUNNING_SEAT,
)
from omnigent.runner import wave_gate
from omnigent.runner.admission_client import AdmissionClientError, AdmissionLease
from omnigent.runner.tool_dispatch import _execute_subagent_tool


@pytest.fixture(autouse=True)
def _clean_registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # The disk preflight runs before the wave gate; a low-space host must
    # not turn these into tests of free space.
    monkeypatch.setenv("OMNIGENT_MIN_FREE_GIB", "0")
    wave_gate._reset_for_tests()
    bound_children: dict[str, str] = {}

    async def acquire_admission(_client: Any, **kwargs: Any) -> AdmissionLease:
        from omnigent.runner import app as runner_app

        live_children = {
            entry.child_session_id
            for entry in runner_app.list_subagent_work(kwargs["actor_session_id"])
            if entry.status in {"launching", "running", "waiting"}
        }
        decision = wave_gate.reserve_from_dispatch(
            kwargs["reservation_id"],
            seat_id=kwargs["seat_id"],
            agent_name=kwargs["agent_name"],
            harness=kwargs["harness"],
            args=kwargs["args"],
            workspace=kwargs["workspace"],
            live_child_ids=live_children,
        )
        if decision.outcome != ADMITTED:
            message = wave_gate.refusal_message(
                decision, sub_agent_name=kwargs["agent_name"]
            ).removeprefix("Error: sys_session_send ")
            raise AdmissionClientError(message)
        return AdmissionLease(kwargs["reservation_id"], kwargs["actor_session_id"])

    async def bind_admission(_client: Any, **kwargs: Any) -> None:
        wave_gate.commit_reservation(
            kwargs["reservation_id"], kwargs["child_session_id"]
        )
        bound_children[kwargs["reservation_id"]] = kwargs["child_session_id"]

    async def release_admission(_client: Any, **kwargs: Any) -> None:
        wave_gate.release_reservation(kwargs["reservation_id"])
        child = bound_children.pop(kwargs["reservation_id"], None)
        if child is not None:
            wave_gate.forget_writer(child)

    monkeypatch.setattr(
        "omnigent.runner.admission_client.acquire_admission", acquire_admission
    )
    monkeypatch.setattr("omnigent.runner.admission_client.bind_admission", bind_admission)
    monkeypatch.setattr(
        "omnigent.runner.admission_client.release_admission", release_admission
    )
    yield
    wave_gate._reset_for_tests()


class TestCanonicalScope:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("C:\\repo\\wt", "repo/wt"),
            ("/home/u/repo/wt", "home/u/repo/wt"),
            ("D:/FS-worktrees/x", "FS-worktrees/x"),
            ("relative/path", "relative/path"),
        ],
    )
    def test_paths_from_both_hosts_render_in_kernel_form(self, raw: str, expected: str) -> None:
        """
        :param raw: A workspace path as either host spells it.
        :param expected: The canonical, anchor-free scope.
        """
        assert wave_gate.canonical_scope(raw) == expected


class TestAdmitDispatch:
    def _writer(self, child: str, workspace: str, *, seat: str = "codex:codex-1") -> None:
        wave_gate.register_writer(
            child,
            seat_id=seat,
            agent_name="codex",
            provider_family="openai",
            purpose="implement",
            workspace=workspace,
        )

    def test_second_implementer_into_the_same_tree_is_refused(self) -> None:
        self._writer("child_a", "C:/repo")
        decision = wave_gate.admit_dispatch(
            seat_id="claude_code:claude_code-1",
            agent_name="claude_code",
            provider_family="anthropic",
            purpose="implement",
            workspace="C:/repo",
            live_child_ids={"child_a"},
        )
        assert decision.outcome == REFUSED
        assert decision.reason_codes == (SCOPE_HELD_BY_RUNNING_SEAT,)
        assert decision.blocking_seats == ("codex:codex-1",)

    def test_nested_tree_overlaps_too(self) -> None:
        self._writer("child_a", "C:/repo")
        decision = wave_gate.admit_dispatch(
            seat_id="pi:pi-1",
            agent_name="pi",
            provider_family="pi",
            purpose="implement",
            workspace="C:/repo/src/api",
            live_child_ids={"child_a"},
        )
        assert decision.outcome == REFUSED

    def test_a_sibling_worktree_is_a_different_scope(self) -> None:
        self._writer("child_a", "C:/repo/.polly/worktrees/a")
        decision = wave_gate.admit_dispatch(
            seat_id="pi:pi-1",
            agent_name="pi",
            provider_family="pi",
            purpose="implement",
            workspace="C:/repo/.polly/worktrees/b",
            live_child_ids={"child_a"},
        )
        assert decision.outcome == ADMITTED

    @pytest.mark.parametrize("purpose", ["review", "explore", "search", None])
    def test_read_only_and_purpose_less_dispatches_are_never_blocked(
        self, purpose: str | None
    ) -> None:
        """
        :param purpose: A non-writer purpose, or none (project governance).
        """
        self._writer("child_a", "C:/repo")
        decision = wave_gate.admit_dispatch(
            seat_id="grok:grok-1",
            agent_name="grok",
            provider_family="grok",
            purpose=purpose,
            workspace="C:/repo",
            live_child_ids={"child_a"},
        )
        assert decision.outcome == ADMITTED

    def test_a_finished_writer_releases_its_scope(self) -> None:
        """The registry follows the work registry: no live entry, no seat."""
        self._writer("child_a", "C:/repo")
        decision = wave_gate.admit_dispatch(
            seat_id="claude_code:claude_code-1",
            agent_name="claude_code",
            provider_family="anthropic",
            purpose="implement",
            workspace="C:/repo",
            live_child_ids=set(),
        )
        assert decision.outcome == ADMITTED
        assert wave_gate.running_writer_seats(set()) == []

    def test_a_writer_without_a_workspace_is_not_registered(self) -> None:
        wave_gate.register_writer(
            "child_a",
            seat_id="codex:codex-1",
            agent_name="codex",
            provider_family="openai",
            purpose="implement",
            workspace=None,
        )
        assert wave_gate.running_writer_seats({"child_a"}) == []

    def test_refusal_message_names_the_rule_and_the_holder(self) -> None:
        self._writer("child_a", "C:/repo")
        decision = wave_gate.admit_dispatch(
            seat_id="x:x-1",
            agent_name="x",
            provider_family="unknown",
            purpose="implement",
            workspace="C:/repo",
            live_child_ids={"child_a"},
        )
        message = wave_gate.refusal_message(decision, sub_agent_name="x")
        assert message.startswith("Error: sys_session_send refused to start 'x'")
        assert "SCOPE_HELD_BY_RUNNING_SEAT" in message
        assert "codex:codex-1" in message
        assert "args.workspace" in message

    def test_pending_reservation_closes_concurrent_create_window(self) -> None:
        first = wave_gate.reserve_dispatch(
            "reservation-a",
            seat_id="codex:codex-1",
            agent_name="codex",
            provider_family="openai",
            purpose="implement",
            workspace="C:/repo",
            live_child_ids=set(),
        )
        second = wave_gate.reserve_dispatch(
            "reservation-b",
            seat_id="grok:grok-1",
            agent_name="grok",
            provider_family="xai",
            purpose="implement",
            workspace="C:/repo",
            live_child_ids=set(),
        )

        assert first.outcome == ADMITTED
        assert second.outcome == REFUSED
        wave_gate.release_reservation("reservation-a")
        assert (
            wave_gate.reserve_dispatch(
                "reservation-b",
                seat_id="grok:grok-1",
                agent_name="grok",
                provider_family="xai",
                purpose="implement",
                workspace="C:/repo",
                live_child_ids=set(),
            ).outcome
            == ADMITTED
        )


# ── The seam itself: sys_session_send consults the gate before creating ──


def _spec() -> Any:
    sub = SimpleNamespace(
        name="codex",
        executor=SimpleNamespace(type="omnigent", config={"harness": "claude-sdk"}),
    )
    return SimpleNamespace(sub_agents=[sub], council_messaging=False)


def _server(seen: list[tuple[str, str]]) -> httpx.AsyncClient:
    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.url.path == "/v1/sessions/conv_parent/child_sessions":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/sessions/conv_parent":
            return httpx.Response(
                200, json={"id": "conv_parent", "agent_id": "ag_parent", "labels": {}}
            )
        if request.method == "POST" and request.url.path == "/v1/sessions":
            # Reaching the create route proves the gate admitted the seat;
            # stop the flow here rather than simulate the rest of a launch.
            return httpx.Response(500, text="stop here")
        return httpx.Response(404, json={"error": request.url.path})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://server")


async def _dispatch(
    workspace: Path, purpose: str, seen: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> str:
    from omnigent.runner import app as runner_app

    monkeypatch.setattr(runner_app, "list_subagent_work", lambda parent: [])
    async with _server(seen) as client:
        return await _execute_subagent_tool(
            {
                "agent": "codex",
                "title": "wave-test",
                "args": {"input": "do it", "purpose": purpose, "workspace": str(workspace)},
            },
            server_client=client,
            conversation_id="conv_parent",
            agent_spec=_spec(),
            session_inbox=asyncio.Queue(),
        )


@pytest.mark.asyncio
async def test_sys_session_send_refuses_a_second_implementer_before_creating_a_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.runner import app as runner_app

    wave_gate.register_writer(
        "child_live",
        seat_id="claude_code:claude_code-1",
        agent_name="claude_code",
        provider_family="anthropic",
        purpose="implement",
        workspace=tmp_path,
    )
    live_entry = SimpleNamespace(child_session_id="child_live", status="running")
    monkeypatch.setattr(runner_app, "list_subagent_work", lambda parent: [live_entry])
    seen: list[tuple[str, str]] = []

    async with _server(seen) as client:
        result = await _execute_subagent_tool(
            {
                "agent": "codex",
                "title": "wave-test",
                "args": {"input": "do it", "purpose": "implement", "workspace": str(tmp_path)},
            },
            server_client=client,
            conversation_id="conv_parent",
            agent_spec=_spec(),
            session_inbox=asyncio.Queue(),
        )

    assert result.startswith("Error: sys_session_send refused to start 'codex'")
    assert "claude_code:claude_code-1" in result
    assert ("POST", "/v1/sessions") not in seen


@pytest.mark.asyncio
async def test_sys_session_send_admits_a_reviewer_into_a_held_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read-only work never waits on a writer: the flow reaches the create route."""
    from omnigent.onboarding import harness_install
    from omnigent.runner import app as runner_app

    wave_gate.register_writer(
        "child_live",
        seat_id="claude_code:claude_code-1",
        agent_name="claude_code",
        provider_family="anthropic",
        purpose="implement",
        workspace=tmp_path,
    )
    live_entry = SimpleNamespace(child_session_id="child_live", status="running")
    monkeypatch.setattr(runner_app, "list_subagent_work", lambda parent: [live_entry])
    monkeypatch.setattr(harness_install, "missing_harness_cli", lambda harness: None)
    seen: list[tuple[str, str]] = []

    async with _server(seen) as client:
        result = await _execute_subagent_tool(
            {
                "agent": "codex",
                "title": "wave-test",
                "args": {"input": "review it", "purpose": "review", "workspace": str(tmp_path)},
            },
            server_client=client,
            conversation_id="conv_parent",
            agent_spec=_spec(),
            session_inbox=asyncio.Queue(),
        )

    assert ("POST", "/v1/sessions") in seen
    assert result.startswith("Error: failed to create child session: 500")


@pytest.mark.asyncio
async def test_sys_session_send_admits_an_implementer_when_no_writer_is_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.onboarding import harness_install

    monkeypatch.setattr(harness_install, "missing_harness_cli", lambda harness: None)
    seen: list[tuple[str, str]] = []
    result = await _dispatch(tmp_path, "implement", seen, monkeypatch)
    assert ("POST", "/v1/sessions") in seen
    assert json.dumps(result)  # an error string, but the gate let it through


def _existing_child_server(
    seen: list[tuple[str, str]], child_workspace: Path
) -> httpx.AsyncClient:
    """Return complete session snapshots for both continuation addressing modes."""

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == "/v1/sessions/conv_parent":
            return httpx.Response(
                200,
                json={"id": "conv_parent", "agent_id": "ag_parent", "labels": {}},
            )
        if (
            request.method == "GET"
            and request.url.path == "/v1/sessions/conv_parent/child_sessions"
        ):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "conv_existing",
                            "parent_session_id": "conv_parent",
                            "title": "codex:wave-test",
                            "tool": "codex",
                            "session_name": "wave-test",
                            "workspace": str(child_workspace),
                            "labels": {},
                            "busy": False,
                        }
                    ]
                },
            )
        if request.method == "GET" and request.url.path == "/v1/sessions/conv_existing":
            return httpx.Response(
                200,
                json={
                    "id": "conv_existing",
                    "parent_session_id": "conv_parent",
                    "title": "codex:wave-test",
                    "workspace": str(child_workspace),
                    "labels": {},
                    "busy": False,
                },
            )
        if request.method == "POST" and request.url.path == "/v1/sessions/conv_existing/events":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404, json={"error": request.url.path})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://server")


@pytest.mark.asyncio
@pytest.mark.parametrize("addressing", ["session_id", "named"])
async def test_existing_implementer_reacquires_its_persisted_workspace_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, addressing: str
) -> None:
    """A continuation after runner restart cannot use the parent's cwd to evade a holder."""
    from omnigent.runner import app as runner_app
    from omnigent.runner.tool_dispatch import clear_session_workspace_binding

    parent_workspace = tmp_path / "parent"
    child_workspace = tmp_path / "worker-a"
    parent_workspace.mkdir()
    child_workspace.mkdir()
    clear_session_workspace_binding("conv_existing")
    wave_gate.register_writer(
        "child_live",
        seat_id="claude_code:claude_code-1",
        agent_name="claude_code",
        provider_family="anthropic",
        purpose="implement",
        workspace=child_workspace,
    )
    live_entry = SimpleNamespace(child_session_id="child_live", status="running")
    monkeypatch.setattr(runner_app, "list_subagent_work", lambda parent: [live_entry])
    monkeypatch.setattr(runner_app, "register_child_session", lambda *args, **kwargs: None)
    seen: list[tuple[str, str]] = []
    dispatch = (
        {"session_id": "conv_existing", "args": {"input": "continue", "purpose": "implement"}}
        if addressing == "session_id"
        else {
            "agent": "codex",
            "title": "wave-test",
            "args": {"input": "continue", "purpose": "implement"},
        }
    )

    try:
        async with _existing_child_server(seen, child_workspace) as client:
            result = await _execute_subagent_tool(
                dispatch,
                server_client=client,
                conversation_id="conv_parent",
                agent_spec=_spec(),
                session_inbox=asyncio.Queue(),
                runner_workspace=parent_workspace,
            )
    finally:
        runner_app.unregister_subagent_work("conv_existing")
        clear_session_workspace_binding("conv_existing")

    assert result.startswith("Error: sys_session_send refused to start 'codex'")
    assert "claude_code:claude_code-1" in result
    assert ("POST", "/v1/sessions/conv_existing/events") not in seen


@pytest.mark.asyncio
async def test_concurrent_new_child_creates_reserve_the_scope_before_awaiting_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second create cannot pass admission while the first POST is in flight."""
    from omnigent.onboarding import harness_install
    from omnigent.runner import app as runner_app

    entered_create = asyncio.Event()
    release_create = asyncio.Event()
    create_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal create_calls
        if request.method == "GET" and request.url.path == "/v1/sessions/conv_parent":
            return httpx.Response(
                200,
                json={"id": "conv_parent", "agent_id": "ag_parent", "labels": {}},
            )
        if (
            request.method == "GET"
            and request.url.path == "/v1/sessions/conv_parent/child_sessions"
        ):
            return httpx.Response(200, json={"data": []})
        if request.method == "POST" and request.url.path == "/v1/sessions":
            create_calls += 1
            entered_create.set()
            await release_create.wait()
            return httpx.Response(500, text="stop after reservation test")
        return httpx.Response(404, json={"error": request.url.path})

    monkeypatch.setattr(runner_app, "list_subagent_work", lambda parent: [])
    monkeypatch.setattr(harness_install, "missing_harness_cli", lambda harness: None)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://server")

    async def dispatch(title: str) -> str:
        return await _execute_subagent_tool(
            {
                "agent": "codex",
                "title": title,
                "args": {
                    "input": "implement",
                    "purpose": "implement",
                    "workspace": str(tmp_path),
                },
            },
            server_client=client,
            conversation_id="conv_parent",
            agent_spec=_spec(),
            session_inbox=asyncio.Queue(),
        )

    first_task = asyncio.create_task(dispatch("first"))
    try:
        await asyncio.wait_for(entered_create.wait(), timeout=2)
        second = await asyncio.wait_for(dispatch("second"), timeout=2)
    finally:
        release_create.set()
    first = await first_task
    await client.aclose()

    assert create_calls == 1
    assert first.startswith("Error: failed to create child session: 500")
    assert second.startswith("Error: sys_session_send refused to start 'codex'")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure_mode", "first_error"),
    [
        ("transport", "ConnectError: create unavailable"),
        ("invalid_json", "unreadable JSON"),
        ("invalid_encoding", "unreadable JSON"),
    ],
)
async def test_failed_child_create_releases_its_wave_reservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
    first_error: str,
) -> None:
    """A failed create cannot leave a phantom writer holding the workspace."""
    from omnigent.onboarding import harness_install
    from omnigent.runner import app as runner_app

    create_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal create_calls
        if request.method == "GET" and request.url.path == "/v1/sessions/conv_parent":
            return httpx.Response(
                200,
                json={"id": "conv_parent", "agent_id": "ag_parent", "labels": {}},
            )
        if (
            request.method == "GET"
            and request.url.path == "/v1/sessions/conv_parent/child_sessions"
        ):
            return httpx.Response(200, json={"data": []})
        if request.method == "POST" and request.url.path == "/v1/sessions":
            create_calls += 1
            if create_calls == 1:
                if failure_mode == "transport":
                    raise httpx.ConnectError("create unavailable", request=request)
                if failure_mode == "invalid_encoding":
                    return httpx.Response(200, content=b"\xff")
                return httpx.Response(200, text="not-json")
            return httpx.Response(500, text="second dispatch reached create")
        return httpx.Response(404, json={"error": request.url.path})

    monkeypatch.setattr(runner_app, "list_subagent_work", lambda parent: [])
    monkeypatch.setattr(harness_install, "missing_harness_cli", lambda harness: None)

    async def dispatch(client: httpx.AsyncClient, title: str) -> str:
        return await _execute_subagent_tool(
            {
                "agent": "codex",
                "title": title,
                "args": {
                    "input": "implement",
                    "purpose": "implement",
                    "workspace": str(tmp_path),
                },
            },
            server_client=client,
            conversation_id="conv_parent",
            agent_spec=_spec(),
            session_inbox=asyncio.Queue(),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        first = await dispatch(client, "first")
        second = await dispatch(client, "second")

    assert first.startswith("Error: failed to create child session:")
    assert first_error in first
    assert second.startswith("Error: failed to create child session: 500")
    assert "SCOPE_HELD" not in second
    assert create_calls == 2
