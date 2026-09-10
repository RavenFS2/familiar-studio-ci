"""Tests for the vendor-native transcript stats + drift check.

Fixtures are synthetic but shaped exactly like a live Claude Code store
(record types, message/usage/tool block keys verified against a real
``~/.claude/projects/<slug>/*.jsonl`` transcript). No real transcripts are
committed — they carry private session content.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from omnigent.research.transcript_stats import (
    DriftReport,
    claude_project_dir,
    drift_check,
    main,
    parse_session_file,
    scan_transcripts,
)

_SESSION_ID = "0f9b2f6a2f6a4f6a8f6a2f6a4f6a8f6a"


def _record(record_type: str, **extra: Any) -> str:
    base: dict[str, Any] = {
        "type": record_type,
        "sessionId": _SESSION_ID,
        "cwd": "D:\\Some Project",
        "version": "2.1.0",
        "isSidechain": False,
    }
    base.update(extra)
    return json.dumps(base)


def _user(text: str, *, timestamp: str, sidechain: bool = False) -> str:
    return _record(
        "user",
        timestamp=timestamp,
        isSidechain=sidechain,
        message={"role": "user", "content": [{"type": "text", "text": text}]},
    )


def _tool_result(*, is_error: bool, timestamp: str) -> str:
    block: dict[str, Any] = {"tool_use_id": "toolu_1", "type": "tool_result", "content": "out"}
    if is_error:
        block["is_error"] = True
    return _record(
        "user",
        timestamp=timestamp,
        message={"role": "user", "content": [block]},
    )


def _assistant(
    *,
    timestamp: str,
    text: str | None = None,
    tool: tuple[str, dict[str, Any]] | None = None,
    usage: dict[str, int] | None = None,
    api_error: bool = False,
    model: str = "claude-opus-5",
) -> str:
    content: list[dict[str, Any]] = []
    if text is not None:
        content.append({"type": "text", "text": text})
    if tool is not None:
        name, tool_input = tool
        content.append(
            {"type": "tool_use", "id": "toolu_1", "name": name, "input": tool_input, "caller": "x"}
        )
    message: dict[str, Any] = {"role": "assistant", "model": model, "content": content}
    if usage is not None:
        message["usage"] = usage
    extra: dict[str, Any] = {"timestamp": timestamp, "message": message}
    if api_error:
        extra["isApiErrorMessage"] = True
        extra["error"] = "API error"
    return _record("assistant", **extra)


def _write_session(path: Path, lines: list[str]) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _normal_session(path: Path) -> Path:
    return _write_session(
        path,
        [
            _record("mode", mode="default"),
            _user("сделай задачу", timestamp="2026-08-31T10:00:00.000Z"),
            _assistant(
                timestamp="2026-08-31T10:00:05.000Z",
                tool=("Write", {"file_path": "src\\app.py", "content": "x"}),
                usage={"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 50},
            ),
            _tool_result(is_error=False, timestamp="2026-08-31T10:00:06.000Z"),
            _assistant(
                timestamp="2026-08-31T10:00:09.000Z",
                tool=("Edit", {"file_path": "src/app.py"}),
                usage={"input_tokens": 40, "output_tokens": 10},
            ),
            _tool_result(is_error=True, timestamp="2026-08-31T10:00:10.000Z"),
            _assistant(
                timestamp="2026-08-31T10:00:20.000Z",
                text="Готово.",
                usage={"input_tokens": 30, "output_tokens": 15},
            ),
            _record("last-prompt", lastPrompt="сделай задачу"),
        ],
    )


# ── parse_session_file ───────────────────────────────────────────────────────


def test_parse_counts_turns_tools_errors_files_usage(tmp_path: Path) -> None:
    stats = parse_session_file(_normal_session(tmp_path / "s1.jsonl"))
    assert stats.session_id == _SESSION_ID
    assert stats.user_turns == 1  # tool_result-only user lines are plumbing
    assert stats.assistant_messages == 3
    assert stats.tool_calls == 2
    assert stats.tool_errors == 1
    assert stats.files_touched == ("src/app.py",)  # backslashes normalized, deduped
    assert stats.models == ("claude-opus-5",)
    assert stats.input_tokens == 170
    assert stats.output_tokens == 45
    assert stats.cache_read_tokens == 50
    assert stats.started_at == "2026-08-31T10:00:00.000Z"
    assert stats.ended_at == "2026-08-31T10:00:20.000Z"
    assert stats.ended_with_assistant_text is True
    assert stats.api_errors == 0
    assert stats.malformed_lines == 0


def test_aborted_session_reads_as_unclean_end(tmp_path: Path) -> None:
    # Ends on a pending tool call with no closing assistant text — the
    # "stopped mid-work" shape (killed session, dead runner).
    path = _write_session(
        tmp_path / "s2.jsonl",
        [
            _user("почини", timestamp="2026-08-31T11:00:00.000Z"),
            _assistant(
                timestamp="2026-08-31T11:00:03.000Z",
                tool=("Write", {"file_path": "a.txt"}),
            ),
        ],
    )
    stats = parse_session_file(path)
    assert stats.ended_with_assistant_text is False
    assert stats.tool_calls == 1


def test_api_error_line_counts_and_does_not_end_clean(tmp_path: Path) -> None:
    # The quota-refusal class: assistant record flagged isApiErrorMessage
    # (observed live: "You've hit your session limit").
    path = _write_session(
        tmp_path / "s3.jsonl",
        [
            _user("продолжай", timestamp="2026-08-31T12:00:00.000Z"),
            _assistant(
                timestamp="2026-08-31T12:00:02.000Z",
                text="You've hit your session limit",
                api_error=True,
            ),
        ],
    )
    stats = parse_session_file(path)
    assert stats.api_errors == 1
    assert stats.ended_with_assistant_text is False


def test_malformed_lines_are_counted_not_fatal(tmp_path: Path) -> None:
    path = _write_session(
        tmp_path / "s4.jsonl",
        [
            "{not json",
            '"just a string"',
            _user("привет", timestamp="2026-08-31T13:00:00.000Z"),
        ],
    )
    stats = parse_session_file(path)
    assert stats.malformed_lines == 2
    assert stats.user_turns == 1


def test_sidechain_records_excluded_from_turns(tmp_path: Path) -> None:
    path = _write_session(
        tmp_path / "s5.jsonl",
        [
            _user("основной ход", timestamp="2026-08-31T14:00:00.000Z"),
            _user("субагент", timestamp="2026-08-31T14:00:01.000Z", sidechain=True),
        ],
    )
    stats = parse_session_file(path)
    assert stats.user_turns == 1
    assert stats.sidechain_records == 1


def test_empty_file_yields_zeroed_stats(tmp_path: Path) -> None:
    path = tmp_path / "empty.jsonl"
    path.write_text("", encoding="utf-8")
    stats = parse_session_file(path)
    assert stats.user_turns == 0
    assert stats.started_at is None
    assert stats.session_id == "empty"  # falls back to the file stem


# ── scan_transcripts + project dir mapping ───────────────────────────────────


def test_scan_transcripts_parses_all_sessions(tmp_path: Path) -> None:
    _normal_session(tmp_path / "a.jsonl")
    _write_session(
        tmp_path / "b.jsonl",
        [_user("второй", timestamp="2026-08-31T15:00:00.000Z")],
    )
    (tmp_path / "notes.txt").write_text("ignored", encoding="utf-8")
    sessions = scan_transcripts(tmp_path)
    assert len(sessions) == 2
    assert scan_transcripts(tmp_path / "missing") == []


def test_claude_project_dir_slug_matches_live_store(tmp_path: Path) -> None:
    # Verified against the real store: "D:\Raven CLI" → "D--Raven-CLI".
    got = claude_project_dir("D:\\Raven CLI", claude_home=tmp_path)
    assert got == tmp_path / "projects" / "D--Raven-CLI"
    got_posix = claude_project_dir("/mnt/c/FamiliarStudio-build", claude_home=tmp_path)
    assert got_posix.name == "-mnt-c-FamiliarStudio-build"


# ── drift_check (agenttrail idea) ────────────────────────────────────────────


def test_drift_aligned_is_clean() -> None:
    report = drift_check(["src"], ["src/app.py", "src\\deep\\mod.py"])
    assert report == DriftReport()
    assert report.clean


def test_drift_flags_undeclared_and_untouched() -> None:
    report = drift_check(["src", "docs"], ["src/app.py", "/etc/passwd"])
    assert report.undeclared_touched == ("/etc/passwd",)
    assert report.declared_untouched == ("docs",)
    assert not report.clean


def test_drift_no_op_completion() -> None:
    # Declared scope, touched nothing — "claims done while doing nothing".
    report = drift_check(["src"], [])
    assert report.no_op_completion
    assert not report.clean


def test_drift_without_declaration_is_clean() -> None:
    # No claim was made — the check gates declared scope, it invents none.
    assert drift_check([], ["anything.py"]).clean


def test_drift_prefix_boundary_is_exact() -> None:
    # "src" must not cover "src-extra/…" (string prefix ≠ path prefix).
    report = drift_check(["src"], ["src-extra/x.py"])
    assert report.undeclared_touched == ("src-extra/x.py",)


# ── CLI ──────────────────────────────────────────────────────────────────────


def test_main_prints_json_for_file_and_dir(tmp_path: Path, capsys) -> None:
    session = _normal_session(tmp_path / "s.jsonl")
    assert main([str(session)]) == 0
    single = json.loads(capsys.readouterr().out)
    assert single["tool_calls"] == 2

    assert main([str(tmp_path)]) == 0
    listing = json.loads(capsys.readouterr().out)
    assert listing["count"] == 1

    assert main([str(tmp_path / "nope")]) == 2
    assert "error" in json.loads(capsys.readouterr().out)

    assert main([]) == 2
    capsys.readouterr()
