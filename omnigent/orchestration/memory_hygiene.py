"""Audit the quality of an agent's curated memory file.

Curated memory is a small, hard-capped Markdown file an agent edits
blind across sessions: it never sees the whole file while writing, only
the snapshot from session start. So it rots in predictable ways — the
same fact written twice in different words, a leftover test canary, a
note dated "yesterday" that means nothing a week later, and cap pressure
that quietly starts costing the agent its newest lessons.

The problem framing comes from the round-6 memory sweep
(pax-beehive/paxm, VictorTaelin/OptMem, NirDiamant/Agent_Memory_Techniques,
kirodotdev/KiroCrew); the checks are ours, aimed at this platform's own
memory format and its own recorded rules — notably that relative dates
must be converted to absolute ones, and that a canary written during a
deployment test is not a lesson worth keeping (one is still sitting in
the live fs-lead memory as of this writing).

Verdicts are ALLOW or ASK only. Memory hygiene is a curation aid, not a
security gate — nothing here can refuse anything, and the injection
defense that DOES refuse lives in
:mod:`omnigent.runtime.agent_memory`. Pure and total: text in, report
out; the CLI does the reading.

CLI: ``python -m omnigent.orchestration.memory_hygiene <MEMORY.md>
[--cap N]`` prints JSON and exits 0 (clean) / 3 (findings to
consolidate) / 2 (usage error).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# ── Outcomes ─────────────────────────────────────────────────────

ALLOW = "ALLOW"
ASK = "ASK"

# ── Reason codes ─────────────────────────────────────────────────

DUPLICATE_ENTRY = "DUPLICATE_ENTRY"
NEAR_DUPLICATE_ENTRY = "NEAR_DUPLICATE_ENTRY"
CANARY_ARTIFACT = "CANARY_ARTIFACT"
RELATIVE_DATE = "RELATIVE_DATE"
OVERSIZED_ENTRY = "OVERSIZED_ENTRY"
EMPTY_ENTRY = "EMPTY_ENTRY"
CAP_PRESSURE = "CAP_PRESSURE"

_REASON_CODE_ORDER: tuple[str, ...] = (
    DUPLICATE_ENTRY,
    NEAR_DUPLICATE_ENTRY,
    CANARY_ARTIFACT,
    RELATIVE_DATE,
    OVERSIZED_ENTRY,
    EMPTY_ENTRY,
    CAP_PRESSURE,
)

# Default cap of ``memory/MEMORY.md`` (see omnigent.spec.memory); the CLI
# can override it for USER.md or a tuned bundle.
DEFAULT_CAP = 4000

# Share of the cap above which the agent should consolidate before it is
# forced to drop something newer.
CAP_PRESSURE_PCT = 90

# One entry longer than this is a paragraph, not a fact: hard to reuse
# and expensive against the cap.
OVERSIZED_ENTRY_CHARS = 600

# Word overlap above which two entries are treated as the same fact
# rewritten. Deliberately high: memory entries about one subsystem share
# vocabulary, and a false "near duplicate" wastes the agent's time.
NEAR_DUPLICATE_RATIO = 0.8

_EXCERPT_LIMIT = 160

_WORD_RE = re.compile(r"\w+", re.UNICODE)

# Canary / smoke-test leftovers: valuable during a deployment check,
# noise forever after.
_CANARY_RE = re.compile(
    r"канарейк|canary|кодовое слово|code word|smoke[- ]?test|тестовая запись",
    re.IGNORECASE,
)

# Relative time references rot: the platform's own memory rule says to
# store absolute dates.
_RELATIVE_DATE_RE = re.compile(
    r"\b(?:вчера|сегодня|завтра|позавчера|на днях|только что)\b"
    r"|\b(?:yesterday|today|tomorrow|last week|next week|an hour ago|just now)\b"
    r"|\b(?:пару|несколько)\s+(?:дней|часов|недель)\s+назад\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class MemoryEntry:
    """
    One blank-line-separated entry.

    :param text: The entry text, stripped.
    :param line: 1-indexed line where the entry starts.
    """

    text: str
    line: int


@dataclass(frozen=True, slots=True)
class HygieneFinding:
    """
    One thing worth consolidating, located for the curator.

    :param code: The reason code.
    :param line: 1-indexed line of the entry (0 for file-level findings).
    :param excerpt: Whitespace-collapsed, capped excerpt.
    """

    code: str
    line: int
    excerpt: str


@dataclass(frozen=True, slots=True)
class MemoryHygieneReport:
    """
    Result of auditing one memory file.

    :param outcome: :data:`ALLOW` or :data:`ASK`.
    :param reason_codes: Deduplicated codes in canonical order.
    :param findings: Every finding, in file order.
    :param entries: Number of entries parsed.
    :param used_chars: File length in characters.
    :param used_pct: Share of the cap used, rounded to a whole percent.
    """

    outcome: str
    reason_codes: tuple[str, ...] = ()
    findings: tuple[HygieneFinding, ...] = ()
    entries: int = 0
    used_chars: int = 0
    used_pct: int = 0

    def to_dict(self) -> dict[str, Any]:
        """:returns: A JSON-serializable dict of this report."""
        return {
            "outcome": self.outcome,
            "reason_codes": list(self.reason_codes),
            "entries": self.entries,
            "used_chars": self.used_chars,
            "used_pct": self.used_pct,
            "findings": [
                {"code": f.code, "line": f.line, "excerpt": f.excerpt} for f in self.findings
            ],
        }


def _excerpt(text: str) -> str:
    return " ".join(text.split())[:_EXCERPT_LIMIT]


def split_entries(text: str) -> tuple[MemoryEntry, ...]:
    """
    Split a memory file into blank-line-separated entries.

    Mirrors how ``memory_manage`` appends (``\\n\\n`` between entries),
    so what the audit calls an entry is what the write path calls one.

    :param text: The whole file.
    :returns: Entries with their starting line numbers.
    """
    entries: list[MemoryEntry] = []
    line_no = 1
    for block in (text or "").split("\n\n"):
        stripped = block.strip()
        if stripped:
            leading = len(block) - len(block.lstrip("\n"))
            entries.append(MemoryEntry(text=stripped, line=line_no + leading))
        line_no += block.count("\n") + 2
    return tuple(entries)


def _normalized(text: str) -> str:
    return " ".join(text.lower().split())


def _words(text: str) -> set[str]:
    return set(_WORD_RE.findall(text.lower()))


def _overlap_ratio(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def audit_memory_text(text: str, *, cap: int = DEFAULT_CAP) -> MemoryHygieneReport:
    """
    Audit one memory file for rot.

    :param text: The file contents.
    :param cap: The file's hard character cap, for pressure reporting.
    :returns: The :class:`MemoryHygieneReport`. Any finding makes the
        outcome :data:`ASK`; there is no refusing tier.
    """
    content = text or ""
    entries = split_entries(content)
    findings: list[HygieneFinding] = []

    seen_normalized: dict[str, MemoryEntry] = {}
    word_sets: list[tuple[MemoryEntry, set[str]]] = []
    for entry in entries:
        normalized = _normalized(entry.text)
        if not _WORD_RE.search(entry.text):
            findings.append(
                HygieneFinding(code=EMPTY_ENTRY, line=entry.line, excerpt=_excerpt(entry.text))
            )
            continue
        if normalized in seen_normalized:
            findings.append(
                HygieneFinding(code=DUPLICATE_ENTRY, line=entry.line, excerpt=_excerpt(entry.text))
            )
        else:
            seen_normalized[normalized] = entry
            words = _words(entry.text)
            if any(_overlap_ratio(words, other) >= NEAR_DUPLICATE_RATIO for _, other in word_sets):
                findings.append(
                    HygieneFinding(
                        code=NEAR_DUPLICATE_ENTRY,
                        line=entry.line,
                        excerpt=_excerpt(entry.text),
                    )
                )
            word_sets.append((entry, words))

        if _CANARY_RE.search(entry.text):
            findings.append(
                HygieneFinding(code=CANARY_ARTIFACT, line=entry.line, excerpt=_excerpt(entry.text))
            )
        if _RELATIVE_DATE_RE.search(entry.text):
            findings.append(
                HygieneFinding(code=RELATIVE_DATE, line=entry.line, excerpt=_excerpt(entry.text))
            )
        if len(entry.text) > OVERSIZED_ENTRY_CHARS:
            findings.append(
                HygieneFinding(code=OVERSIZED_ENTRY, line=entry.line, excerpt=_excerpt(entry.text))
            )

    used = len(content)
    used_pct = 100 if cap <= 0 and used else round(used * 100 / cap) if cap > 0 else 0
    if used and used_pct >= CAP_PRESSURE_PCT:
        findings.append(
            HygieneFinding(
                code=CAP_PRESSURE,
                line=0,
                excerpt=f"{used}/{cap} chars ({used_pct}%) — consolidate before adding",
            )
        )

    found = {finding.code for finding in findings}
    codes = tuple(code for code in _REASON_CODE_ORDER if code in found)
    return MemoryHygieneReport(
        outcome=ASK if codes else ALLOW,
        reason_codes=codes,
        findings=tuple(findings),
        entries=len(entries),
        used_chars=used,
        used_pct=used_pct,
    )


def main(argv: list[str]) -> int:
    """
    Audit a memory file and print the report as JSON.

    :param argv: ``[path]`` or ``[path, "--cap", N]``.
    :returns: 0 when clean, 3 when there is something to consolidate,
        2 on a usage error.
    """
    if not argv or len(argv) not in (1, 3):
        print(json.dumps({"error": "usage: memory_hygiene <MEMORY.md> [--cap N]"}))
        return 2
    cap = DEFAULT_CAP
    if len(argv) == 3:
        if argv[1] != "--cap":
            print(json.dumps({"error": "usage: memory_hygiene <MEMORY.md> [--cap N]"}))
            return 2
        try:
            cap = int(argv[2])
        except ValueError:
            print(json.dumps({"error": f"cap must be an integer, got {argv[2]!r}"}))
            return 2
    path = Path(argv[0])
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(json.dumps({"error": f"cannot read {path}: {exc}"}))
        return 2
    report = audit_memory_text(text, cap=cap)
    print(json.dumps(report.to_dict(), ensure_ascii=False))
    return 3 if report.outcome == ASK else 0


if __name__ == "__main__":  # pragma: no cover - thin CLI shim
    import sys

    raise SystemExit(main(sys.argv[1:]))
