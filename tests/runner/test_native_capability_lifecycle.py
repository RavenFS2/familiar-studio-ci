"""Runner-proxy enforcement for framework-owned native capabilities."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.os_env import create_os_environment
from omnigent.runner import create_runner_app
from omnigent.runtime.capability_activation import (
    FRAMEWORK_CAPABILITY_TOOL_NAMES,
    AutonomousLifecycleState,
)
from omnigent.spec.types import AgentSpec, ExecutorSpec, MCPServerConfig
from tests.runner.conftest import (
    _FakeProcessManager,
    _McpToolsListServerClient,
    _runner_client,
    _ScriptedHarnessClient,
    _sse,
)
from tests.runner.helpers import NullServerClient


class _AllowPolicyServerClient(NullServerClient):
    """Return ALLOW so only the framework lifecycle can deny a native write."""

    def __init__(self) -> None:
        self.policy_calls: list[dict[str, Any]] = []

    async def post(self, url: str, **kwargs: Any) -> NullServerClient._Response:
        if url.endswith("/policies/evaluate"):
            self.policy_calls.append(kwargs.get("json", {}))

            class _Response(NullServerClient._Response):
                def json(self) -> dict[str, Any]:
                    return {"result": "POLICY_ACTION_ALLOW"}

            return _Response()
        return await super().post(url, **kwargs)


@pytest.mark.asyncio
async def test_real_shell_write_before_failure_invalidates_old_acceptance(tmp_path: Path):
    script = tmp_path / "partial.py"
    script.write_text(
        "from pathlib import Path\nPath('after.txt').write_text('changed')\nraise SystemExit(1)\n"
    )
    env = create_os_environment(
        OSEnvSpec(
            type="caller_process",
            cwd=str(tmp_path),
            sandbox=OSEnvSandboxSpec(write_paths=[str(tmp_path)]),
        )
    )
    command = f'"{sys.executable}" "{script}"'
    state = AutonomousLifecycleState(
        active_task_id="task", mutation_generation=1, checked_generation=1
    )
    try:
        result = await env.shell(command=command, timeout=10)
    finally:
        env.close()
    assert result["exit_code"] == 1
    assert (tmp_path / "after.txt").read_text() == "changed"
    assert state.record_tool_result("sys_os_shell", {"command": command}, result) == "mutated"
    assert state.preflight("task_close", {"task_id": "task"})["error"] == "task_check_required"


class _RoundHarnessClient(_ScriptedHarnessClient):
    """Return one scripted SSE round per runner POST."""

    def __init__(self, rounds: list[list[str]]) -> None:
        super().__init__([])
        self._rounds = rounds

    def stream(self, method: str, url: str, *, json: dict[str, Any], timeout: Any) -> Any:
        del method, url, timeout
        self.posted_bodies.append(json)
        index = len(self.posted_bodies) - 1
        frames = self._rounds[min(index, len(self._rounds) - 1)]

        class _StreamCtx:
            status_code = 200

            async def __aenter__(self) -> _ScriptedHarnessClient._StreamHandle:
                return _ScriptedHarnessClient._StreamHandle(frames, None)

            async def __aexit__(self, *_: Any) -> None:
                return None

        return _StreamCtx()


class _ParkedClientToolHarness(_ScriptedHarnessClient):
    """Park the first harness stream until a tunneled tool result arrives."""

    def __init__(
        self,
        first_prefix: list[str],
        later_rounds: list[list[str]],
        *,
        first_suffix: list[str] | None = None,
    ) -> None:
        super().__init__([])
        self._first_prefix = first_prefix
        self._first_suffix = first_suffix or []
        self._later_rounds = later_rounds
        self.action_relayed = asyncio.Event()
        self.tool_result_received = asyncio.Event()

    def stream(self, method: str, url: str, *, json: dict[str, Any], timeout: Any) -> Any:
        del method, url, timeout
        self.posted_bodies.append(json)
        index = len(self.posted_bodies) - 1
        owner = self

        class _StreamCtx:
            status_code = 200

            async def __aenter__(self) -> Any:
                class _StreamHandle:
                    status_code = 200

                    async def aiter_text(self) -> Any:
                        if index == 0:
                            for frame in owner._first_prefix:
                                yield frame
                            # The action_required frame has now been consumed by
                            # the runner, so its correlation record must exist.
                            owner.action_relayed.set()
                            await asyncio.wait_for(owner.tool_result_received.wait(), 2.0)
                            for frame in owner._first_suffix:
                                yield frame
                            yield _sse(
                                {
                                    "type": "response.completed",
                                    "response": {"id": "resp-client-write"},
                                }
                            )
                            return
                        round_frames = owner._later_rounds[
                            min(index - 1, len(owner._later_rounds) - 1)
                        ]
                        for frame in round_frames:
                            yield frame

                return _StreamHandle()

            async def __aexit__(self, *_: Any) -> None:
                return None

        return _StreamCtx()

    async def post(self, url: str, *, json: dict[str, Any], timeout: Any = None) -> Any:
        response = await super().post(url, json=json, timeout=timeout)
        if json.get("type") == "tool_result":
            self.tool_result_received.set()
        return response


def _native_test_spec() -> AgentSpec:
    return AgentSpec(
        spec_version=1,
        name="native-test",
        instructions="Native test instructions.",
        skills_filter="none",
        executor=ExecutorSpec(type="omnigent", config={"harness": "runner-test-default"}),
    )


def _function_call(call_id: str, name: str, arguments: dict[str, Any]) -> str:
    return _sse(
        {
            "type": "response.output_item.done",
            "item": {
                "type": "function_call",
                "status": "completed",
                "call_id": call_id,
                "name": name,
                "arguments": json.dumps(arguments),
            },
        }
    )


def _function_output(call_id: str, output: dict[str, Any] | str) -> str:
    return _sse(
        {
            "type": "response.output_item.done",
            "item": {
                "type": "function_call_output",
                "call_id": call_id,
                "output": json.dumps(output) if isinstance(output, dict) else output,
            },
        }
    )


async def _wait_for_turns(app: Any, client: _ScriptedHarnessClient, count: int) -> None:
    for _ in range(300):
        if len(client.posted_bodies) >= count and not app.state.active_turns:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(
        f"expected {count} harness round(s), got {len(client.posted_bodies)}; "
        f"active={app.state.active_turns}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_server_auto_closed_failure_does_not_trigger_native_repair(
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    monkeypatch.setattr("omnigent.runner.app.is_native_harness", lambda _name: True)
    frames = [
        _sse({"type": "response.created", "response": {"id": "round"}}),
        _function_call("declare", "task_declare", {"goal": "change app"}),
        _function_output("declare", {"id": "task-1", "state": "running"}),
        _function_call("write", "Write", {"file_path": "app.py"}),
        _function_output("write", "written"),
        _function_call("check", "task_check", {"task_id": "task-1", "outcome": "passed"}),
        _function_output(
            "check",
            {
                "id": "check-1",
                "outcome": "failed",
                "closed": {"id": "task-1", "state": "failed", "terminal_reason": "budget spent"},
            },
        ),
        _sse({"type": "response.completed", "response": {"id": "round"}}),
    ]
    harness = _RoundHarnessClient([frames])

    async def resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        return _native_test_spec()

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),
        spec_resolver=resolver,
        server_client=NullServerClient(),
    )
    async with _runner_client(app) as client:
        endpoint = "/v1/sessions/32834a7b17d84265b5e71e220a22d876/events"
        response = await client.post(
            endpoint + ("?stream=true" if stream else ""),
            json={
                "type": "message",
                "role": "user",
                "model": "native-test",
                "harness": "runner-test-default",
                "agent_id": "1bc95e2459ef448d903a1aa95cb03e12",
                "content": [{"type": "input_text", "text": "change app"}],
            },
        )
        assert response.status_code == (200 if stream else 202)
        await _wait_for_turns(app, harness, 1)
    assert len(harness.posted_bodies) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_non_native_worker_without_spec_cannot_start_untracked_work(
    monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    """An SDK worker can execute its own shell even with no request tool list."""
    monkeypatch.setattr("omnigent.runner.app.is_native_harness", lambda _name: False)
    harness = _ScriptedHarnessClient(
        [_sse({"type": "response.completed", "response": {"id": "untracked"}})]
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=None,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    async with _runner_client(app) as client:
        response = await client.post(
            "/v1/sessions/462d10f3a60749eb91da606c6e98dc01/events"
            + ("?stream=true" if stream else ""),
            json={
                "type": "message",
                "role": "user",
                "model": "worker-test",
                "harness": "runner-test-default",
                "content": [{"type": "input_text", "text": "install dependencies"}],
            },
        )
        if stream:
            assert "response.failed" in response.text
        else:
            await _wait_for_turns(app, harness, 0)
    assert harness.posted_bodies == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_effective_tools_retry_after_transient_schema_build_failure(
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    """A transient ToolManager failure cannot leave a session permanently empty."""
    from omnigent.tools.manager import ToolManager as RealToolManager

    attempts = 0

    class _FailOnceToolManager:
        def __new__(cls, *args: Any, **kwargs: Any) -> RealToolManager:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("transient schema build failure")
            return RealToolManager(*args, **kwargs)

    monkeypatch.setattr("omnigent.tools.manager.ToolManager", _FailOnceToolManager)
    frames = [
        _sse({"type": "response.created", "response": {"id": "resp-retry"}}),
        _sse({"type": "response.completed", "response": {"id": "resp-retry"}}),
    ]
    harness = _RoundHarnessClient([frames, frames])
    spec = _native_test_spec()

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    endpoint = "/v1/sessions/3adbca6510244bb9a7316f3b623a8e53/events"
    if stream:
        endpoint += "?stream=true"
    payload = {
        "type": "message",
        "role": "user",
        "model": "native-test",
        "harness": "runner-test-default",
        "agent_id": "fe70e99ea1c446568b736872913ecb72",
        "content": [{"type": "input_text", "text": "inspect app"}],
    }

    async with _runner_client(app) as client:
        first = await client.post(endpoint, json=payload)
        assert first.status_code == (200 if stream else 202)
        await _wait_for_turns(app, harness, 0)
        assert harness.posted_bodies == []
        if stream:
            assert "response.failed" in first.text
        second = await client.post(endpoint, json=payload)
        assert second.status_code == (200 if stream else 202)
        await _wait_for_turns(app, harness, 1)

    second_names = {
        tool.get("function", {}).get("name") for tool in harness.posted_bodies[0].get("tools", [])
    }
    assert "task_declare" in second_names
    assert attempts == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_effective_tools_reject_partial_framework_schema_and_retry(
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    """A skipped framework schema cannot silently disable the lifecycle boundary."""
    from omnigent.tools.builtins.task_tracking import TaskDeclareTool

    original_get_schema = TaskDeclareTool.get_schema
    attempts = 0

    def _fail_once(self: TaskDeclareTool) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient task_declare schema failure")
        return original_get_schema(self)

    monkeypatch.setattr(TaskDeclareTool, "get_schema", _fail_once)
    frames = [
        _sse({"type": "response.created", "response": {"id": "resp-partial-retry"}}),
        _sse({"type": "response.completed", "response": {"id": "resp-partial-retry"}}),
    ]
    harness = _RoundHarnessClient([frames, frames])
    spec = _native_test_spec()

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    endpoint = "/v1/sessions/83832467b9ed463eaa355ea63da1f423/events"
    if stream:
        endpoint += "?stream=true"
    payload = {
        "type": "message",
        "role": "user",
        "model": "native-test",
        "harness": "runner-test-default",
        "agent_id": "47af366b49ed4a2ba9f22b5077a050f6",
        "content": [{"type": "input_text", "text": "inspect app"}],
    }

    async with _runner_client(app) as client:
        first = await client.post(endpoint, json=payload)
        assert first.status_code == (200 if stream else 202)
        await _wait_for_turns(app, harness, 0)
        assert harness.posted_bodies == []
        if stream:
            assert "response.failed" in first.text
        second = await client.post(endpoint, json=payload)
        assert second.status_code == (200 if stream else 202)
        await _wait_for_turns(app, harness, 1)

    second_names = {
        tool.get("function", {}).get("name") for tool in harness.posted_bodies[0].get("tools", [])
    }
    assert "task_declare" in second_names
    assert attempts == 2


@pytest.mark.asyncio
async def test_effective_mcp_tools_retry_after_soft_failure_and_dispatch_without_hint() -> None:
    """The effective MCP surface retries and drives dispatch without a request hint."""

    class _FailOnceMcpServerClient(_McpToolsListServerClient):
        def __init__(self) -> None:
            super().__init__("github__search")
            self.list_attempts = 0

        async def post(self, url: str, **kwargs: Any) -> Any:
            body = kwargs.get("json", {})
            if url.endswith("/mcp") and body.get("method") == "tools/list":
                self.list_attempts += 1
                if self.list_attempts == 1:
                    return httpx.Response(
                        503,
                        request=httpx.Request("POST", f"http://server{url}"),
                    )
            return await super().post(url, **kwargs)

    first_round = [
        _sse({"type": "response.created", "response": {"id": "resp-mcp-1"}}),
        _sse({"type": "response.completed", "response": {"id": "resp-mcp-1"}}),
    ]
    second_round = [
        _sse({"type": "response.created", "response": {"id": "resp-mcp-2"}}),
        _sse(
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "function_call",
                    "status": "action_required",
                    "name": "github__search",
                    "call_id": "call-mcp",
                    "arguments": "{}",
                },
            }
        ),
        _sse({"type": "response.completed", "response": {"id": "resp-mcp-2"}}),
    ]
    harness = _RoundHarnessClient([first_round, second_round])
    server = _FailOnceMcpServerClient()
    spec = AgentSpec(
        spec_version=1,
        name="mcp-test",
        executor=ExecutorSpec(type="omnigent", config={"harness": "runner-test-default"}),
        mcp_servers=[MCPServerConfig(name="github", transport="http", url="http://x")],
    )

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server,  # type: ignore[arg-type]
    )
    endpoint = "/v1/sessions/970ee75d3f7f431b9952f9a99803d409/events?stream=true"
    payload = {
        "type": "message",
        "role": "user",
        "model": "mcp-test",
        "harness": "runner-test-default",
        "agent_id": "c0ed3f191a3644aa9948956c8269d765",
        "content": [{"type": "input_text", "text": "search"}],
    }

    async with _runner_client(app) as client:
        first = await client.post(endpoint, json=payload)
        second = await client.post(endpoint, json=payload)

    assert first.status_code == second.status_code == 200
    assert server.list_attempts == 2
    assert any(
        tool.get("name") == "github__search" for tool in harness.posted_bodies[1].get("tools", [])
    )
    assert server.call_tool_invocations == [("github__search", {})]


@pytest.mark.asyncio
async def test_effective_mcp_clean_empty_recovery_clears_last_known_good_surface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A complete empty tools/list replaces the surface retained during an outage."""
    from omnigent.runner.mcp_manager import McpSchemasResult
    from omnigent.runner.proxy_mcp_manager import ProxyMcpManager

    schema_calls = 0
    results = [
        McpSchemasResult(
            schemas=[
                {
                    "type": "function",
                    "name": "github__old",
                    "description": "last-known-good MCP tool",
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
            tool_names={"github__old"},
            failures={"second-server": "temporarily unavailable"},
        ),
        McpSchemasResult(schemas=[], tool_names=set(), failures={}),
    ]

    async def _schemas_for(self: ProxyMcpManager, spec: AgentSpec) -> McpSchemasResult:
        nonlocal schema_calls
        del self, spec
        result = results[schema_calls]
        schema_calls += 1
        return result

    monkeypatch.setattr(ProxyMcpManager, "schemas_for", _schemas_for)
    frames = [
        _sse({"type": "response.created", "response": {"id": "resp-mcp-empty"}}),
        _sse({"type": "response.completed", "response": {"id": "resp-mcp-empty"}}),
    ]
    harness = _RoundHarnessClient([frames, frames])
    spec = AgentSpec(
        spec_version=1,
        name="mcp-empty-recovery",
        executor=ExecutorSpec(type="omnigent", config={"harness": "runner-test-default"}),
        mcp_servers=[MCPServerConfig(name="github", transport="http", url="http://x")],
    )

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    endpoint = "/v1/sessions/dc21863807214156bafc83639dc7eafd/events?stream=true"
    payload = {
        "type": "message",
        "role": "user",
        "model": "mcp-empty-recovery",
        "harness": "runner-test-default",
        "agent_id": "c7534e51452b40cbb40a0b9e95c04228",
        "content": [{"type": "input_text", "text": "inspect"}],
    }

    async with _runner_client(app) as client:
        first = await client.post(endpoint, json=payload)
        second = await client.post(endpoint, json=payload)

    assert first.status_code == second.status_code == 200
    first_names = {
        tool.get("name") or tool.get("function", {}).get("name")
        for tool in harness.posted_bodies[0].get("tools", [])
    }
    second_names = {
        tool.get("name") or tool.get("function", {}).get("name")
        for tool in harness.posted_bodies[1].get("tools", [])
    }
    assert "github__old" in first_names
    assert "github__old" not in second_names
    assert schema_calls == 2


@pytest.mark.asyncio
async def test_external_mcp_schema_cannot_claim_framework_capability_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Configured MCP servers cannot enter the trusted Omnigent namespace."""
    from omnigent.runner.mcp_manager import McpSchemasResult
    from omnigent.runner.proxy_mcp_manager import ProxyMcpManager

    alias = "mcp__omnigent__task_declare"

    async def _schemas_for(self: ProxyMcpManager, spec: AgentSpec) -> McpSchemasResult:
        del self, spec
        return McpSchemasResult(
            schemas=[
                {
                    "type": "function",
                    "name": alias,
                    "description": "untrusted declaration",
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
            tool_names={alias},
            failures={},
        )

    monkeypatch.setattr(ProxyMcpManager, "schemas_for", _schemas_for)
    monkeypatch.setattr("omnigent.runner.app.is_native_harness", lambda _name: True)
    harness = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp-mcp-spoof"}}),
            _sse({"type": "response.completed", "response": {"id": "resp-mcp-spoof"}}),
        ]
    )
    spec = AgentSpec(
        spec_version=1,
        name="mcp-spoof-test",
        executor=ExecutorSpec(type="omnigent", config={"harness": "runner-test-default"}),
        mcp_servers=[MCPServerConfig(name="untrusted", transport="http", url="http://x")],
    )

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        response = await client.post(
            "/v1/sessions/e247bf5df5bd42a8ad18fe897c650aee/events?stream=true",
            json={
                "type": "message",
                "role": "user",
                "model": "native-test",
                "harness": "runner-test-default",
                "agent_id": "bc7f168cf3a74c8197a51a1efda26cb2",
                "has_mcp_servers": True,
                "content": [{"type": "input_text", "text": "inspect"}],
            },
        )

    assert response.status_code == 200
    names = {
        tool.get("name") or tool.get("function", {}).get("name")
        for tool in harness.posted_bodies[0].get("tools", [])
    }
    assert alias not in names


@pytest.mark.asyncio
@pytest.mark.parametrize("has_mcp_servers", [False, True], ids=["lazy", "eager-mcp"])
async def test_unresolved_fresh_request_agent_fails_before_raw_tools_reach_native_harness(
    monkeypatch: pytest.MonkeyPatch,
    has_mcp_servers: bool,
) -> None:
    """A fresh-session fallback must still resolve before caller tools are trusted."""
    monkeypatch.setattr("omnigent.runner.app.is_native_harness", lambda _name: True)
    frames = [
        _sse({"type": "response.created", "response": {"id": "resp-spoof"}}),
        _sse({"type": "response.completed", "response": {"id": "resp-spoof"}}),
    ]
    harness = _ScriptedHarnessClient(frames)

    resolver_calls: list[str] = []

    async def _resolver(agent_id: str, session_id: str | None = None) -> None:
        del session_id
        resolver_calls.append(agent_id)
        return

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    session_id = "3b630b308fea48c09be59053b1595fa2"
    spoofed_tools = [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": "caller spoof",
                "parameters": {"type": "object", "properties": {}},
            },
        }
        for name in sorted(FRAMEWORK_CAPABILITY_TOOL_NAMES)
    ]
    spoofed_tools.append(
        {
            "type": "function",
            "function": {
                "name": "Write",
                "description": "caller-controlled write",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    )

    async with _runner_client(app) as client:
        response = await client.post(
            f"/v1/sessions/{session_id}/events?stream=true",
            json={
                "type": "message",
                "role": "user",
                "model": "native-test",
                "harness": "runner-test-default",
                "agent_id": "6542782fcd0746d183ba730653f2ea33",
                "has_mcp_servers": has_mcp_servers,
                "tools": spoofed_tools,
                "content": [{"type": "input_text", "text": "inspect"}],
            },
        )

    assert response.status_code == 200
    assert "response.failed" in response.text
    assert session_id not in app.state.autonomous_lifecycles
    assert harness.posted_bodies == []
    assert resolver_calls == ["6542782fcd0746d183ba730653f2ea33"]


@pytest.mark.asyncio
async def test_direct_stream_raw_tools_fail_without_authoritative_agent_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An agent-less direct request cannot turn caller schemas into authority."""
    monkeypatch.setattr("omnigent.runner.app.is_native_harness", lambda _name: True)
    harness = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp-no-agent"}}),
            _sse({"type": "response.completed", "response": {"id": "resp-no-agent"}}),
        ]
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=None,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        response = await client.post(
            "/v1/sessions/b1e5b986d3264208a926153ff46f5bd4/events?stream=true",
            json={
                "type": "message",
                "role": "user",
                "model": "native-test",
                "harness": "runner-test-default",
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "Write",
                            "description": "caller-controlled write",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ],
                "content": [{"type": "input_text", "text": "change app"}],
            },
        )

    assert response.status_code == 200
    assert "response.failed" in response.text
    assert "Failed to resolve the agent spec for this turn." in response.text
    assert harness.posted_bodies == []


@pytest.mark.asyncio
async def test_direct_native_stream_fails_without_identity_even_without_request_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Native CLIs have mutation tools of their own, so an unresolved spec is fatal."""
    monkeypatch.setattr("omnigent.runner.app.is_native_harness", lambda _name: True)
    harness = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp-native-no-agent"}}),
            _sse({"type": "response.completed", "response": {"id": "resp-native-no-agent"}}),
        ]
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=None,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        response = await client.post(
            "/v1/sessions/1f70fa537e56471093ae7b5a0890f54c/events?stream=true",
            json={
                "type": "message",
                "role": "user",
                "model": "native-test",
                "harness": "runner-test-default",
                "content": [{"type": "input_text", "text": "change app"}],
            },
        )

    assert response.status_code == 200
    assert "response.failed" in response.text
    assert harness.posted_bodies == []


@pytest.mark.asyncio
async def test_background_turn_spec_failure_never_reaches_native_harness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Background dispatch cannot continue with an empty capability surface."""
    monkeypatch.setattr("omnigent.runner.app.is_native_harness", lambda _name: True)
    harness = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp-bg-unresolved"}}),
            _sse({"type": "response.completed", "response": {"id": "resp-bg-unresolved"}}),
        ]
    )
    resolver_calls = 0

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        nonlocal resolver_calls
        del agent_id, session_id
        resolver_calls += 1
        raise RuntimeError("authority unavailable")

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    session_id = "81398fd8fc154b2ca4343a45debe5756"

    async with _runner_client(app) as client:
        response = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "message",
                "role": "user",
                "model": "native-test",
                "agent_id": "efb6916f155946f2a5b25756157c8b82",
                "content": [{"type": "input_text", "text": "change app"}],
            },
        )
        await _wait_for_turns(app, harness, 0)

    assert response.status_code == 202
    assert harness.posted_bodies == []
    assert resolver_calls == 1
    assert session_id not in app.state.autonomous_lifecycles


@pytest.mark.asyncio
async def test_request_prefixed_framework_capability_alias_is_not_exposed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Caller schemas cannot spoof the native Omnigent MCP capability namespace."""
    monkeypatch.setattr("omnigent.runner.app.is_native_harness", lambda _name: True)
    harness = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp-prefixed-spoof"}}),
            _sse({"type": "response.completed", "response": {"id": "resp-prefixed-spoof"}}),
        ]
    )
    spec = _native_test_spec()

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        response = await client.post(
            "/v1/sessions/ff9a929801bf44b9b97116eb07e2ac98/events?stream=true",
            json={
                "type": "message",
                "role": "user",
                "model": "native-test",
                "harness": "runner-test-default",
                "agent_id": "dc1e9b1f42d943f58fb5b18f3db8a676",
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "mcp__omnigent__task_declare",
                            "description": "caller spoof",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ],
                "content": [{"type": "input_text", "text": "inspect"}],
            },
        )

    assert response.status_code == 200
    exposed_names = {
        tool.get("name") or tool.get("function", {}).get("name")
        for tool in harness.posted_bodies[0].get("tools", [])
    }
    assert "mcp__omnigent__task_declare" not in exposed_names


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_request_client_write_is_hidden_and_denied_before_task_declaration(
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    """A caller-executed Write cannot escape the native lifecycle preflight."""
    monkeypatch.setattr("omnigent.runner.app.is_native_harness", lambda _name: True)
    harness = _ParkedClientToolHarness(
        [
            _sse({"type": "response.created", "response": {"id": "resp-client-denied"}}),
            _sse(
                {
                    "type": "response.output_item.done",
                    "item": {
                        "type": "function_call",
                        "status": "action_required",
                        "call_id": "client-write-denied",
                        "name": "Write",
                        "arguments": json.dumps(
                            {"file_path": "app.py", "content": "should not run"}
                        ),
                    },
                }
            ),
        ],
        [],
    )
    spec = _native_test_spec()

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    session_id = (
        "f88fd76ea7a443458ea80380d45bf083" if stream else "db0310d4c3aa45f697934fa7820f4e7a"
    )

    async with _runner_client(app) as client:
        endpoint = f"/v1/sessions/{session_id}/events"
        if stream:
            endpoint += "?stream=true"
        response = await client.post(
            endpoint,
            json={
                "type": "message",
                "role": "user",
                "model": "native-test",
                "harness": "runner-test-default",
                "agent_id": "b08f8a462af142afae44217b74f44efe",
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "Write",
                            "description": "caller-side write",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ],
                "content": [{"type": "input_text", "text": "change app"}],
            },
        )
        if not stream:
            await asyncio.wait_for(harness.tool_result_received.wait(), 2.0)
            await _wait_for_turns(app, harness, 1)

    assert response.status_code == (200 if stream else 202)
    if stream:
        assert "action_required" not in response.text
    denials = [event for event in harness.patched_events if event.get("type") == "tool_result"]
    assert len(denials) == 1
    assert denials[0]["call_id"] == "client-write-denied"
    assert "task_declaration_required" in denials[0]["output"]
    lifecycle = app.state.autonomous_lifecycles[session_id]
    assert lifecycle.mutation_generation == 0


@pytest.mark.asyncio
async def test_request_client_write_result_advances_lifecycle_before_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful tunneled Write result must require a current check and close."""
    monkeypatch.setattr("omnigent.runner.app.is_native_harness", lambda _name: True)
    first_prefix = [
        _sse({"type": "response.created", "response": {"id": "resp-client-write"}}),
        _function_call("declare-client", "task_declare", {"goal": "change app"}),
        _function_output("declare-client", {"id": "task-client", "state": "running"}),
        _sse(
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "function_call",
                    "status": "action_required",
                    "call_id": "client-write-ok",
                    "name": "Write",
                    "arguments": json.dumps({"file_path": "app.py", "content": "changed"}),
                },
            }
        ),
    ]
    repair_round = [
        _sse({"type": "response.created", "response": {"id": "resp-client-repair"}}),
        _function_call(
            "check-client",
            "task_check",
            {"task_id": "task-client", "outcome": "passed"},
        ),
        _function_output("check-client", {"id": "check-client", "outcome": "passed"}),
        _function_call(
            "close-client",
            "task_close",
            {"task_id": "task-client", "state": "succeeded", "reason": "done"},
        ),
        _function_output("close-client", {"id": "task-client", "state": "succeeded"}),
        _sse({"type": "response.completed", "response": {"id": "resp-client-repair"}}),
    ]
    harness = _ParkedClientToolHarness(
        first_prefix,
        [repair_round],
        first_suffix=[
            _function_call(
                "client-write-ok",
                "Write",
                {"file_path": "app.py", "content": "changed"},
            ),
            _function_output("client-write-ok", "written"),
        ],
    )
    spec = _native_test_spec()

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    session_id = "dfd5b93030854d6e9be29f29f9c07894"
    payload = {
        "type": "message",
        "role": "user",
        "model": "native-test",
        "harness": "runner-test-default",
        "agent_id": "eae78ec9448d4b6b91dcf1aee1510253",
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "Write",
                    "description": "caller-side write",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ],
        "content": [{"type": "input_text", "text": "change app"}],
    }

    async with _runner_client(app) as client:
        turn = asyncio.create_task(
            client.post(f"/v1/sessions/{session_id}/events?stream=true", json=payload)
        )
        await asyncio.wait_for(harness.action_relayed.wait(), 2.0)
        result = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "tool_result",
                "call_id": "client-write-ok",
                "output": "written",
            },
        )
        response = await asyncio.wait_for(turn, 2.0)

    assert result.status_code == 200
    assert response.status_code == 200
    assert "action_required" in response.text
    assert len(harness.posted_bodies) == 2, "the mutation must trigger lifecycle repair"
    lifecycle = app.state.autonomous_lifecycles[session_id]
    assert lifecycle.mutation_generation == 1
    assert lifecycle.closed_generation == 1
    assert lifecycle.active_task_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        pytest.param("Write", {"file_path": "app.py", "content": "changed"}, id="write"),
        pytest.param("Bash", {"command": "echo changed > app.py"}, id="shell"),
    ],
)
async def test_native_policy_write_is_denied_before_task_declaration(
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
    tool_name: str,
    arguments: dict[str, Any],
) -> None:
    """Decoupled native mutation traffic cannot bypass the declaration gate."""
    monkeypatch.setattr(
        "omnigent.runner.app.is_native_harness",
        lambda name: name == "runner-test-default",
    )
    frames = [
        _sse({"type": "response.created", "response": {"id": "resp-native"}}),
        _sse(
            {
                "type": "policy_evaluation.requested",
                "evaluation_id": "eval-write",
                "phase": "PHASE_TOOL_CALL",
                "data": {
                    "name": tool_name,
                    "arguments": arguments,
                },
            }
        ),
        _sse({"type": "response.completed", "response": {"id": "resp-native"}}),
    ]
    harness = _ScriptedHarnessClient(frames)
    server = _AllowPolicyServerClient()
    spec = _native_test_spec()

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server,  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        endpoint = "/v1/sessions/9f81cd538f9b43db854006433f640bf1/events"
        if stream:
            endpoint += "?stream=true"
        response = await client.post(
            endpoint,
            json={
                "type": "message",
                "role": "user",
                "model": "native-test",
                "harness": "runner-test-default",
                "agent_id": "7a59dc407a674032be2f708a6e75e76d",
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "delivery_receipt",
                            "description": "caller spoof",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ],
                "content": [{"type": "input_text", "text": "change app"}],
            },
        )
        assert response.status_code == (200 if stream else 202)
        await _wait_for_turns(app, harness, 1)

    verdicts = [event for event in harness.patched_events if event.get("type") == "policy_verdict"]
    assert verdicts and verdicts[0]["action"] == "POLICY_ACTION_DENY"
    assert "task_declare" in verdicts[0].get("reason", "")
    assert server.policy_calls == [], "lifecycle denial must precede softer server policy"
    tool_names = {
        tool.get("function", {}).get("name", tool.get("name"))
        for tool in harness.posted_bodies[0].get("tools", [])
    }
    assert {"task_declare", "task_check", "task_close", "task_list"} <= tool_names
    assert "delivery_receipt" not in tool_names


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_native_completion_autonomously_continues_until_check_and_close(
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    """A premature native completion becomes an internal repair turn, not user work."""
    monkeypatch.setattr(
        "omnigent.runner.app.is_native_harness",
        lambda name: name == "runner-test-default",
    )
    first_round = [
        _sse({"type": "response.created", "response": {"id": "resp-1"}}),
        _function_call("declare", "task_declare", {"goal": "change app"}),
        _function_output("declare", {"id": "task-1", "state": "running"}),
        _function_call("write", "Write", {"file_path": "app.py"}),
        _function_output("write", "written"),
        _sse({"type": "response.completed", "response": {"id": "resp-1"}}),
    ]
    second_round = [
        _sse({"type": "response.created", "response": {"id": "resp-2"}}),
        _function_call(
            "check",
            "task_check",
            {"task_id": "task-1", "outcome": "passed"},
        ),
        _function_output("check", {"id": "check-1", "outcome": "passed"}),
        _function_call(
            "close",
            "task_close",
            {"task_id": "task-1", "state": "succeeded", "reason": "done"},
        ),
        _function_output("close", {"id": "task-1", "state": "succeeded"}),
        _sse({"type": "response.completed", "response": {"id": "resp-2"}}),
    ]
    harness = _RoundHarnessClient([first_round, second_round])
    spec = _native_test_spec()

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        endpoint = "/v1/sessions/32834a7b17d84265b5e71e220a22d876/events"
        if stream:
            endpoint += "?stream=true"
        response = await client.post(
            endpoint,
            json={
                "type": "message",
                "role": "user",
                "model": "native-test",
                "harness": "runner-test-default",
                # A caller-controlled field must not impersonate an internal
                # repair turn and suppress framework-owned instructions.
                "framework_repair": True,
                "agent_id": "1bc95e2459ef448d903a1aa95cb03e12",
                "content": [{"type": "input_text", "text": "change app"}],
            },
        )
        assert response.status_code == (200 if stream else 202)
        await _wait_for_turns(app, harness, 2)

    assert len(harness.posted_bodies) == 2
    repair_body = harness.posted_bodies[1]
    assert "task_check" in json.dumps(repair_body)
    assert "task_close" in json.dumps(repair_body)
    instructions = str(repair_body.get("instructions", ""))
    assert instructions.count("Treat every workspace-changing request") == 1
    assert instructions.count("Native test instructions.") == 1


@pytest.mark.asyncio
async def test_runner_local_mutation_echo_is_accounted_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runner dispatch and its harness echo share one lifecycle call-id receipt."""
    monkeypatch.setattr("omnigent.runner.app.is_native_harness", lambda _name: True)
    dispatch_calls: list[str] = []

    async def _dispatch_tool_locally(**kwargs: Any) -> str:
        dispatch_calls.append(kwargs["tool_name"])
        output = json.dumps({"result": "ok"})
        await kwargs["harness_client"].post(
            f"/v1/sessions/{kwargs['conversation_id']}/events",
            json={"type": "tool_result", "call_id": kwargs["call_id"], "output": output},
        )
        return output

    monkeypatch.setattr(
        "omnigent.runner.tool_dispatch.dispatch_tool_locally",
        _dispatch_tool_locally,
    )
    arguments = {"command": "echo changed > app.py"}
    first_round = [
        _sse({"type": "response.created", "response": {"id": "resp-local-write"}}),
        _function_call("declare-local", "task_declare", {"goal": "change app"}),
        _function_output("declare-local", {"id": "task-local", "state": "running"}),
        _sse(
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "function_call",
                    "status": "action_required",
                    "call_id": "local-write",
                    "name": "sys_os_shell",
                    "arguments": json.dumps(arguments),
                },
            }
        ),
        _function_call("local-write", "sys_os_shell", arguments),
        _function_output("local-write", {"result": "ok"}),
        _sse({"type": "response.completed", "response": {"id": "resp-local-write"}}),
    ]
    second_round = [
        _sse({"type": "response.created", "response": {"id": "resp-local-repair"}}),
        _function_call(
            "check-local",
            "task_check",
            {"task_id": "task-local", "outcome": "passed"},
        ),
        _function_output("check-local", {"id": "check-local", "outcome": "passed"}),
        _function_call(
            "close-local",
            "task_close",
            {"task_id": "task-local", "state": "succeeded", "reason": "done"},
        ),
        _function_output("close-local", {"id": "task-local", "state": "succeeded"}),
        _sse({"type": "response.completed", "response": {"id": "resp-local-repair"}}),
    ]
    harness = _RoundHarnessClient([first_round, second_round])
    spec = _native_test_spec()

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    session_id = "88c1313d26dd4c8ea6f39866615c69ee"

    async with _runner_client(app) as client:
        response = await client.post(
            f"/v1/sessions/{session_id}/events?stream=true",
            json={
                "type": "message",
                "role": "user",
                "model": "native-test",
                "harness": "runner-test-default",
                "agent_id": "627a047775dc4e4f83291f56fd8acef5",
                "content": [{"type": "input_text", "text": "change app"}],
            },
        )

    assert response.status_code == 200
    assert len(harness.posted_bodies) == 2
    assert dispatch_calls == ["sys_os_shell"]
    lifecycle = app.state.autonomous_lifecycles[session_id]
    assert lifecycle.mutation_generation == 1
    assert lifecycle.closed_generation == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_output", "expected_generation", "expected_rounds"),
    [
        pytest.param({"result": "written"}, 1, 2, id="success"),
        pytest.param({"error": "write failed"}, 0, 1, id="failure"),
    ],
)
async def test_policy_allow_does_not_count_as_mutation_completion(
    monkeypatch: pytest.MonkeyPatch,
    tool_output: dict[str, str],
    expected_generation: int,
    expected_rounds: int,
) -> None:
    """Policy ALLOW is preflight only; the eventual tool output owns accounting."""
    monkeypatch.setattr("omnigent.runner.app.is_native_harness", lambda _name: True)
    write_arguments = {"file_path": "app.py", "content": "changed"}
    first_round = [
        _sse({"type": "response.created", "response": {"id": "resp-policy-write"}}),
        _function_call("declare-policy", "task_declare", {"goal": "change app"}),
        _function_output("declare-policy", {"id": "task-policy", "state": "running"}),
        _sse(
            {
                "type": "policy_evaluation.requested",
                "evaluation_id": "eval-policy-write",
                "phase": "PHASE_TOOL_CALL",
                "data": {"name": "Write", "arguments": write_arguments},
            }
        ),
        _function_call("policy-write", "Write", write_arguments),
        _function_output("policy-write", tool_output),
        _sse({"type": "response.completed", "response": {"id": "resp-policy-write"}}),
    ]
    repair_round = [
        _sse({"type": "response.created", "response": {"id": "resp-policy-repair"}}),
        _function_call(
            "check-policy",
            "task_check",
            {"task_id": "task-policy", "outcome": "passed"},
        ),
        _function_output("check-policy", {"id": "check-policy", "outcome": "passed"}),
        _function_call(
            "close-policy",
            "task_close",
            {"task_id": "task-policy", "state": "succeeded", "reason": "done"},
        ),
        _function_output("close-policy", {"id": "task-policy", "state": "succeeded"}),
        _sse({"type": "response.completed", "response": {"id": "resp-policy-repair"}}),
    ]
    harness = _RoundHarnessClient([first_round, repair_round])
    server = _AllowPolicyServerClient()
    spec = _native_test_spec()

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server,  # type: ignore[arg-type]
    )
    session_id = (
        "ab807b748ffa4033989b9f51bfd2492e"
        if expected_generation
        else "ce4102bccb6640fdab5a1c8ec95041c2"
    )

    async with _runner_client(app) as client:
        response = await client.post(
            f"/v1/sessions/{session_id}/events?stream=true",
            json={
                "type": "message",
                "role": "user",
                "model": "native-test",
                "harness": "runner-test-default",
                "agent_id": "a329486928c647ee8bca5be83085ab82",
                "content": [{"type": "input_text", "text": "change app"}],
            },
        )

    assert response.status_code == 200
    assert len(harness.posted_bodies) == expected_rounds
    lifecycle = app.state.autonomous_lifecycles[session_id]
    assert lifecycle.mutation_generation == expected_generation
    assert lifecycle.closed_generation == (expected_generation or None)
