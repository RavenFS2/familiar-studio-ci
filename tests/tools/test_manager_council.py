"""ToolManager registration tests for ``sys_council_send``."""

from __future__ import annotations

from pathlib import Path

from omnigent.spec import parser
from omnigent.tools.manager import ToolManager

_BASE = "spec_version: 1\nname: seat\nprompt: Base.\n"


def _spec(tmp_path: Path, config: str):
    root = tmp_path / "agent"
    root.mkdir(exist_ok=True)
    (root / "config.yaml").write_text(config, encoding="utf-8")
    return parser.parse(root)


def _names(manager: ToolManager) -> set[str]:
    return {s["function"]["name"] for s in manager.get_tool_schemas()}


class TestCouncilRegistration:
    def test_absent_by_default(self, tmp_path: Path) -> None:
        assert "sys_council_send" not in _names(ToolManager(_spec(tmp_path, _BASE)))

    def test_registered_with_grant(self, tmp_path: Path) -> None:
        manager = ToolManager(_spec(tmp_path, _BASE + "council_messaging: true\n"))
        assert "sys_council_send" in _names(manager)

    def test_grant_does_not_require_spawn_or_agents(self, tmp_path: Path) -> None:
        """Council seats are assessors: they typically have neither
        ``spawn`` nor ``tools.agents``. The grant must register the
        tool before the spawn-tools early return."""
        manager = ToolManager(_spec(tmp_path, _BASE + "council_messaging: true\n"))
        names = _names(manager)
        assert "sys_council_send" in names
        assert "sys_session_create" not in names

    def test_user_spec_cannot_shadow_the_name(self, tmp_path: Path) -> None:
        from omnigent.tools.builtins import _BUILTIN_REGISTRY

        assert "sys_council_send" in _BUILTIN_REGISTRY
        assert _BUILTIN_REGISTRY["sys_council_send"] is None
