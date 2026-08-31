"""Parse-only regression guard for the fs-council example bundle.

fs-council is the reference chair-coordinator bundle for the startup
protocol (``examples/fs-council/``): a council of coordinators must be
possible on its roster, its council seats must be dispatchable, and its
startup-council skill must be discovered from the bundle. These checks
are non-live so they run in the default suite; the protocol logic
itself is covered by ``tests/orchestration/``.
"""

from __future__ import annotations

from pathlib import Path

from omnigent.spec.parser import parse

_REPO_ROOT = Path(__file__).resolve().parents[2]
_FS_COUNCIL_DIR = _REPO_ROOT / "examples" / "fs-council"


def test_fs_council_bundle_parses_with_startup_council_skill() -> None:
    spec = parse(_FS_COUNCIL_DIR)
    assert spec.name == "fs-council"
    assert sorted(skill.name for skill in spec.skills) == ["startup-council"]


def test_fs_council_roster_spans_two_model_families() -> None:
    """A cross-family council must be possible on the declared roster.

    ``claude_code`` (Anthropic family) and ``codex`` (OpenAI family) are
    the minimum two-vendor roster; a single-family roster would make
    every council DEGRADED and every cross-vendor review impossible.
    """
    spec = parse(_FS_COUNCIL_DIR)
    names = [sub.name or "" for sub in spec.sub_agents]
    assert sorted(names) == ["claude_code", "codex"]
    harness_kinds = {sub.executor.harness_kind for sub in spec.sub_agents}
    assert len(harness_kinds) == 2, (
        f"fs-council's two seats must run different harness families; got {sorted(harness_kinds)}."
    )


def test_fs_council_declares_its_roster_as_dispatchable_agents() -> None:
    spec = parse(_FS_COUNCIL_DIR)
    assert sorted(spec.tools.agents) == ["claude_code", "codex"]
    # The chair dispatches only its declared roster: no free-form spawn.
    assert spec.spawn is False


def test_fs_council_prompt_binds_the_deterministic_checker() -> None:
    """The chair's authority is the checker, not its own confidence."""
    spec = parse(_FS_COUNCIL_DIR)
    assert spec.instructions is not None
    assert "omnigent.orchestration.checker" in spec.instructions
