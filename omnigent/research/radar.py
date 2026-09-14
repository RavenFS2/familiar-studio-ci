"""The daily radar pipeline: scan, dedupe against the journal, report.

The research agent used to carry these rules in its prompt — read
``seen.json``, skip what you already scored, take a second look when a
repository more than doubled its stars, write the journal back. A model
doing that by hand every morning is the least reliable part of a daily
pipeline: it is the step most likely to be skipped under context
pressure, and the one nobody notices going wrong. So the rules live here
and the prompt calls the CLI.

What stays with the agent is the part that needs judgement: scoring a
finding against the platform's needs and writing the day's report. What
moves here is the bookkeeping — which repositories are new, which earned
a second look, and what the journal should say afterwards.

The journal is ``{"owner/name": {"first_seen": "YYYY-MM-DD", "stars": N}}``.
The older format stored just a date string; those entries are read (the
repository counts as already scored) but can never resurface, because
growth cannot be computed from a date — an honest degradation rather than
a guess. A corrupt entry fails toward re-scoring: a broken line must not
hide a repository from the radar forever.

CLI: ``python -m omnigent.research.radar [--home DIR] [--days N]
[--min-stars N] [--limit N] [--keywords "a,b"] [--dry-run]`` prints JSON
and exits 0 (ok) / 1 (the scan failed entirely) / 2 (usage error).
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from omnigent.research.github_trending import (
    DEFAULT_DAYS,
    DEFAULT_KEYWORDS,
    DEFAULT_LIMIT,
    DEFAULT_MIN_STARS,
    GithubSearchError,
    RepoFinding,
    fetch_trending,
)

SEEN_FILE_NAME = "seen.json"

# Default home for radar state, next to agent_memory under the same root
# so one directory holds everything an agent accumulates.
DEFAULT_HOME = Path.home() / ".omnigent" / "research"

# A repository earns a second look once its stars grow by this factor
# since the day it was first scored.
DEFAULT_GROWTH_FACTOR = 2.0

# Selection reasons, per repository.
NEW = "NEW"
RESURFACED = "RESURFACED"
SKIPPED_SEEN = "SKIPPED_SEEN"


@dataclass(frozen=True, slots=True)
class SelectionResult:
    """
    Which findings need scoring after deduplication.

    :param new: Findings never scored before, in scan order.
    :param resurfaced: Findings scored before whose stars grew past the
        factor, in scan order.
    :param skipped: Findings already scored and not grown enough.
    :param reasons: Per repository, one of :data:`NEW`,
        :data:`RESURFACED`, :data:`SKIPPED_SEEN`.
    """

    new: tuple[RepoFinding, ...] = ()
    resurfaced: tuple[RepoFinding, ...] = ()
    skipped: tuple[RepoFinding, ...] = ()
    reasons: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """:returns: A JSON-serializable dict of this result."""
        return {
            "counts": {
                "new": len(self.new),
                "resurfaced": len(self.resurfaced),
                "skipped": len(self.skipped),
            },
            "new": [f.to_dict() for f in self.new],
            "resurfaced": [f.to_dict() for f in self.resurfaced],
            "skipped": [f.full_name for f in self.skipped],
            "reasons": dict(self.reasons),
        }


def _journal_stars(entry: object) -> int | None:
    """
    Stars recorded for a journal entry, or ``None`` when unknown.

    :param entry: The raw journal value.
    :returns: A non-negative int, or ``None`` for a legacy or malformed
        entry.
    """
    if not isinstance(entry, dict):
        return None
    stars = entry.get("stars")
    if isinstance(stars, bool) or not isinstance(stars, int) or stars < 0:
        return None
    return stars


def _is_known(entry: object) -> bool:
    """
    Whether a journal entry proves the repository was already scored.

    A date string (legacy) or a dict carrying ``first_seen`` counts;
    anything else is treated as absent so the repository gets scored
    again rather than disappearing.
    """
    if isinstance(entry, str):
        return bool(entry.strip())
    if isinstance(entry, dict):
        return bool(str(entry.get("first_seen") or "").strip())
    return False


def select_findings(
    findings: list[RepoFinding] | tuple[RepoFinding, ...],
    seen: dict[str, Any],
    *,
    growth_factor: float = DEFAULT_GROWTH_FACTOR,
) -> SelectionResult:
    """
    Split a scan into new, resurfaced and already-scored findings.

    :param findings: Scan output, in scan order (ranked by stars).
    :param seen: The journal, as loaded from disk.
    :param growth_factor: Star multiple that earns a second look.
    :returns: The :class:`SelectionResult`; scan order is preserved
        inside each bucket.
    """
    new: list[RepoFinding] = []
    resurfaced: list[RepoFinding] = []
    skipped: list[RepoFinding] = []
    reasons: dict[str, str] = {}

    for finding in findings or ():
        entry = (seen or {}).get(finding.full_name)
        if not _is_known(entry):
            new.append(finding)
            reasons[finding.full_name] = NEW
            continue
        recorded = _journal_stars(entry)
        if recorded is not None and recorded > 0 and finding.stars >= recorded * growth_factor:
            resurfaced.append(finding)
            reasons[finding.full_name] = RESURFACED
            continue
        skipped.append(finding)
        reasons[finding.full_name] = SKIPPED_SEEN

    return SelectionResult(
        new=tuple(new),
        resurfaced=tuple(resurfaced),
        skipped=tuple(skipped),
        reasons=reasons,
    )


def update_seen(
    seen: dict[str, Any],
    findings: list[RepoFinding] | tuple[RepoFinding, ...],
    *,
    today: str,
) -> dict[str, Any]:
    """
    Return a new journal with every scanned finding recorded.

    ``first_seen`` is preserved for a repository already in the journal
    (including a legacy date-string entry, which is upgraded in place);
    ``stars`` is always refreshed so the next growth check compares
    against the latest known count.

    :param seen: The current journal (not mutated).
    :param findings: Findings to record.
    :param today: ISO date to stamp on first sight.
    :returns: The updated journal.
    """
    updated: dict[str, Any] = dict(seen or {})
    for finding in findings or ():
        previous = updated.get(finding.full_name)
        if isinstance(previous, str) and previous.strip():
            first_seen = previous.strip()
        elif isinstance(previous, dict) and str(previous.get("first_seen") or "").strip():
            first_seen = str(previous["first_seen"]).strip()
        else:
            first_seen = today
        previous_fields = dict(previous) if isinstance(previous, dict) else {}
        # Merge, never replace: an entry may carry fields this module does
        # not know about (a seeded verdict, a note) and dropping them would
        # discard the judgement the journal exists to remember.
        previous_fields.update({"first_seen": first_seen, "stars": finding.stars})
        updated[finding.full_name] = previous_fields
    return updated


def load_seen(home: str | Path) -> dict[str, Any]:
    """
    Load the journal from ``<home>/seen.json``.

    Missing, unreadable, non-JSON, or non-object content all read as an
    empty journal: the radar must run on a fresh machine and must not
    die on a corrupt file.

    :param home: The radar home directory.
    :returns: The journal mapping.
    """
    path = Path(home) / SEEN_FILE_NAME
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def save_seen(home: str | Path, seen: dict[str, Any]) -> Path:
    """
    Write the journal atomically (same-directory temp, fsync, replace).

    Same durable-write idiom as ``memory_manage``: a crash mid-write
    cannot leave a half-written journal that would re-score everything.

    :param home: The radar home directory (created when absent).
    :param seen: The journal to persist.
    :returns: The path written.
    """
    directory = Path(home)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / SEEN_FILE_NAME
    handle_fd, tmp_name = tempfile.mkstemp(dir=directory, suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(handle_fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(seen, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise
    return path


def _parse_args(argv: list[str]) -> dict[str, Any] | str:
    """
    Parse CLI arguments.

    :param argv: Raw arguments.
    :returns: An options dict, or an error string.
    """
    options: dict[str, Any] = {
        "home": DEFAULT_HOME,
        "days": DEFAULT_DAYS,
        "min_stars": DEFAULT_MIN_STARS,
        "limit": DEFAULT_LIMIT,
        "keywords": list(DEFAULT_KEYWORDS),
        "dry_run": False,
    }
    index = 0
    while index < len(argv):
        flag = argv[index]
        if flag == "--dry-run":
            options["dry_run"] = True
            index += 1
            continue
        if index + 1 >= len(argv):
            return f"missing value for {flag}"
        value = argv[index + 1]
        if flag == "--home":
            options["home"] = Path(value)
        elif flag == "--keywords":
            options["keywords"] = [k.strip() for k in value.split(",") if k.strip()]
        elif flag in ("--days", "--min-stars", "--limit"):
            try:
                options[flag.lstrip("-").replace("-", "_")] = int(value)
            except ValueError:
                return f"{flag} must be an integer, got {value!r}"
        else:
            return f"unknown flag {flag}"
        index += 2
    if not options["keywords"]:
        return "at least one keyword is required"
    return options


def main(argv: list[str]) -> int:
    """
    Scan, deduplicate against the journal, and print the day's work.

    :param argv: CLI arguments (see the module docstring).
    :returns: 0 on success, 1 when the scan failed entirely, 2 on a
        usage error.
    """
    parsed = _parse_args(argv)
    if isinstance(parsed, str):
        print(json.dumps({"error": parsed}))
        return 2

    try:
        scan = fetch_trending(
            days=parsed["days"],
            keywords=parsed["keywords"],
            min_stars=parsed["min_stars"],
            limit=parsed["limit"],
        )
    except (GithubSearchError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}))
        return 1

    seen = load_seen(parsed["home"])
    selection = select_findings(scan.findings, seen)
    payload = selection.to_dict()
    payload["warnings"] = list(scan.warnings)
    payload["home"] = str(parsed["home"])
    payload["dry_run"] = parsed["dry_run"]

    if not parsed["dry_run"]:
        today = datetime.now(tz=timezone.utc).date().isoformat()
        save_seen(parsed["home"], update_seen(seen, scan.findings, today=today))
        payload["journal_updated"] = True
    else:
        payload["journal_updated"] = False

    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover - thin CLI shim
    import sys

    raise SystemExit(main(sys.argv[1:]))
