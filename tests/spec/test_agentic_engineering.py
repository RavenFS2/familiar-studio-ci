"""agentic-engineering is the ECC idea, not ecc-universal."""

from __future__ import annotations

import json
from pathlib import Path

from omnigent.knowledge.catalog import get_card, lookup
from omnigent.spec import load
from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.load_skill import LoadSkillTool

_BUNDLE = Path(__file__).resolve().parents[2] / "examples" / "fs-lead"


def test_load_skill_agentic_engineering_forbids_ecc_install() -> None:
    spec = load(_BUNDLE)
    assert "agentic-engineering" in {s.name for s in spec.skills}
    tool = LoadSkillTool(spec.skills, agent_root=_BUNDLE, skills_filter="none")
    body = tool.invoke(
        json.dumps({"name": "agentic-engineering"}),
        ToolContext(task_id="t", agent_id="omni"),
    )
    assert not body.startswith("Error:")
    assert "15-minute" in body
    assert "npx ecc-universal" in body
    assert "Do not" in body
    assert "owner never names" in body.lower() or "never names this skill" in body
    assert "claude_code" in body
    assert "muse" in body
    assert "pi" in body
    assert "You invoke this" in body or "Talking to Jarvis" in body


def test_library_card_routes_to_agentic_engineering() -> None:
    card = get_card("agentic-engineering/15-min-eval")
    assert card is not None
    assert "npx ecc-universal" in card.summary
    assert "load_skill agentic-engineering" in card.summary
    hits = lookup("15 minute eval routing ecc", group="agentic-engineering")
    assert hits[0].id == "agentic-engineering/15-min-eval"
