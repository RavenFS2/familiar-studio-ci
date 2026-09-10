"""Runner dispatch wiring for memory_manage and github_trending.

The review of the first slice proved a builtin advertised via
ToolManager schemas is dead at runtime unless it also has a
dispatch-table entry, an execute branch, and (for native harnesses) a
relay-set entry — these tests pin all three surfaces.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnigent.runner.tool_dispatch import (
    _ALL_LOCAL_TOOLS,
    _NATIVE_RELAY_BUILTIN_TOOLS,
    _execute_github_trending_tool,
    _execute_memory_tool,
)
from omnigent.runtime.agent_memory import MEMORY_HOME_ENV_VAR
from omnigent.spec.memory import MemoryConfig
from omnigent.spec.types import AgentSpec


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(MEMORY_HOME_ENV_VAR, str(tmp_path / "homes"))


class TestDispatchSurfaces:
    def test_tools_in_local_dispatch_table(self) -> None:
        assert "memory_manage" in _ALL_LOCAL_TOOLS
        assert "github_trending" in _ALL_LOCAL_TOOLS

    def test_tools_in_native_relay_set(self) -> None:
        assert "memory_manage" in _NATIVE_RELAY_BUILTIN_TOOLS
        assert "github_trending" in _NATIVE_RELAY_BUILTIN_TOOLS


class TestMemoryExecutor:
    async def test_write_lands_in_stable_home(self, tmp_path: Path) -> None:
        spec = AgentSpec(spec_version=1, name="memo", memory=MemoryConfig())
        result = await _execute_memory_tool(
            {"action": "add", "text": "Dispatched fact."},
            agent_spec=spec,
            conversation_id="conv_1",
            task_id="task_1",
            agent_id="ag_1",
        )
        assert result.startswith("OK:")
        home = tmp_path / "homes" / "memo"
        assert (home / "MEMORY.md").read_text(encoding="utf-8") == "Dispatched fact.\n"

    async def test_disabled_memory_yields_error_string(self) -> None:
        spec = AgentSpec(spec_version=1, name="memo", memory=None)
        result = await _execute_memory_tool({"action": "add", "text": "x"}, agent_spec=spec)
        assert result.startswith("ERROR:")
        assert "not enabled" in result

    async def test_nameless_spec_yields_error_string(self) -> None:
        spec = AgentSpec(spec_version=1, name=None, memory=MemoryConfig())
        result = await _execute_memory_tool({"action": "add", "text": "x"}, agent_spec=spec)
        assert result.startswith("ERROR:")
        assert "name" in result

    async def test_home_oserror_reported_distinctly(self, monkeypatch) -> None:
        import omnigent.runtime.agent_memory as agent_memory

        def boom(spec):
            raise OSError("disk full")

        monkeypatch.setattr(agent_memory, "ensure_memory_home", boom)
        spec = AgentSpec(spec_version=1, name="memo", memory=MemoryConfig())
        result = await _execute_memory_tool({"action": "add", "text": "x"}, agent_spec=spec)
        assert result.startswith("ERROR: cannot create the memory home")
        assert "name" not in result.split("directory")[0]


class TestResearchExecutor:
    async def test_invokes_tool_with_spec_config(self, monkeypatch) -> None:
        captured: dict[str, object] = {}

        class FakeTool:
            @classmethod
            def name(cls) -> str:
                return "github_trending"

            def __init__(self, config=None, transport=None):
                captured["config"] = config

            def invoke(self, arguments: str, ctx) -> str:
                captured["arguments"] = json.loads(arguments)
                return '{"count": 0}'

        import omnigent.tools.builtins.github_trending as tool_module

        monkeypatch.setattr(tool_module, "GithubTrendingTool", FakeTool)
        from omnigent.spec.types import BuiltinToolConfig, ToolsConfig

        spec = AgentSpec(
            spec_version=1,
            name="fs-research",
            tools=ToolsConfig(
                builtins=[BuiltinToolConfig(name="github_trending", config={"token": "t"})]
            ),
        )
        result = await _execute_github_trending_tool(
            {"days": 7}, agent_spec=spec, conversation_id="c", task_id="t", agent_id="a"
        )
        assert result == '{"count": 0}'
        assert captured["config"] == {"token": "t"}
        assert captured["arguments"] == {"days": 7}
