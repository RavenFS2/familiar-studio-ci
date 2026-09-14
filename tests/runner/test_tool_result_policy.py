"""Delivery-boundary tests for runner-owned TOOL_RESULT evaluation."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from omnigent.runner import tool_dispatch
from omnigent.runner.tool_result_policy import apply_tool_result_policy
from omnigent.spec import AgentSpec


@pytest.mark.asyncio
async def test_server_verdict_transforms_result_with_exact_call_correlation() -> None:
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"result": "POLICY_ACTION_ALLOW", "data": "redacted"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        result = await apply_tool_result_policy(
            "raw-secret",
            tool_name="sys_os_shell",
            arguments={"command": "status"},
            call_id="call-7",
            agent_spec=None,
            conversation_id="session-1",
            server_client=client,
        )

    assert result == "redacted"
    assert requests == [
        {
            "event": {
                "type": "PHASE_TOOL_RESULT",
                "data": {"result": "raw-secret"},
                "request_data": {
                    "name": "sys_os_shell",
                    "arguments": {"command": "status"},
                    "call_id": "call-7",
                },
            }
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"result": "POLICY_ACTION_DENY", "reason": "secret"}),
        httpx.Response(200, json={"result": "POLICY_ACTION_ASK", "reason": "review"}),
        httpx.Response(200, json={"result": "POLICY_ACTION_ALLOW", "data": {"bad": True}}),
        httpx.Response(200, text="not-json"),
        httpx.Response(503, text="down"),
    ],
)
async def test_server_deny_ask_and_uncertain_verdicts_never_leak_raw_output(
    response: httpx.Response,
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: response),
        base_url="http://server",
    ) as client:
        result = await apply_tool_result_policy(
            "RAW-MARKER",
            tool_name="tool",
            arguments={},
            call_id=None,
            agent_spec=None,
            conversation_id="session-1",
            server_client=client,
        )

    assert "RAW-MARKER" not in result
    assert "suppressed by policy" in result


@pytest.mark.asyncio
async def test_direct_mode_invokes_existing_runner_tool_result_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []

    class _Gate:
        async def evaluate_tool_result(self, tool_name: str, output: str) -> str:
            calls.append((tool_name, output))
            return "direct-redacted"

    monkeypatch.setattr(
        "omnigent.runner.policy.RunnerToolPolicyGate.from_spec",
        lambda _spec: _Gate(),
    )
    result = await apply_tool_result_policy(
        "raw",
        tool_name="local_tool",
        arguments={},
        call_id=None,
        agent_spec=AgentSpec(spec_version=1, name="direct"),
        conversation_id=None,
        server_client=None,
    )

    assert result == "direct-redacted"
    assert calls == [("local_tool", "raw")]


@pytest.mark.asyncio
async def test_sync_dispatch_posts_only_policy_transformed_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def execute(**_kwargs: Any) -> str:
        return "raw-secret"

    monkeypatch.setattr(tool_dispatch, "execute_tool", execute)
    delivered: list[dict[str, Any]] = []

    def server_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/sessions/session-1/policies/evaluate"
        return httpx.Response(200, json={"result": "POLICY_ACTION_ALLOW", "data": "clean"})

    def harness_handler(request: httpx.Request) -> httpx.Response:
        delivered.append(json.loads(request.content))
        return httpx.Response(204)

    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(server_handler), base_url="http://server"
        ) as server_client,
        httpx.AsyncClient(
            transport=httpx.MockTransport(harness_handler), base_url="http://harness"
        ) as harness_client,
    ):
        result = await tool_dispatch.dispatch_tool_locally(
            tool_name="sys_os_read",
            call_id="call-1",
            arguments='{"path": "a"}',
            response_id="response-1",
            harness_client=harness_client,
            server_client=server_client,
            conversation_id="session-1",
        )

    assert result == "clean"
    assert delivered[0]["output"] == "clean"


@pytest.mark.asyncio
async def test_server_proxy_marker_prevents_duplicate_result_evaluation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def execute(**_kwargs: Any) -> str:
        return "already-clean"

    monkeypatch.setattr(tool_dispatch, "execute_tool", execute)
    from omnigent.runner.proxy_mcp_manager import ProxyMcpManager

    server_calls: list[str] = []

    def server_handler(request: httpx.Request) -> httpx.Response:
        server_calls.append(request.url.path)
        return httpx.Response(500)

    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(server_handler), base_url="http://server"
        ) as server_client,
        httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _request: httpx.Response(204)),
            base_url="http://harness",
        ) as harness_client,
    ):
        proxy = ProxyMcpManager("session-1", server_client)
        result = await tool_dispatch.dispatch_tool_locally(
            tool_name="remote__tool",
            call_id="call-2",
            arguments="{}",
            response_id="response-2",
            harness_client=harness_client,
            server_client=server_client,
            conversation_id="session-1",
            mcp_manager=proxy,  # type: ignore[arg-type]
        )

    assert result == "already-clean"
    assert server_calls == []
