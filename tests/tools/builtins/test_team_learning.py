"""Workspace JSONL for team_learning."""

from __future__ import annotations

import json
from pathlib import Path

from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.team_learning import TeamLearningTool


def _ctx(tmp_path: Path) -> ToolContext:
    return ToolContext(task_id="t", agent_id="omni", workspace=tmp_path, conversation_id="c1")


def test_record_then_recall_friction(tmp_path: Path) -> None:
    tool = TeamLearningTool()
    ctx = _ctx(tmp_path)
    rec = json.loads(
        tool.invoke(
            json.dumps(
                {
                    "action": "record",
                    "kind": "friction",
                    "summary": "do not close WHOCPA stage while validate pending",
                    "tags": ["whocpa", "premature-close"],
                }
            ),
            ctx,
        )
    )
    assert rec["ok"] is True
    hits = json.loads(
        tool.invoke(json.dumps({"action": "recall", "query": "whocpa"}), ctx)
    )
    assert hits["learnings"][0]["kind"] == "friction"
    log = tmp_path / ".omnigent" / "learnings.jsonl"
    assert log.is_file()


def test_schema_says_owner_never_names_tool() -> None:
    desc = TeamLearningTool.description()
    assert "owner never names" in desc.lower()
    assert "YOU call this" in desc
