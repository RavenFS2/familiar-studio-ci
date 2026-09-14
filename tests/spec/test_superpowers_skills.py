"""Superpowers-as-idea skills are on fs-lead and say the agent auto-loads them."""

from __future__ import annotations

import json
from pathlib import Path

from omnigent.spec import load
from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.load_skill import LoadSkillTool

_BUNDLE = Path(__file__).resolve().parents[2] / "examples" / "fs-lead"
_NAMES = (
    "using-superpowers",
    "test-driven-development",
    "systematic-debugging",
    "verification-before-completion",
)


def test_fs_lead_discovers_superpowers_skills() -> None:
    spec = load(_BUNDLE)
    names = {s.name for s in spec.skills}
    for name in _NAMES:
        assert name in names


def test_using_superpowers_says_agent_loads_it() -> None:
    spec = load(_BUNDLE)
    tool = LoadSkillTool(spec.skills, agent_root=_BUNDLE, skills_filter="none")
    ctx = ToolContext(task_id="t", agent_id="fs-lead")
    body = tool.invoke(json.dumps({"name": "using-superpowers"}), ctx)
    assert not body.startswith("Error:")
    assert "owner only talks to Jarvis" in body
    assert "load_skill" in body
    assert "test-driven-development" in body
