"""Bundle prompts may only name skills that exist (dogfood 2026-09-03 P3-5)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
_SKILL_REF = re.compile(r"""load_skill\(\s*["']([^"']+)["']""")


def _configs() -> list[Path]:
    return sorted(_EXAMPLES.glob("*/config.yaml")) + sorted(
        _EXAMPLES.glob("*/agents/*/config.yaml")
    )


@pytest.mark.parametrize("config", _configs(), ids=lambda p: str(p.relative_to(_EXAMPLES)))
def test_prompt_skill_references_exist_on_disk(config: Path) -> None:
    text = config.read_text(encoding="utf-8")
    referenced = set(_SKILL_REF.findall(text))
    if not referenced:
        return
    bundle_root = config.parent
    available: set[str] = set()
    for root in (bundle_root, bundle_root.parent, bundle_root.parent.parent):
        skills_dir = root / "skills"
        if skills_dir.is_dir():
            available |= {p.name for p in skills_dir.iterdir() if p.is_dir()}
    missing = sorted(referenced - available)
    assert not missing, f"{config} names skills that are not shipped: {missing}"


def test_fs_lead_prompt_tells_the_coordinator_where_skills_come_from() -> None:
    text = (_EXAMPLES / "fs-lead" / "config.yaml").read_text(encoding="utf-8")
    assert "artifact_manifest" in text and "VOID" in text
    assert "load_skill" in text
