"""diagram-design skill is auto-loaded by the chair, not named by the owner."""

from __future__ import annotations

import json
from pathlib import Path

from omnigent.spec import load
from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.load_skill import LoadSkillTool

_BUNDLE = Path(__file__).resolve().parents[2] / "examples" / "fs-lead"


def test_load_skill_diagram_design() -> None:
    spec = load(_BUNDLE)
    assert "diagram-design" in {s.name for s in spec.skills}
    tool = LoadSkillTool(spec.skills, agent_root=_BUNDLE, skills_filter="none")
    body = tool.invoke(json.dumps({"name": "diagram-design"}), ToolContext(task_id="t", agent_id="omni"))
    assert not body.startswith("Error:")
    assert "Do not emit Mermaid" in body
    assert "You call" in body and "load_skill" in body
