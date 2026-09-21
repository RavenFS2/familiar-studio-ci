"""Consumer tests for the workspace transcript diagnostic tool."""

import json
from pathlib import Path

import pytest

from omnigent.tools.base import ToolContext
from omnigent.tools.builtins import get_builtin_tool


def invoke(workspace: Path | None, **args):
    tool = get_builtin_tool("session_diagnostics")
    assert tool is not None
    return json.loads(tool.invoke(json.dumps(args), ToolContext("task", "agent", workspace)))


def test_real_transcript_analysis_and_usage(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-09-08T10:00:00Z",
                "message": {
                    "model": "claude-test",
                    "usage": {"input_tokens": 20, "output_tokens": 7},
                    "content": [{"type": "text", "text": "PRIVATE ANSWER"}],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    result = invoke(tmp_path, transcript="session.jsonl", declared_paths=["app.py"])
    assert result["status"] == "ok"
    assert result["stats"]["output_tokens"] == 7
    assert result["usage_blocks"][0]["output_tokens"] == 7
    assert result["drift"]["no_op_completion"] is True
    assert "PRIVATE ANSWER" not in json.dumps(result)


@pytest.mark.parametrize("name", ["../outside.jsonl", "missing.jsonl", "folder"])
def test_missing_and_outside_fail_explicitly(tmp_path, name):
    (tmp_path / "folder").mkdir()
    result = invoke(tmp_path, transcript=name)
    assert result["status"] == "unavailable"


def test_missing_workspace_does_not_fall_back_to_process_cwd():
    assert invoke(None, transcript="session.jsonl")["status"] == "unavailable"


def test_empty_or_unrecognized_format_is_not_success(tmp_path):
    (tmp_path / "session.jsonl").write_text('{"other":"format"}\n', encoding="utf-8")
    assert invoke(tmp_path, transcript="session.jsonl")["status"] == "unavailable"


def test_invalid_declared_paths_rejected(tmp_path):
    assert (
        invoke(tmp_path, transcript="session.jsonl", declared_paths="app.py")["status"]
        == "unavailable"
    )


def test_extreme_timestamp_is_unavailable_instead_of_crashing(tmp_path):
    (tmp_path / "session.jsonl").write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "9999-12-31T23:59:59Z",
                "message": {
                    "usage": {"output_tokens": 1},
                    "content": [{"type": "text", "text": "done"}],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert invoke(tmp_path, transcript="session.jsonl")["status"] == "unavailable"
