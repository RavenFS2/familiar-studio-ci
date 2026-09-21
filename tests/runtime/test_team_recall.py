"""Workspace learnings must reach the agent without the agent asking."""

from __future__ import annotations

import json

import pytest

from omnigent.runtime.prompt import runtime_framework_instructions
from omnigent.runtime.team_recall import (
    MAX_JOURNAL_LINES,
    MAX_RECALLED,
    load_journal,
    render_recall,
    team_recall_framework_instructions,
)


def write_journal(workspace, entries):
    path = workspace / ".omnigent" / "learnings.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(entry, ensure_ascii=False) for entry in entries) + "\n",
        encoding="utf-8",
    )
    return path


def entry(identifier, summary, kind="friction", tags=("build",)):
    return {
        "id": identifier,
        "kind": kind,
        "summary": summary,
        "tags": list(tags),
        "source": "test",
    }


def test_recorded_learnings_reach_the_prompt_without_a_tool_call(tmp_path):
    write_journal(tmp_path, [entry("a", "The installer needs the shortcut rebuilt")])
    instructions = team_recall_framework_instructions(tmp_path)
    assert len(instructions) == 1
    assert "The installer needs the shortcut rebuilt" in instructions[0]
    assert "team_learning" in instructions[0]


def test_newest_first_and_bounded(tmp_path):
    write_journal(tmp_path, [entry(str(i), f"lesson {i}") for i in range(MAX_RECALLED + 5)])
    block = render_recall(load_journal(tmp_path))
    assert block is not None
    body = [line for line in block.splitlines() if line.startswith("- ")]
    assert len(body) == MAX_RECALLED
    assert f"lesson {MAX_RECALLED + 4}" in body[0]


def test_tags_and_kind_are_carried(tmp_path):
    write_journal(tmp_path, [entry("a", "Prefer the native exe", kind="rule", tags=("windows",))])
    block = render_recall(load_journal(tmp_path))
    assert block is not None
    assert "- (rule) Prefer the native exe [windows]" in block


@pytest.mark.parametrize(
    "prepare",
    [
        pytest.param(lambda path: None, id="no-journal"),
        pytest.param(lambda path: write_journal(path, []), id="empty-journal"),
        pytest.param(
            lambda path: (path / ".omnigent").mkdir(parents=True, exist_ok=True), id="no-file"
        ),
    ],
)
def test_absent_or_empty_journal_says_nothing(tmp_path, prepare):
    prepare(tmp_path)
    assert team_recall_framework_instructions(tmp_path) == ()


def test_malformed_lines_are_skipped_not_fatal(tmp_path):
    path = write_journal(tmp_path, [entry("a", "kept")])
    path.write_text(
        "not json\n"
        + json.dumps({"nonsense": True})
        + "\n"
        + json.dumps(entry("b", "kept"))
        + "\n",
        encoding="utf-8",
    )
    block = render_recall(load_journal(tmp_path))
    assert block is not None and "kept" in block


def test_an_oversized_journal_is_refused_whole(tmp_path):
    """Matches the builtin's own file bound rather than truncating silently."""
    write_journal(tmp_path, [entry(str(i), f"lesson {i}") for i in range(MAX_JOURNAL_LINES + 1)])
    assert load_journal(tmp_path) == ()


def test_no_workspace_is_not_an_error():
    assert team_recall_framework_instructions(None) == ()


def test_unreadable_workspace_degrades_silently(tmp_path, monkeypatch):
    write_journal(tmp_path, [entry("a", "unreadable")])
    monkeypatch.setattr(
        "pathlib.Path.read_text",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk")),
    )
    assert team_recall_framework_instructions(tmp_path) == ()


def test_framework_seam_carries_recall_and_omitting_it_changes_nothing(tmp_path):
    """The seam is additive: no workspace yields exactly the old instructions."""
    write_journal(tmp_path, [entry("a", "Rebuild after touching the backend")])
    without = runtime_framework_instructions(None)
    with_workspace = runtime_framework_instructions(None, workspace=tmp_path)
    assert len(with_workspace) == len(without) + 1
    assert any("Rebuild after touching the backend" in part for part in with_workspace)
    assert not any("Rebuild after touching the backend" in part for part in without)
