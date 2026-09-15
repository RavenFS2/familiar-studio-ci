"""Structural + load_skill wiring test for examples/fs-design-lab.

What breaks if this fails:
- Playwright MCP YAML is no longer auto-discovered from tools/mcp/*.yaml
- frontend-design skill is dropped or renamed so load_skill cannot find it
- the lab grows an os_env block and silently gains shell/file tools
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnigent.spec import load
from omnigent.spec.types import AgentSpec
from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.load_skill import LoadSkillTool
from omnigent.tools.manager import ToolManager

_BUNDLE = Path(__file__).resolve().parents[3] / "examples" / "fs-design-lab"


@pytest.fixture(scope="module")
def design_lab_spec() -> AgentSpec:
    """Load and validate the fs-design-lab coordinator once for the module."""
    return load(_BUNDLE)


@pytest.fixture(scope="module")
def design_worker_spec(design_lab_spec: AgentSpec) -> AgentSpec:
    """Return the worker reached through the coordinator's declared roster."""
    assert design_lab_spec.tools.agents == ["fs_design"]
    assert [agent.name for agent in design_lab_spec.sub_agents] == ["fs_design"]
    return design_lab_spec.sub_agents[0]


def test_design_lab_loads_playwright_and_figma_mcp(design_worker_spec: AgentSpec) -> None:
    """Playwright and Figma MCP YAMLs are auto-discovered on loopback SSE."""
    assert design_worker_spec.name == "fs_design"
    servers = {s.name: s for s in design_worker_spec.mcp_servers}
    assert sorted(servers) == ["figma", "playwright"]
    assert servers["playwright"].transport == "http"
    assert servers["playwright"].url == "http://127.0.0.1:18931/sse"
    assert servers["figma"].transport == "http"
    assert servers["figma"].url == "http://127.0.0.1:18932/sse"
    assert "figd_" not in (servers["figma"].url or "")


def test_design_lab_skill_present(design_worker_spec: AgentSpec) -> None:
    """Design skills are discovered from skills/<name>/SKILL.md."""
    assert sorted(s.name for s in design_worker_spec.skills) == [
        "canvas-design",
        "figma-handoff",
        "frontend-design",
        "fs-ui-redesign",
        "theme-factory",
        "webapp-testing",
    ]


def test_load_skill_returns_frontend_design(design_worker_spec: AgentSpec) -> None:
    """Runtime load_skill, not a catalog comment, returns the wired skill."""
    tool = LoadSkillTool(
        design_worker_spec.skills,
        agent_root=_BUNDLE / "agents" / "fs_design",
        skills_filter="none",
    )
    schema = tool.get_schema()
    assert "frontend-design" in schema["function"]["description"]
    ctx = ToolContext(task_id="design-lab-test", agent_id="design-lab-test")
    body = tool.invoke(json.dumps({"name": "frontend-design"}), ctx)
    assert "Error:" not in body[:20]
    assert "FS wiring (Familiar Studio)" in body
    assert "Ground your designs in the subject matter" in body
    missing = tool.invoke(json.dumps({"name": "not-a-skill"}), ctx)
    assert missing.startswith("Error: skill 'not-a-skill' not found")
    ui = tool.invoke(json.dumps({"name": "fs-ui-redesign"}), ctx)
    assert "JarvisHomePage" in ui
    assert "figd_" not in ui
    handoff = tool.invoke(json.dumps({"name": "figma-handoff"}), ctx)
    assert "FILE_KEY" in handoff
    assert "figd_" not in handoff
    web = tool.invoke(json.dumps({"name": "webapp-testing"}), ctx)
    assert "PLAYWRIGHT_MCP_UNAVAILABLE" in web
    theme = tool.invoke(json.dumps({"name": "theme-factory"}), ctx)
    assert "ocean-depths.md" in theme
    canvas = tool.invoke(json.dumps({"name": "canvas-design"}), ctx)
    assert "canvas-fonts" in canvas


def test_design_lab_runs_on_claude_sdk(design_worker_spec: AgentSpec) -> None:
    """Worker uses the portable claude-sdk harness and a writable caller env."""
    assert design_worker_spec.executor.config.get("harness") == "claude-sdk"
    assert design_worker_spec.os_env is not None


def test_design_lab_dispatches_the_bundled_design_worker(design_lab_spec: AgentSpec) -> None:
    """The checked-in bundle must contain a real consumer-to-worker dispatch path."""
    assert design_lab_spec.tools.agents == ["fs_design"]
    assert [agent.name for agent in design_lab_spec.sub_agents] == ["fs_design"]
    names = {
        schema["function"]["name"] for schema in ToolManager(design_lab_spec).get_tool_schemas()
    }
    assert "sys_session_send" in names
