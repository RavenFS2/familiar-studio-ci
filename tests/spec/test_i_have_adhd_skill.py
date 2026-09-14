"""i-have-adhd is loadable on fs-lead and names a chair-only contract."""

from __future__ import annotations

import json
from pathlib import Path

from omnigent.spec import load
from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.load_skill import LoadSkillTool

_BUNDLE = Path(__file__).resolve().parents[2] / "examples" / "fs-lead"


def test_fs_lead_discovers_i_have_adhd() -> None:
    spec = load(_BUNDLE)
    names = {s.name for s in spec.skills}
    assert "i-have-adhd" in names


def test_load_skill_returns_fs_wiring_and_no_always_on_hooks() -> None:
    spec = load(_BUNDLE)
    tool = LoadSkillTool(spec.skills, agent_root=_BUNDLE, skills_filter="none")
    ctx = ToolContext(task_id="t", agent_id="fs-lead")
    body = tool.invoke(json.dumps({"name": "i-have-adhd"}), ctx)
    assert body.startswith("Error:") is False
    assert "FS wiring (Familiar Studio)" in body
    assert "omni and Jarvis only" in body
    assert "Do not wait for a phrase" in body
    assert "Lead with the next action" in body
    assert "Do not ship Claude/Codex SessionStart hooks" in body
    assert ".i-have-adhd-always" not in body
