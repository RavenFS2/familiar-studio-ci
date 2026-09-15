"""
``python -m omnigent.failure_ledger`` — mine failures, then report them.

Three subcommands:

* ``mine`` reads one or more sources and appends what it finds to the
  observation log. Idempotent: re-mining an overlapping window appends
  nothing new.
* ``report`` folds the log into one entry per failure class, newest and
  loudest first, and prints it as text or JSON. ``--json`` is the shape
  a reflector agent should consume — it is the structured failure corpus
  this platform did not previously have.
* ``evaluate`` splits the log at the moment a change landed and asks
  whether the failure class it targeted stopped recurring, treating the
  window after the change as a strict held-out split. ``--evidence``
  emits the exact ``EvidenceRef`` the self-improvement gate accepts.
* ``rules`` prints the normalization rules and the grounded pattern
  inventory, so the claim "every pattern rests on a real observation"
  can be audited without reading regexes.

``--ledger`` is required, never defaulted. Running the miner must not be
able to create state inside a live runtime's data directory just because
someone forgot a flag; :data:`omnigent.failure_ledger.ledger.DEFAULT_LEDGER_RELATIVE_PATH`
documents the conventional location for callers that want it.

Exit codes: ``0`` success, ``2`` unusable input or unreadable source,
``1`` for a finding — ``report --fail-if-established`` with an
established class present, or an ``evaluate`` verdict that is not
``PASS``. An ``INSUFFICIENT`` verdict exits ``1`` on purpose: "not
proven" must not read as "fine" to a caller that only checks the code.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from xml.etree import ElementTree

from omnigent.failure_ledger.evaluation import (
    DEFAULT_MIN_HELD_OUT_SECONDS,
    ClassRate,
    EvaluationResult,
    evaluate_candidate,
    to_evidence_ref,
)
from omnigent.failure_ledger.ledger import append_observations, read_observations
from omnigent.failure_ledger.mining import (
    CONFIDENCE_ESTABLISHED,
    LedgerDigest,
    LedgerEntry,
    RawFailure,
    digest,
    observe,
    prune,
)
from omnigent.failure_ledger.normalization import normalization_rules
from omnigent.failure_ledger.patterns import pattern_inventory
from omnigent.failure_ledger.sources import read_conversation_errors, read_junit_failures

EXIT_OK = 0
EXIT_FINDING = 1
EXIT_UNUSABLE = 2

_SECONDS_PER_DAY = 86400


def _digest_json(view: LedgerDigest, entries: Sequence[LedgerEntry]) -> str:
    payload = {
        "observation_count": view.observation_count,
        "window_start": view.window_start,
        "window_end": view.window_end,
        "unattributed_count": view.unattributed_count,
        "classifier_unknown_count": view.classifier_unknown_count,
        "natures": [{"nature": name, "count": count} for name, count in view.natures],
        "surfaces": [{"surface": name, "count": count} for name, count in view.surfaces],
        "entries": [
            {
                "fingerprint": entry.fingerprint,
                "count": entry.count,
                "confidence": entry.confidence,
                "first_seen": entry.first_seen,
                "last_seen": entry.last_seen,
                "source": entry.source,
                "code": entry.code,
                "surface": entry.surface,
                "retry": entry.retry,
                "pattern_key": entry.pattern_key,
                "nature_hint": entry.nature_hint,
                "classified_natures": [
                    {"nature": name, "count": count} for name, count in entry.classified_natures
                ],
                "normalized_message": entry.normalized_message,
                "sample_message": entry.sample_message,
                "origins": list(entry.origins),
            }
            for entry in entries
        ],
    }
    return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)


def _digest_text(view: LedgerDigest, entries: Sequence[LedgerEntry]) -> str:
    lines: list[str] = []
    lines.append(
        f"observations {view.observation_count}; "
        f"failure classes {len(entries)}; "
        f"unattributed {view.unattributed_count}; "
        f"classifier could not name {view.classifier_unknown_count}"
    )
    if view.natures:
        lines.append("classified: " + ", ".join(f"{name}={count}" for name, count in view.natures))
    if view.surfaces:
        lines.append("surfaces: " + ", ".join(f"{name}={count}" for name, count in view.surfaces))
    lines.append("")
    for entry in entries:
        lines.append(
            f"[{entry.confidence:<11}] x{entry.count:<4} {entry.surface:<22} "
            f"{entry.retry:<18} {entry.fingerprint[:12]}"
        )
        lines.append(f"    {entry.normalized_message}")
    return "\n".join(lines)


def _junit_stamp(report_path: str, override: int | None) -> int:
    """When a JUnit report happened, defaulting to the report's mtime.

    The stamp reaches ``observation_id``, so a wall-clock default makes
    re-reading one unchanged report look like fresh failures: five runs
    over the same file would promote a single test failure to an
    established class on no new evidence. The report's own modification
    time is stable across re-reads and still advances when a new run
    overwrites it.

    :param report_path: The JUnit XML being read.
    :param override: Explicit ``--junit-at``, which always wins.
    :returns: Unix seconds to stamp on every record from this report.
    """
    if override is not None:
        return override
    try:
        return int(Path(report_path).expanduser().stat().st_mtime)
    except OSError:
        # An unreadable report is the adapter's error to raise, with its
        # own message; do not pre-empt it with a clock reading.
        return int(time.time())


def _cmd_mine(args: argparse.Namespace) -> int:
    raw: list[RawFailure] = []
    if args.chat_db:
        for path in args.chat_db:
            raw.extend(read_conversation_errors(path, since=args.since, limit=args.limit))
    if args.junit:
        for path in args.junit:
            raw.extend(read_junit_failures(path, occurred_at=_junit_stamp(path, args.junit_at)))
    if not raw:
        print("no failure records found in the given sources", file=sys.stderr)
        return EXIT_OK

    observations = [observe(item) for item in raw]
    result = append_observations(args.ledger, observations)
    print(
        f"mined {len(observations)}; appended {result.appended}; "
        f"already present {result.skipped_duplicates}"
    )
    return EXIT_OK


def _cmd_report(args: argparse.Namespace) -> int:
    read = read_observations(args.ledger)
    if read.skipped_lines:
        print(f"warning: {read.skipped_lines} unreadable ledger line(s) skipped", file=sys.stderr)
    view = digest(read.observations)
    now = args.now if args.now is not None else int(time.time())
    max_age = None if args.max_age_days is None else args.max_age_days * _SECONDS_PER_DAY
    entries = prune(view.entries, now=now, max_age_seconds=max_age, min_count=args.min_count)
    rendered = _digest_json(view, entries) if args.json else _digest_text(view, entries)
    print(rendered)
    if args.fail_if_established and any(
        entry.confidence == CONFIDENCE_ESTABLISHED for entry in entries
    ):
        return EXIT_FINDING
    return EXIT_OK


def _rates_json(items: Sequence[ClassRate]) -> list[dict[str, object]]:
    return [
        {
            "fingerprint": item.fingerprint,
            "surface": item.surface,
            "baseline_count": item.baseline_count,
            "held_out_count": item.held_out_count,
            "baseline_per_day": item.baseline_per_day,
            "held_out_per_day": item.held_out_per_day,
            "normalized_message": item.normalized_message,
        }
        for item in items
    ]


def _evaluation_json(result: EvaluationResult, evidence: dict[str, object] | None) -> str:
    payload: dict[str, object] = {
        "verdict": result.verdict,
        "reason_codes": list(result.reason_codes),
        "baseline_seconds": result.baseline_seconds,
        "held_out_seconds": result.held_out_seconds,
        "baseline_observations": result.baseline_observations,
        "held_out_observations": result.held_out_observations,
        "target": None if result.target is None else _rates_json([result.target])[0],
        "resolved": _rates_json(result.resolved),
        "persisting": _rates_json(result.persisting),
        "regressed": _rates_json(result.regressed),
    }
    if evidence is not None:
        payload["evidence_ref"] = evidence
    return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)


def _evaluation_text(result: EvaluationResult) -> str:
    reasons = f"; reasons {', '.join(result.reason_codes)}" if result.reason_codes else ""
    lines = [
        f"verdict {result.verdict}{reasons}",
        f"baseline {result.baseline_observations} obs over "
        f"{result.baseline_seconds / _SECONDS_PER_DAY:.2f}d; "
        f"held-out {result.held_out_observations} obs over "
        f"{result.held_out_seconds / _SECONDS_PER_DAY:.2f}d",
    ]
    if result.target is not None:
        target = result.target
        lines.append(
            f"target {target.fingerprint[:12]} {target.surface}: "
            f"{target.baseline_count} -> {target.held_out_count} "
            f"({target.baseline_per_day}/day -> {target.held_out_per_day}/day)"
        )
    lines.append(
        f"resolved {len(result.resolved)}; persisting {len(result.persisting)}; "
        f"regressed {len(result.regressed)}"
    )
    for item in result.regressed:
        lines.append(
            f"  REGRESSED x{item.held_out_count} {item.surface}: {item.normalized_message}"
        )
    return "\n".join(lines)


def _cmd_evaluate(args: argparse.Namespace) -> int:
    read = read_observations(args.ledger)
    if read.skipped_lines:
        print(f"warning: {read.skipped_lines} unreadable ledger line(s) skipped", file=sys.stderr)
    now = args.now if args.now is not None else int(time.time())
    result = evaluate_candidate(
        read.observations,
        changed_at=args.changed_at,
        now=now,
        target_failure_fingerprint=args.target,
        min_held_out_seconds=args.min_held_out_seconds,
    )
    evidence = (
        None
        if args.evidence is None
        else to_evidence_ref(result, candidate_fingerprint=args.evidence)
    )
    if args.json:
        print(_evaluation_json(result, evidence))
    else:
        print(_evaluation_text(result))
        if evidence is not None:
            print("evidence_ref " + json.dumps(evidence, sort_keys=True))
    return EXIT_OK if result.passed else EXIT_FINDING


def _cmd_rules(_: argparse.Namespace) -> int:
    domain, rules = normalization_rules()
    print(f"{domain[0]}: {domain[1]}")
    print("\nnormalization rules (span -> placeholder), and what grounds each:")
    for name, grounded in rules:
        print(f"  {name}")
        print(f"      {grounded}")
    print("\ngrounded failure patterns:")
    for key, surface, retry, grounded in pattern_inventory():
        print(f"  {key}  [{surface} / {retry}]")
        print(f"      {grounded}")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI parser."""
    parser = argparse.ArgumentParser(prog="omnigent.failure_ledger", add_help=True)
    sub = parser.add_subparsers(dest="command", required=True)

    mine = sub.add_parser("mine", help="read sources and append observations")
    mine.add_argument("--ledger", required=True, help="path to the JSONL observation log")
    mine.add_argument(
        "--chat-db",
        action="append",
        default=None,
        help="conversation-store SQLite file to mine (repeatable, opened read-only)",
    )
    mine.add_argument(
        "--junit",
        action="append",
        default=None,
        help="JUnit XML report to mine (repeatable; pytest --junit-xml writes one)",
    )
    mine.add_argument(
        "--junit-at",
        type=int,
        default=None,
        help="unix seconds to stamp on JUnit records (default: the report's mtime)",
    )
    mine.add_argument("--since", type=int, default=None, help="only items at/after this unix time")
    mine.add_argument("--limit", type=int, default=None, help="cap on items read per chat db")
    mine.set_defaults(handler=_cmd_mine)

    report = sub.add_parser("report", help="fold the log and print the digest")
    report.add_argument("--ledger", required=True, help="path to the JSONL observation log")
    report.add_argument("--json", action="store_true", help="emit JSON instead of text")
    report.add_argument("--now", type=int, default=None, help="reference unix time for pruning")
    report.add_argument(
        "--max-age-days", type=int, default=None, help="drop classes not seen within N days"
    )
    report.add_argument(
        "--min-count", type=int, default=1, help="drop classes seen fewer than N times"
    )
    report.add_argument(
        "--fail-if-established",
        action="store_true",
        help=f"exit {EXIT_FINDING} when an established-confidence class survives pruning",
    )
    report.set_defaults(handler=_cmd_report)

    evaluate = sub.add_parser(
        "evaluate", help="did the change help? compare the corpus across a split"
    )
    evaluate.add_argument("--ledger", required=True, help="path to the JSONL observation log")
    evaluate.add_argument(
        "--changed-at", type=int, required=True, help="unix seconds the change landed"
    )
    evaluate.add_argument(
        "--target",
        default=None,
        help="fingerprint of the failure class the change claimed to fix",
    )
    evaluate.add_argument("--now", type=int, default=None, help="reference unix time")
    evaluate.add_argument(
        "--min-held-out-seconds",
        type=int,
        default=DEFAULT_MIN_HELD_OUT_SECONDS,
        help="duration floor below which the verdict is INSUFFICIENT",
    )
    evaluate.add_argument(
        "--evidence",
        default=None,
        metavar="CANDIDATE_FINGERPRINT",
        help=(
            "also emit the EvidenceRef the self-improvement gate accepts, bound to this candidate"
        ),
    )
    evaluate.add_argument("--json", action="store_true", help="emit JSON instead of text")
    evaluate.set_defaults(handler=_cmd_evaluate)

    rules = sub.add_parser("rules", help="print normalization rules and pattern inventory")
    rules.set_defaults(handler=_cmd_rules)
    return parser


def run(argv: Sequence[str]) -> int:
    """Run one CLI invocation.

    :param argv: Arguments without the program name.
    :returns: The process exit code.
    """
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv))
    except SystemExit as exit_error:
        return EXIT_UNUSABLE if exit_error.code else EXIT_OK
    try:
        return int(args.handler(args))
    except (
        OSError,
        ValueError,
        TypeError,
        # sqlite3.Error does NOT inherit from OSError, and
        # ElementTree.ParseError inherits from SyntaxError, not
        # ValueError — an unreadable source must exit with a code, not
        # a traceback.
        sqlite3.Error,
        ElementTree.ParseError,
    ) as error:
        print(f"unusable input: {error}", file=sys.stderr)
        return EXIT_UNUSABLE


def main() -> int:
    """Process entry point."""
    return run(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
