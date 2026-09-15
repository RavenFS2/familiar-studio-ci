"""Final dispatch boundary for orchestrator-only control tools."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from omnigent.runner.tool_dispatch import execute_tool
from omnigent.spec import AgentSpec


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("durable_run", '{"action":"start","run_id":"unauth","goal":"x"}'),
        ("mission_run", '{"action":"start","mission_id":"unauth","goal":"x"}'),
        ("project_delegate", '{"member_id":"technical","input":"x"}'),
        ("sys_emergency_stop", '{"confirmed":true}'),
        ("sys_emergency_restart", '{"confirmed":true}'),
        ("sys_session_send", '{"session_id":"child","message":"x"}'),
        ("sys_session_spawn", '{"prompt":"x"}'),
        ("sys_session_create", '{"prompt":"x"}'),
        ("sys_session_close", '{"conversation_id":"child"}'),
        ("mcp__omnigent__mission_run", '{"action":"status","mission_id":"unauth"}'),
        ("mcp__omnigent__project_delegate", '{"member_id":"technical","input":"x"}'),
        ("mcp__omnigent__sys_session_create", '{"prompt":"x"}'),
        ("mcp__omnigent__sys_session_close", '{"conversation_id":"child"}'),
    ],
)
async def test_leaf_worker_cannot_invoke_hidden_orchestrator_tool_by_name(
    tmp_path: Path, tool_name: str, arguments: str
) -> None:
    """Guessed/native tool names cannot bypass the effective capability plan."""
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500, text="must not be reached")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        raw = await execute_tool(
            tool_name=tool_name,
            arguments=arguments,
            agent_spec=AgentSpec(spec_version=1, skills_filter="none"),
            conversation_id="worker",
            server_client=client,
            runner_workspace=tmp_path,
        )

    result = json.loads(raw)
    assert result == {"error": "orchestrator_authority_required", "tool": tool_name}
    assert called is False
    assert not (tmp_path / ".omnigent").exists()


async def test_orchestrator_can_reach_durable_run(tmp_path: Path) -> None:
    raw = await execute_tool(
        tool_name="durable_run",
        arguments='{"action":"start","run_id":"authorized","goal":"x"}',
        agent_spec=AgentSpec(spec_version=1, spawn=True, skills_filter="none"),
        conversation_id="chair",
        runner_workspace=tmp_path,
    )

    assert json.loads(raw)["ok"] is True
