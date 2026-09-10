"""Read-only per-session stats over vendor-native agent transcripts.

The platform's own ``chat.db`` carries no task-completion signal — the
known metric gap ("91% is turns, not tasks"). But the vendor CLIs the
runner drives keep richer native session stores on disk; parsing them
read-only yields evidence chat.db lacks: tool errors, API-error refusals
(the quota class), files actually touched, token usage, and whether a
session ended with a real assistant answer or just stopped.

This module covers the Claude Code store (``~/.claude/projects/<slug>/
*.jsonl``, one JSON record per line); the adapter-per-vendor shape and the
path/format map are adapted from iAmCorey/Wake (MIT), and the JSONL
usage-accounting approach from ccusage (MIT). The declared-vs-observed
:func:`drift_check` is the sodiumsun/agenttrail (MIT) idea: diff what an
agent said it would touch against what its tools actually touched — a
cheap complement to the "gate that passes without working" lesson.

Everything here is pure parsing over local files: no network, no writes.
CLI (``python -m omnigent.research.transcript_stats <file-or-dir>``)
prints JSON so shell-capable agents (fs-reflector) can consume it. Exit
codes follow the small-contract convention: 0 ok, 1 failure, 2 usage
error (HKUDS/CLI-Anything, Apache-2.0).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Tool names whose input names a file path being mutated — Claude Code
# native tools plus the Omnigent/pi aliases, same lockstep set the write
# policies gate.
_WRITE_TOOLS = frozenset(
    {"Write", "Edit", "MultiEdit", "NotebookEdit", "write", "edit", "sys_os_write", "sys_os_edit"}
)
_PATH_KEYS = ("file_path", "notebook_path", "path")

# Read-side tools. The platform gates WRITES (worktree_guard,
# path_confined_writes) but has never looked at what an agent READ, so an
# agent opening ~/.ssh or a credentials file is invisible today. The
# read-audit framing is adapted from Brain0-ai/brain0 (Apache-2.0), whose
# decision graph includes a DLP audit of what agents read.
_READ_TOOLS = frozenset(
    {"Read", "read", "NotebookRead", "sys_os_read", "Grep", "Glob", "sys_os_search"}
)

# Heuristic markers for a read worth a human glance. Deliberately
# over-inclusive: this produces a FLAG for review, never a verdict, so a
# false positive costs a glance while a miss costs a leaked credential.
# Matched case-insensitively against the forward-slash-normalized path.
_SENSITIVE_READ_PATTERNS: tuple[str, ...] = (
    "/.ssh/",
    "/.aws/credentials",
    "/.aws/config",
    "/.netrc",
    "/.git-credentials",
    "/.gnupg/",
    "/.docker/config.json",
    "/.kube/config",
    "/.npmrc",
    "/.pypirc",
    "id_rsa",
    "id_ed25519",
    ".pem",
    ".p12",
    ".pfx",
    "credentials.json",
    "secrets",
    ".env",
)

_SLUG_RE = re.compile(r"[^A-Za-z0-9-]")


def _normalize_path(value: str) -> str:
    """Forward slashes, trimmed — the comparable form used throughout."""
    return value.strip().replace("\\", "/")


def classify_sensitive_reads(paths: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    """
    Return the subset of paths that match a sensitive-read marker.

    :param paths: Read targets, in any path flavor.
    :returns: Matching paths, sorted and deduplicated.
    """
    flagged = {
        normalized
        for path in paths or ()
        if (normalized := _normalize_path(path))
        and any(marker in normalized.lower() for marker in _SENSITIVE_READ_PATTERNS)
    }
    return tuple(sorted(flagged))


def _is_external_read(path: str, cwd: str) -> bool:
    """
    Whether an ABSOLUTE read target sits outside the session workspace.

    Relative targets are workspace-relative by construction and are never
    external. With no known ``cwd`` nothing can be judged external — the
    honest answer is "unknown", which reads as not-flagged.

    :param path: The read target (normalized or raw).
    :param cwd: The session working directory, or ``""`` when unknown.
    :returns: ``True`` only when the path is provably outside ``cwd``.
    """
    normalized = _normalize_path(path)
    root = _normalize_path(cwd).rstrip("/")
    if not root or not normalized:
        return False
    absolute = normalized.startswith("/") or (
        len(normalized) > 1 and normalized[0].isascii() and normalized[1] == ":"
    )
    if not absolute:
        return False
    lowered, lowered_root = normalized.lower(), root.lower()
    return lowered != lowered_root and not lowered.startswith(lowered_root + "/")


def claude_project_dir(cwd: str | Path, claude_home: str | Path | None = None) -> Path:
    """Return the Claude Code transcript directory for a working directory.

    Claude Code keys its per-project session store by a slug of the cwd in
    which every non ``[A-Za-z0-9-]`` character becomes ``-`` (verified
    against a live store: ``D:\\Raven CLI`` → ``D--Raven-CLI``).

    :param cwd: The working directory a session ran in.
    :param claude_home: Override for ``~/.claude`` (tests, WSL homes).
    :returns: ``<claude_home>/projects/<slug>`` (existence not checked).
    """
    home = Path(claude_home) if claude_home is not None else Path.home() / ".claude"
    return home / "projects" / _SLUG_RE.sub("-", str(cwd))


@dataclass(frozen=True, slots=True)
class SessionStats:
    """Aggregated read-only facts about one native session transcript."""

    session_id: str
    path: str
    started_at: str | None
    ended_at: str | None
    user_turns: int
    assistant_messages: int
    api_errors: int
    tool_calls: int
    tool_errors: int
    files_touched: tuple[str, ...]
    models: tuple[str, ...]
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    sidechain_records: int
    malformed_lines: int
    ended_with_assistant_text: bool
    cwd: str = ""
    files_read: tuple[str, ...] = ()
    sensitive_reads: tuple[str, ...] = ()
    external_reads: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """:returns: A JSON-serializable dict of this record."""
        return {
            "session_id": self.session_id,
            "path": self.path,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "user_turns": self.user_turns,
            "assistant_messages": self.assistant_messages,
            "api_errors": self.api_errors,
            "tool_calls": self.tool_calls,
            "tool_errors": self.tool_errors,
            "files_touched": list(self.files_touched),
            "models": list(self.models),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_creation_tokens": self.cache_creation_tokens,
            "sidechain_records": self.sidechain_records,
            "malformed_lines": self.malformed_lines,
            "ended_with_assistant_text": self.ended_with_assistant_text,
            "cwd": self.cwd,
            "files_read": list(self.files_read),
            "sensitive_reads": list(self.sensitive_reads),
            "external_reads": list(self.external_reads),
        }


@dataclass(frozen=True, slots=True)
class UsageEvent:
    """One assistant message's token usage at a point in time.

    The per-event stream feeding the 5-hour billing-block math in
    :mod:`omnigent.research.usage_blocks` (approach adapted from
    ccusage, MIT).
    """

    timestamp: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int


def iter_usage_events(path: str | Path) -> list[UsageEvent]:
    """Extract timestamped usage events from one session transcript.

    Only assistant records carrying both a timestamp and a ``usage``
    object contribute; everything else (malformed lines included) is
    skipped silently — this is a best-effort usage stream, not an
    integrity check (that is :func:`parse_session_file`).

    :param path: The ``.jsonl`` transcript file.
    :returns: Events in file order.
    """
    events: list[UsageEvent] = []
    with Path(path).open(encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            raw = raw.strip()
            if not raw:
                continue
            try:
                record = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(record, dict) or record.get("type") != "assistant":
                continue
            timestamp = record.get("timestamp")
            message = record.get("message")
            if not isinstance(timestamp, str) or not timestamp or not isinstance(message, dict):
                continue
            usage = message.get("usage")
            if not isinstance(usage, dict):
                continue
            events.append(
                UsageEvent(
                    timestamp=timestamp,
                    input_tokens=_int_field(usage, "input_tokens"),
                    output_tokens=_int_field(usage, "output_tokens"),
                    cache_read_tokens=_int_field(usage, "cache_read_input_tokens"),
                    cache_creation_tokens=_int_field(usage, "cache_creation_input_tokens"),
                )
            )
    return events


def _content_blocks(message: Any) -> list[dict[str, Any]]:
    """Return a message's content as a list of block dicts ('' text → [])."""
    if not isinstance(message, dict):
        return []
    content = message.get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if isinstance(content, list):
        return [block for block in content if isinstance(block, dict)]
    return []


def _int_field(mapping: dict[str, Any], key: str) -> int:
    value = mapping.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def parse_session_file(path: str | Path) -> SessionStats:
    """Parse one Claude Code session JSONL into :class:`SessionStats`.

    Streaming and defensive: a malformed line is counted, never fatal;
    unknown record types are ignored. ``user_turns`` counts user records
    carrying real text (tool_result-only user lines are tool plumbing);
    sidechain (sub-agent) records are counted separately and excluded from
    the turn counts, mirroring how the transcripts distinguish them.

    :param path: The ``.jsonl`` transcript file.
    :returns: The aggregated stats (empty file → zeroed stats).
    """
    source = Path(path)
    session_id = source.stem
    started_at: str | None = None
    ended_at: str | None = None
    user_turns = 0
    assistant_messages = 0
    api_errors = 0
    tool_calls = 0
    tool_errors = 0
    files_touched: set[str] = set()
    files_read: set[str] = set()
    cwd = ""
    models: dict[str, None] = {}
    input_tokens = output_tokens = cache_read = cache_creation = 0
    sidechain_records = 0
    malformed = 0
    ended_with_text = False

    with source.open(encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            raw = raw.strip()
            if not raw:
                continue
            try:
                record = json.loads(raw)
            except ValueError:
                malformed += 1
                continue
            if not isinstance(record, dict):
                malformed += 1
                continue

            record_type = record.get("type")
            timestamp = record.get("timestamp")
            if isinstance(timestamp, str) and timestamp:
                if started_at is None:
                    started_at = timestamp
                ended_at = timestamp

            sid = record.get("sessionId")
            if isinstance(sid, str) and sid:
                session_id = sid

            if not cwd:
                raw_cwd = record.get("cwd")
                if isinstance(raw_cwd, str) and raw_cwd.strip():
                    cwd = _normalize_path(raw_cwd)

            if record.get("isSidechain") is True:
                sidechain_records += 1

            if record_type == "user":
                blocks = _content_blocks(record.get("message"))
                has_text = any(
                    block.get("type") == "text" and str(block.get("text") or "").strip()
                    for block in blocks
                )
                if has_text and record.get("isSidechain") is not True:
                    user_turns += 1
                for block in blocks:
                    if block.get("type") == "tool_result":
                        if block.get("is_error"):
                            tool_errors += 1
            elif record_type == "assistant":
                message = record.get("message")
                blocks = _content_blocks(message)
                if record.get("isSidechain") is not True:
                    assistant_messages += 1
                if record.get("isApiErrorMessage"):
                    api_errors += 1
                has_text = False
                for block in blocks:
                    block_type = block.get("type")
                    if block_type == "text" and str(block.get("text") or "").strip():
                        has_text = True
                    elif block_type == "tool_use":
                        tool_calls += 1
                        name = block.get("name")
                        tool_input = block.get("input")
                        if isinstance(name, str) and isinstance(tool_input, dict):
                            sink: set[str] | None = None
                            if name in _WRITE_TOOLS:
                                sink = files_touched
                            elif name in _READ_TOOLS:
                                sink = files_read
                            if sink is not None:
                                for key in _PATH_KEYS:
                                    target = tool_input.get(key)
                                    if isinstance(target, str) and target.strip():
                                        sink.add(_normalize_path(target))
                                        break
                if record.get("isSidechain") is not True:
                    ended_with_text = has_text and not record.get("isApiErrorMessage")
                if isinstance(message, dict):
                    model = message.get("model")
                    if isinstance(model, str) and model:
                        models[model] = None
                    usage = message.get("usage")
                    if isinstance(usage, dict):
                        input_tokens += _int_field(usage, "input_tokens")
                        output_tokens += _int_field(usage, "output_tokens")
                        cache_read += _int_field(usage, "cache_read_input_tokens")
                        cache_creation += _int_field(usage, "cache_creation_input_tokens")

    return SessionStats(
        session_id=session_id,
        path=str(source),
        started_at=started_at,
        ended_at=ended_at,
        user_turns=user_turns,
        assistant_messages=assistant_messages,
        api_errors=api_errors,
        tool_calls=tool_calls,
        tool_errors=tool_errors,
        files_touched=tuple(sorted(files_touched)),
        models=tuple(models),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        cache_creation_tokens=cache_creation,
        sidechain_records=sidechain_records,
        malformed_lines=malformed,
        ended_with_assistant_text=ended_with_text,
        cwd=cwd,
        files_read=tuple(sorted(files_read)),
        sensitive_reads=classify_sensitive_reads(sorted(files_read)),
        external_reads=tuple(sorted(path for path in files_read if _is_external_read(path, cwd))),
    )


def scan_transcripts(root: str | Path) -> list[SessionStats]:
    """Parse every ``*.jsonl`` under a transcript directory (sorted by mtime).

    :param root: The project transcript directory.
    :returns: Stats per session file, oldest first; missing dir → ``[]``.
    """
    directory = Path(root)
    if not directory.is_dir():
        return []
    files = sorted(directory.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    return [parse_session_file(p) for p in files]


# ── declared-vs-observed drift (agenttrail idea) ─────────────────────────────


@dataclass(frozen=True, slots=True)
class DriftReport:
    """Result of comparing declared write scope against observed writes.

    :param undeclared_touched: Observed paths no declared prefix covers.
    :param declared_untouched: Declared prefixes with zero observed writes.
    :param no_op_completion: The agent declared scope and touched nothing —
        the "claims done while doing nothing" smell.
    """

    undeclared_touched: tuple[str, ...] = ()
    declared_untouched: tuple[str, ...] = ()
    no_op_completion: bool = False

    @property
    def clean(self) -> bool:
        """:returns: ``True`` when nothing drifted."""
        return (
            not self.undeclared_touched
            and not self.declared_untouched
            and not self.no_op_completion
        )

    def to_dict(self) -> dict[str, Any]:
        """:returns: A JSON-serializable dict of this report."""
        return {
            "undeclared_touched": list(self.undeclared_touched),
            "declared_untouched": list(self.declared_untouched),
            "no_op_completion": self.no_op_completion,
            "clean": self.clean,
        }


def _normalize(path: str) -> str:
    import posixpath

    normalized = posixpath.normpath(path.strip().replace("\\", "/"))
    return normalized[2:] if normalized.startswith("./") else normalized


def drift_check(
    declared: list[str] | tuple[str, ...],
    observed: list[str] | tuple[str, ...],
) -> DriftReport:
    """Compare an agent's declared write scope with its observed writes.

    A declared entry covers itself and everything under it (prefix match on
    posix-normalized paths). With an empty ``declared`` the report is clean
    by definition — no claim was made, so nothing can drift; the check
    gates agents that DID declare scope, it does not invent one.

    :param declared: Paths/prefixes the agent said it would touch.
    :param observed: Paths its write tools actually touched
        (e.g. :attr:`SessionStats.files_touched`).
    :returns: The :class:`DriftReport`.
    """
    declared_norm = [_normalize(d) for d in declared if d and d.strip()]
    observed_norm = [_normalize(o) for o in observed if o and o.strip()]
    if not declared_norm:
        return DriftReport()

    def covered(path: str) -> bool:
        return any(path == d or path.startswith(d + "/") for d in declared_norm)

    undeclared = tuple(sorted({o for o in observed_norm if not covered(o)}))
    untouched = tuple(
        sorted(
            {
                d
                for d in declared_norm
                if not any(o == d or o.startswith(d + "/") for o in observed_norm)
            }
        )
    )
    return DriftReport(
        undeclared_touched=undeclared,
        declared_untouched=untouched,
        no_op_completion=not observed_norm,
    )


# ── CLI (consumed by shell-capable agents, e.g. fs-reflector) ────────────────


def main(argv: list[str]) -> int:
    """Print JSON stats for one transcript file or a whole directory.

    :param argv: ``[path]`` — a ``.jsonl`` file or a transcript directory.
    :returns: 0 on success, 2 on usage error (missing/unknown path).
    """
    if len(argv) != 1:
        print(json.dumps({"error": "usage: transcript_stats <session.jsonl | directory>"}))
        return 2
    target = Path(argv[0])
    if target.is_file():
        print(json.dumps(parse_session_file(target).to_dict(), ensure_ascii=False))
        return 0
    if target.is_dir():
        sessions = [s.to_dict() for s in scan_transcripts(target)]
        print(json.dumps({"sessions": sessions, "count": len(sessions)}, ensure_ascii=False))
        return 0
    print(json.dumps({"error": f"path not found: {target}"}))
    return 2


if __name__ == "__main__":  # pragma: no cover - thin CLI shim
    import sys

    raise SystemExit(main(sys.argv[1:]))
