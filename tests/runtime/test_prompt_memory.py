"""build_instructions x memory: injection point and ordering."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.runtime.agent_memory import MEMORY_HOME_ENV_VAR, ensure_memory_home
from omnigent.runtime.prompt import build_instructions
from omnigent.spec.memory import MemoryConfig
from omnigent.spec.types import AgentSpec


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(MEMORY_HOME_ENV_VAR, str(tmp_path / "homes"))


def _memory_spec() -> AgentSpec:
    spec = AgentSpec(
        spec_version=1, name="memo", instructions="User prompt.", memory=MemoryConfig()
    )
    home = ensure_memory_home(spec)
    assert home is not None
    (home / "MEMORY.md").write_text("Durable fact.", encoding="utf-8")
    return spec


class TestMemoryInjection:
    def test_snapshot_rendered_fresh_at_build_time(self) -> None:
        spec = _memory_spec()
        assert "Durable fact." in build_instructions(spec, None, [])
        # The spec is untouched — a later build sees updated memory.
        assert spec.instructions == "User prompt."
        home = ensure_memory_home(spec)
        assert home is not None
        (home / "MEMORY.md").write_text("Updated fact.", encoding="utf-8")
        assert "Updated fact." in build_instructions(spec, None, [])

    def test_user_parts_precede_memory_which_precedes_framework(self) -> None:
        spec = _memory_spec()
        result = build_instructions(
            spec, "Per-request text.", [], framework_instructions=("Lifecycle text.",)
        )
        assert (
            result.index("User prompt.")
            < result.index("Per-request text.")
            < result.index("Durable fact.")
            < result.index("Lifecycle text.")
        )

    def test_no_memory_spec_unchanged(self) -> None:
        spec = AgentSpec(spec_version=1, name="plain", instructions="User prompt.")
        assert build_instructions(spec, None, []) == "User prompt."
