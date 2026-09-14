"""ToolManager registration tests for the memory subsystem."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.runtime.agent_memory import MEMORY_HOME_ENV_VAR
from omnigent.spec import parser
from omnigent.tools.manager import ToolManager

_CONFIG = "spec_version: 1\nname: memo\nprompt: Base.\n"


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(MEMORY_HOME_ENV_VAR, str(tmp_path / "homes"))


def _spec(tmp_path: Path, *, with_memory: bool, config: str = _CONFIG):
    root = tmp_path / "agent"
    root.mkdir(exist_ok=True)
    (root / "config.yaml").write_text(config, encoding="utf-8")
    if with_memory:
        (root / "memory").mkdir()
        (root / "memory" / "MEMORY.md").write_text("A fact.\n", encoding="utf-8")
    return parser.parse(root)


class TestMemoryToolRegistration:
    def test_registered_when_memory_enabled(self, tmp_path: Path) -> None:
        manager = ToolManager(_spec(tmp_path, with_memory=True))
        schemas = [s["function"]["name"] for s in manager.get_tool_schemas()]
        assert "memory_manage" in schemas

    def test_absent_without_memory(self, tmp_path: Path) -> None:
        manager = ToolManager(_spec(tmp_path, with_memory=False))
        schemas = [s["function"]["name"] for s in manager.get_tool_schemas()]
        assert "memory_manage" not in schemas

    def test_absent_for_nameless_spec(self, tmp_path: Path) -> None:
        config = "spec_version: 1\nprompt: Base.\nmemory: true\n"
        manager = ToolManager(_spec(tmp_path, with_memory=False, config=config))
        schemas = [s["function"]["name"] for s in manager.get_tool_schemas()]
        assert "memory_manage" not in schemas
