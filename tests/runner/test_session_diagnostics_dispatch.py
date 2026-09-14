import json

import pytest

from omnigent.runner.tool_dispatch import (
    bind_session_workspace,
    clear_session_workspace_binding,
    execute_tool,
)
from omnigent.runtime.capability_activation import (
    FRAMEWORK_CAPABILITY_TOOL_NAMES,
    compile_capability_plan,
)
from omnigent.spec import AgentSpec


@pytest.mark.asyncio
async def test_dispatch_runs_actual_diagnostics(tmp_path):
    (tmp_path / "session.jsonl").write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-09-08T10:00:00Z",
                "message": {
                    "content": [{"type": "text", "text": "done"}],
                    "usage": {"output_tokens": 9},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    result = await execute_tool(
        tool_name="session_diagnostics",
        arguments='{"transcript":"session.jsonl"}',
        conversation_id="diagnostic-test",
        task_id="diagnostic-task",
        agent_id="agent",
        runner_workspace=tmp_path,
    )
    assert json.loads(result)["stats"]["output_tokens"] == 9


def test_framework_exposes_diagnostics_but_not_radar():
    plan = compile_capability_plan(AgentSpec(spec_version=1, name="diagnostic-agent"))
    assert "session_diagnostics" in plan.builtin_tools
    assert "github_trending" not in plan.builtin_tools


def test_diagnostics_are_reserved_framework_names():
    assert {"session_diagnostics", "provenance_memory"} <= FRAMEWORK_CAPABILITY_TOOL_NAMES


def test_framework_exposes_provenance_memory():
    plan = compile_capability_plan(AgentSpec(spec_version=1, name="memory-agent"))
    assert "provenance_memory" in plan.builtin_tools


@pytest.mark.asyncio
async def test_child_diagnostics_cannot_read_parent_export(tmp_path):
    child = tmp_path / "child"
    child.mkdir()
    (tmp_path / "private.jsonl").write_text('{"type":"user","message":{"content":"private"}}\n')
    bind_session_workspace("diagnostic-child", str(child))
    try:
        result = await execute_tool(
            tool_name="session_diagnostics",
            arguments='{"transcript":"private.jsonl"}',
            conversation_id="diagnostic-child",
            runner_workspace=tmp_path,
        )
        assert json.loads(result)["status"] == "unavailable"
    finally:
        clear_session_workspace_binding("diagnostic-child")
