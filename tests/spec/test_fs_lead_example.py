"""Runtime-surface regression guard for the ``fs-lead`` example bundle."""

from __future__ import annotations

from pathlib import Path

from omnigent.runner.tool_dispatch import build_native_relay_tool_schemas
from omnigent.spec.parser import parse
from omnigent.spec.validator import validate
from omnigent.tools.manager import ToolManager

_REPO_ROOT = Path(__file__).resolve().parents[2]
_FS_LEAD_DIR = _REPO_ROOT / "examples" / "fs-lead"


def test_fs_lead_gets_task_and_delivery_capabilities_from_the_framework(monkeypatch) -> None:
    """The default orchestrator dogfoods effective, not manually listed, tools."""
    spec = parse(_FS_LEAD_DIR, expand_env=False)
    # This is a schema test; provide the runtime-owned registry without starting tmux.
    from omnigent.terminals import TerminalRegistry

    monkeypatch.setattr("omnigent.runtime.get_terminal_registry", lambda: TerminalRegistry())
    validation = validate(spec)
    assert validation.valid, validation.errors
    assert spec.tools.agents == [
        "claude_code",
        "codex",
        "agy",
        "kiro",
        "pi",
        "grok",
        "copilot",
    ]

    framework_capabilities = {
        "delivery_receipt",
        "durable_run",
        "mission_run",
        "knowledge_library",
        "team_learning",
        "artifact_manifest",
        "task_declare",
        "task_check",
        "task_close",
        "task_list",
    }
    declared = {builtin.name for builtin in spec.tools.builtins}
    effective = {schema["function"]["name"] for schema in ToolManager(spec).get_tool_schemas()}
    native_effective = {schema["name"] for schema in build_native_relay_tool_schemas(spec)}

    assert declared.isdisjoint(framework_capabilities)
    assert framework_capabilities <= effective
    assert framework_capabilities <= native_effective


def test_fs_lead_copilot_worker_uses_auto_model_and_peer_guardrails() -> None:
    """Copilot is a bounded peer without a fabricated model identity."""
    root = parse(_FS_LEAD_DIR, expand_env=False)
    copilot = parse(_FS_LEAD_DIR / "agents" / "copilot", expand_env=False)
    codex = parse(_FS_LEAD_DIR / "agents" / "codex", expand_env=False)

    assert root.tools.agents == [
        "claude_code",
        "codex",
        "agy",
        "kiro",
        "pi",
        "grok",
        "copilot",
    ]
    assert copilot.executor.type == "omnigent"
    assert copilot.executor.config["harness"] == "copilot"
    assert copilot.executor.model is None
    assert [policy.name for policy in copilot.guardrails.policies] == [
        policy.name for policy in codex.guardrails.policies
    ]
    prompt = " ".join((copilot.instructions or "").split())
    assert all(mode in prompt for mode in ("IMPLEMENT", "REVIEW", "EXPLORE"))
    assert "platform-observed" in prompt


def test_fs_lead_never_calls_an_unrun_check_passed() -> None:
    """The lead prompt must preserve the distinction between proof and intent."""
    prompt = " ".join((_FS_LEAD_DIR / "config.yaml").read_text(encoding="utf-8").split())
    assert "PASS, FAIL или НЕ ПРОВЕРЕНО" in prompt
    assert "не превращает «НЕ ПРОВЕРЕНО» в PASS" in prompt
    assert "unclaimed: true" in prompt
    assert "не доказывает отсутствие рендерера" in prompt
    assert (
        "Поставка, в контракте приёмки которой остались невыполненные проверки, НЕ завершена"
        in prompt
    )
