"""find-skills is local routing, not npx skills add."""

from __future__ import annotations

import json
from pathlib import Path

from omnigent.knowledge.catalog import get_card, lookup
from omnigent.spec import load
from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.load_skill import LoadSkillTool

_BUNDLE = Path(__file__).resolve().parents[2] / "examples" / "fs-lead"


def test_find_skills_forbids_npx_add() -> None:
    spec = load(_BUNDLE)
    assert "find-skills" in {s.name for s in spec.skills}
    tool = LoadSkillTool(spec.skills, agent_root=_BUNDLE, skills_filter="none")
    body = tool.invoke(json.dumps({"name": "find-skills"}), ToolContext(task_id="t", agent_id="omni"))
    assert not body.startswith("Error:")
    assert "npx skills add" in body
    assert "Do not do that here" in body or "Do **not**" in body
    assert "knowledge_library" in body


def test_library_card_routes_to_find_skills() -> None:
    card = get_card("agent-skills/find-local")
    assert card is not None
    assert "npx skills add" in card.summary
    hits = lookup("find skills npx", group="agent-skills")
    assert hits[0].id == "agent-skills/find-local"
