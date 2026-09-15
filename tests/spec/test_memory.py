"""Tests for memory spec-layer parsing: enablement, caps, seed dir."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.errors import OmnigentError
from omnigent.spec import parser
from omnigent.spec.memory import (
    DEFAULT_MEMORY_MAX_CHARS,
    DEFAULT_USER_MAX_CHARS,
    discover_memory_dir,
)

_MINIMAL_CONFIG = "spec_version: 1\nname: memo\nprompt: Base instructions.\n"


def _write_agent(root: Path, *, memory: dict[str, str] | None = None, config: str | None = None):
    """Create a minimal agent image, optionally with memory files."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "config.yaml").write_text(config or _MINIMAL_CONFIG, encoding="utf-8")
    if memory is not None:
        memory_dir = root / "memory"
        memory_dir.mkdir()
        for name, content in memory.items():
            (memory_dir / name).write_text(content, encoding="utf-8")


class TestDiscovery:
    def test_absent_dir_is_none(self, tmp_path: Path) -> None:
        _write_agent(tmp_path / "agent")
        assert discover_memory_dir(tmp_path / "agent") is None

    def test_empty_dir_discovered(self, tmp_path: Path) -> None:
        root = tmp_path / "agent"
        _write_agent(root)
        (root / "memory").mkdir()
        assert discover_memory_dir(root) == root / "memory"


class TestParserEnablement:
    def test_no_dir_no_block_disabled(self, tmp_path: Path) -> None:
        root = tmp_path / "agent"
        _write_agent(root)
        spec = parser.parse(root)
        assert spec.memory is None

    def test_dir_presence_enables_with_defaults(self, tmp_path: Path) -> None:
        root = tmp_path / "agent"
        _write_agent(root, memory={"MEMORY.md": "Fact."})
        spec = parser.parse(root)
        assert spec.memory is not None
        assert spec.memory.max_chars == DEFAULT_MEMORY_MAX_CHARS
        assert spec.memory.user_max_chars == DEFAULT_USER_MAX_CHARS
        assert spec.memory.seed_dir == root / "memory"

    def test_instructions_stay_pure_user_authored(self, tmp_path: Path) -> None:
        root = tmp_path / "agent"
        _write_agent(root, memory={"MEMORY.md": "Server runs on port 16777."})
        spec = parser.parse(root)
        # The snapshot is injected at prompt-build time, never here.
        assert spec.instructions == "Base instructions."

    def test_memory_false_disables(self, tmp_path: Path) -> None:
        root = tmp_path / "agent"
        _write_agent(
            root, memory={"MEMORY.md": "Fact."}, config=_MINIMAL_CONFIG + "memory: false\n"
        )
        assert parser.parse(root).memory is None

    def test_enabled_false_disables(self, tmp_path: Path) -> None:
        root = tmp_path / "agent"
        _write_agent(
            root,
            memory={"MEMORY.md": "Fact."},
            config=_MINIMAL_CONFIG + "memory:\n  enabled: false\n",
        )
        assert parser.parse(root).memory is None

    def test_memory_true_enables_without_dir(self, tmp_path: Path) -> None:
        root = tmp_path / "agent"
        _write_agent(root, config=_MINIMAL_CONFIG + "memory: true\n")
        spec = parser.parse(root)
        assert spec.memory is not None
        assert spec.memory.seed_dir is None

    def test_mapping_enables_without_dir_and_overrides_caps(self, tmp_path: Path) -> None:
        root = tmp_path / "agent"
        _write_agent(root, config=_MINIMAL_CONFIG + "memory:\n  max_chars: 1234\n")
        spec = parser.parse(root)
        assert spec.memory is not None
        assert spec.memory.max_chars == 1234
        assert spec.memory.user_max_chars == DEFAULT_USER_MAX_CHARS

    @pytest.mark.parametrize(
        "bad",
        ["memory: [1]\n", "memory:\n  max_chars: 0\n", "memory:\n  user_max_chars: true\n"],
    )
    def test_invalid_memory_block_rejected(self, tmp_path: Path, bad: str) -> None:
        root = tmp_path / "agent"
        _write_agent(root, memory={"MEMORY.md": "Fact."}, config=_MINIMAL_CONFIG + bad)
        with pytest.raises(OmnigentError):
            parser.parse(root)
