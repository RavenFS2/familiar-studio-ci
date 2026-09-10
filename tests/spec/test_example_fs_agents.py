"""Structural and executable safety tests for the fs-research bundle."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from omnigent.inner.os_env import create_os_environment
from omnigent.policies.builtins._shell import SHELL_TOOLS
from omnigent.policies.builtins.cel import cel_policy
from omnigent.policies.builtins.orchestration import path_confined_writes
from omnigent.spec import load
from omnigent.spec.types import AgentSpec
from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.os_env import build_os_env_tools
from omnigent.tools.manager import ToolManager

_REPO_ROOT = Path(__file__).resolve().parents[2]
_RESEARCH_BUNDLE = _REPO_ROOT / "examples" / "fs-research"
_REFLECTOR_BUNDLE = _REPO_ROOT / "examples" / "fs-reflector"


@pytest.fixture(scope="module")
def research_spec() -> AgentSpec:
    return load(_RESEARCH_BUNDLE)


@pytest.fixture(scope="module")
def reflector_spec() -> AgentSpec:
    return load(_REFLECTOR_BUNDLE)


def test_research_uses_stable_data_home(research_spec: AgentSpec) -> None:
    assert research_spec.memory is not None
    prompt = research_spec.instructions
    assert "~/.omnigent/research/seen.json" in prompt
    assert "~/.omnigent/research/YYYY-MM-DD.md" in prompt
    assert "reports/seen.json" not in prompt
    assert "reports/YYYY-MM-DD.md" not in prompt
    assert '"first_seen": "YYYY-MM-DD"' in prompt
    assert '"stars": 123' in prompt
    assert "legacy date-string" in prompt
    assert "stars неизвестны" in prompt


def test_research_guardrails_construct_and_enforce(research_spec: AgentSpec) -> None:
    assert research_spec.guardrails is not None
    by_name = {policy.name: policy for policy in research_spec.guardrails.policies}
    assert sorted(by_name) == ["capability_allowlist", "confine_writes"]

    confine_args = by_name["confine_writes"].function.arguments
    assert confine_args["allowed_prefixes"] == ["~/.omnigent/research"]
    confine = path_confined_writes(**confine_args)
    home = os.path.expanduser("~").replace("\\", "/")
    inside = {
        "type": "tool_call",
        "data": {
            "name": "sys_os_write",
            "arguments": {"path": f"{home}/.omnigent/research/r.md", "content": ""},
        },
    }
    outside = {
        "type": "tool_call",
        "data": {"name": "sys_os_write", "arguments": {"path": "/etc/passwd"}},
    }
    assert confine(inside, {})["result"] == "ALLOW"
    assert confine(outside, {})["result"] == "DENY"

    for native_alias in (
        "write_file",  # Hermes / Qwen
        "developer__write",  # Goose split writer
        "developer__edit",
        "developer__text_editor",  # Goose unified editor
    ):
        alias_outside = {
            "type": "tool_call",
            "data": {"name": native_alias, "arguments": {"path": "/etc/passwd"}},
        }
        assert confine(alias_outside, {})["result"] == "DENY", native_alias

    shell_gate = cel_policy(**by_name["capability_allowlist"].function.arguments)
    shell_event = {
        "type": "tool_call",
        "data": {"name": "sys_os_shell", "arguments": {"command": "ls /"}},
    }
    verdict = shell_gate(shell_event)
    assert verdict is not None and verdict["result"] == "DENY"

    advertised_os_tools = {
        tool.name()
        for tool in build_os_env_tools(object(), include_managed_processes=True)  # type: ignore[arg-type]
    }
    assert "sys_os_process_start" in advertised_os_tools
    command_capable = set(SHELL_TOOLS) | {"sys_os_process_start", "execute_code"}
    for tool_name in command_capable:
        event = {
            "type": "tool_call",
            "data": {"name": tool_name, "arguments": {"command": "whoami"}},
        }
        verdict = shell_gate(event)
        assert verdict is not None and verdict["result"] == "DENY"


@pytest.mark.parametrize(
    ("spec_fixture", "allowed"),
    [
        (
            "research_spec",
            {
                "github_trending",
                "memory_manage",
                "sys_os_read",
                "sys_os_view_image",
                "sys_os_write",
                "sys_os_edit",
            },
        ),
        ("reflector_spec", {"search_conversations", "memory_manage"}),
    ],
)
def test_report_only_agents_fail_closed_over_real_tool_manager_surface(
    request: pytest.FixtureRequest,
    spec_fixture: str,
    allowed: set[str],
) -> None:
    """Every always-on meta/dispatch/browser mutation must be denied explicitly."""
    spec: AgentSpec = request.getfixturevalue(spec_fixture)
    assert spec.guardrails is not None
    policy_spec = next(
        policy for policy in spec.guardrails.policies if policy.name == "capability_allowlist"
    )
    evaluate = cel_policy(**policy_spec.function.arguments)
    surface = set(ToolManager(spec).get_tool_names())
    assert allowed <= surface
    assert {
        "browser_navigate",
        "browser_click",
        "browser_type",
        "sys_scheduled_task_create",
        "sys_scheduled_task_update",
        "sys_scheduled_task_delete",
        "sys_add_policy",
        "sys_call_async",
        "sys_agent_download",
    } <= surface
    for tool_name in surface:
        event = {"type": "tool_call", "data": {"name": tool_name, "arguments": {}}}
        verdict = evaluate(event)
        assert verdict is not None
        expected = "ALLOW" if tool_name in allowed else "DENY"
        assert verdict["result"] == expected, (spec_fixture, tool_name, verdict)


def test_path_confined_writes_resolves_symlink_escapes(tmp_path: Path) -> None:
    """An allowlisted lexical child must not follow a pre-existing link outside."""
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    link = allowed / "link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")

    confine = path_confined_writes(allowed_prefixes=[str(allowed)])
    event = {
        "type": "tool_call",
        "data": {
            "name": "sys_os_write",
            "arguments": {"path": str(link / "escaped.txt"), "content": "x"},
        },
    }
    assert confine(event, {})["result"] == "DENY"


def test_research_write_grant_reaches_stable_home_through_real_tool_dispatch(
    research_spec: AgentSpec,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The configured out-of-workspace report home must be writable in practice."""
    assert research_spec.os_env is not None
    assert research_spec.os_env.sandbox is not None
    assert research_spec.os_env.sandbox.write_paths == ["~/.omnigent/research"]

    fake_home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))

    from dataclasses import replace

    env = create_os_environment(replace(research_spec.os_env, cwd=str(workspace)))
    assert env is not None
    try:
        tools = {tool.name(): tool for tool in build_os_env_tools(env)}
        target = fake_home / ".omnigent" / "research" / "dispatch-proof.md"
        ctx = ToolContext(task_id="task", agent_id="fs-research", workspace=workspace)
        result = json.loads(
            tools["sys_os_write"].invoke(
                json.dumps({"path": str(target), "content": "proof"}),
                ctx,
            )
        )
        assert result.get("bytes_written") == 5, result
        assert target.read_text(encoding="utf-8") == "proof"
    finally:
        env.close()


def test_reflector_is_fail_closed_until_target_scoped_mutation_exists(
    reflector_spec: AgentSpec,
) -> None:
    """Untrusted conversation text must not receive an unrestricted OS tool."""
    assert reflector_spec.os_env is None
    assert reflector_spec.guardrails is not None
    assert [policy.name for policy in reflector_spec.guardrails.policies] == [
        "capability_allowlist"
    ]
    prompt = " ".join(reflector_spec.instructions.split())
    assert "ТОЛЬКО ПРЕДЛОЖЕНИЯ" in prompt
    assert "не записывай их в файлы" in prompt.lower()
    assert ".memory.lock" not in prompt
    assert "временный файл + mv" not in prompt


# -- structural pins carried over from claude/radar-integrations-round5 --


def test_research_substrate(research_spec: AgentSpec) -> None:
    """claude-sdk brain, no model pin (provider default), memory enabled
    (presence-based via the bundled ``memory/`` seed)."""
    assert research_spec.name == "fs-research"
    assert research_spec.executor.config.get("harness") == "claude-sdk"
    assert research_spec.executor.model is None
    assert research_spec.memory is not None


def test_research_reports_live_outside_the_working_tree(research_spec: AgentSpec) -> None:
    """The radar's report + dedupe-journal paths point at the stable
    ``~/.omnigent/research/`` home. A relative ``reports/`` path would land
    dated reports and ``seen.json`` inside whatever git checkout the session
    happens to run in — polluting the product tree and losing the journal on
    a workspace move (the exact defect this pins)."""
    prompt = research_spec.instructions
    assert "~/.omnigent/research/seen.json" in prompt
    assert "~/.omnigent/research/YYYY-MM-DD.md" in prompt
    assert "reports/seen.json" not in prompt
    assert "reports/YYYY-MM-DD.md" not in prompt


def test_reflector_substrate(reflector_spec: AgentSpec) -> None:
    """claude-sdk brain, memory enabled (explicit ``memory: true`` + seed)."""
    assert reflector_spec.name == "fs-reflector"
    assert reflector_spec.executor.config.get("harness") == "claude-sdk"
    assert reflector_spec.memory is not None
