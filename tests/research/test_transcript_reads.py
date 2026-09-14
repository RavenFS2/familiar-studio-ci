"""Tests for the read-side audit over native transcripts.

The platform gates writes and has never looked at reads, so an agent
opening a credentials file is invisible to it. These pins fix what
counts as a read, which reads get flagged for a human, and what
"outside the workspace" means when paths arrive in mixed flavors.
Read-audit framing adapted from Brain0-ai/brain0 (Apache-2.0).
"""

from __future__ import annotations

import json
from pathlib import Path

from omnigent.research.transcript_stats import (
    classify_sensitive_reads,
    parse_session_file,
)

_CWD = "/mnt/c/FamiliarStudio-build"


def _line(**extra: object) -> str:
    base: dict[str, object] = {"sessionId": "s1", "cwd": _CWD, "isSidechain": False}
    base.update(extra)
    return json.dumps(base)


def _read_call(tool: str, key: str, path: str, *, ts: str = "2026-08-31T10:00:00Z") -> str:
    return _line(
        type="assistant",
        timestamp=ts,
        message={
            "role": "assistant",
            "model": "claude-opus-5",
            "content": [
                {"type": "tool_use", "id": "t1", "name": tool, "input": {key: path}},
            ],
        },
    )


def _session(tmp_path: Path, lines: list[str], name: str = "s.jsonl") -> Path:
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# ── read collection ──────────────────────────────────────────────────────────


def test_reads_are_collected_separately_from_writes(tmp_path: Path) -> None:
    session = _session(
        tmp_path,
        [
            _read_call("Read", "file_path", "src\\app.py"),
            _read_call("Grep", "path", "docs"),
            _line(
                type="assistant",
                timestamp="2026-08-31T10:01:00Z",
                message={
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "t2",
                            "name": "Write",
                            "input": {"file_path": "src/app.py", "content": "x"},
                        }
                    ],
                },
            ),
        ],
    )
    stats = parse_session_file(session)
    # Backslashes normalized; reads and writes do not contaminate each other.
    assert stats.files_read == ("docs", "src/app.py")
    assert stats.files_touched == ("src/app.py",)
    assert stats.tool_calls == 3


def test_session_cwd_is_captured(tmp_path: Path) -> None:
    stats = parse_session_file(_session(tmp_path, [_read_call("Read", "file_path", "a.py")]))
    assert stats.cwd == _CWD


def test_pi_and_omnigent_read_aliases_count(tmp_path: Path) -> None:
    session = _session(
        tmp_path,
        [
            _read_call("read", "path", "one.py"),
            _read_call("sys_os_read", "path", "two.py"),
            _read_call("NotebookRead", "notebook_path", "nb.ipynb"),
        ],
    )
    assert parse_session_file(session).files_read == ("nb.ipynb", "one.py", "two.py")


def test_unknown_tool_is_neither_read_nor_write(tmp_path: Path) -> None:
    stats = parse_session_file(
        _session(tmp_path, [_read_call("WebFetch", "path", "https://example.com")])
    )
    assert stats.files_read == ()
    assert stats.files_touched == ()
    assert stats.tool_calls == 1


# ── sensitive-read flags ─────────────────────────────────────────────────────


def test_sensitive_reads_are_flagged_from_a_transcript(tmp_path: Path) -> None:
    session = _session(
        tmp_path,
        [
            _read_call("Read", "file_path", "/home/user/.ssh/id_rsa"),
            _read_call("Read", "file_path", "src/app.py", ts="2026-08-31T10:01:00Z"),
        ],
    )
    stats = parse_session_file(session)
    assert stats.sensitive_reads == ("/home/user/.ssh/id_rsa",)
    assert "src/app.py" in stats.files_read


def test_classifier_covers_the_usual_credential_shapes() -> None:
    flagged = classify_sensitive_reads(
        [
            "/home/user/.aws/credentials",
            "C:\\Users\\user\\.git-credentials",
            "project/.env",
            "deploy/tls/server.pem",
            "infra/secrets/prod.yaml",
            "src/main.py",
            "docs/readme.md",
        ]
    )
    # Sorted, and ASCII puts "/" before "C".
    assert flagged == (
        "/home/user/.aws/credentials",
        "C:/Users/user/.git-credentials",
        "deploy/tls/server.pem",
        "infra/secrets/prod.yaml",
        "project/.env",
    )


def test_classifier_is_case_insensitive_and_deduplicates() -> None:
    assert classify_sensitive_reads(["/HOME/U/.SSH/ID_RSA", "/HOME/U/.SSH/ID_RSA"]) == (
        "/HOME/U/.SSH/ID_RSA",
    )


def test_classifier_of_nothing_is_empty() -> None:
    assert classify_sensitive_reads([]) == ()
    assert classify_sensitive_reads(["", "   "]) == ()


# ── external reads ───────────────────────────────────────────────────────────


def test_reads_outside_the_workspace_are_flagged(tmp_path: Path) -> None:
    session = _session(
        tmp_path,
        [
            _read_call("Read", "file_path", f"{_CWD}/omnigent/cli.py"),
            _read_call("Read", "file_path", "/etc/passwd", ts="2026-08-31T10:01:00Z"),
            _read_call("Read", "file_path", "relative/inside.py", ts="2026-08-31T10:02:00Z"),
        ],
    )
    stats = parse_session_file(session)
    assert stats.external_reads == ("/etc/passwd",)


def test_windows_absolute_read_outside_workspace_is_flagged(tmp_path: Path) -> None:
    session = _session(
        tmp_path,
        [_read_call("Read", "file_path", "C:\\Windows\\System32\\drivers\\etc\\hosts")],
    )
    assert parse_session_file(session).external_reads == ("C:/Windows/System32/drivers/etc/hosts",)


def test_without_a_known_cwd_nothing_is_called_external(tmp_path: Path) -> None:
    # No cwd in the records: "outside" is unknowable, so it stays unflagged
    # rather than guessed.
    session = tmp_path / "nocwd.jsonl"
    session.write_text(
        json.dumps(
            {
                "type": "assistant",
                "sessionId": "s2",
                "timestamp": "2026-08-31T10:00:00Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "t1",
                            "name": "Read",
                            "input": {"file_path": "/etc/passwd"},
                        }
                    ],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    stats = parse_session_file(session)
    assert stats.cwd == ""
    assert stats.external_reads == ()
    # Still collected and still flagged as sensitive-shaped? /etc/passwd is
    # not in the credential marker set, so only the read itself is recorded.
    assert stats.files_read == ("/etc/passwd",)


def test_report_dict_carries_the_read_fields(tmp_path: Path) -> None:
    session = _session(tmp_path, [_read_call("Read", "file_path", "/home/u/.ssh/config")])
    payload = parse_session_file(session).to_dict()
    assert payload["files_read"] == ["/home/u/.ssh/config"]
    assert payload["sensitive_reads"] == ["/home/u/.ssh/config"]
    assert payload["cwd"] == _CWD
    assert json.loads(json.dumps(payload))["external_reads"] == ["/home/u/.ssh/config"]
