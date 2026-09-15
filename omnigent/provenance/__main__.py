"""``python -m omnigent.provenance`` — verify tool-result provenance.

The reviewer-facing half of the package. Two input routes:

- straight from a database file, which is how a reviewer with somebody
  else's ``chat.db`` uses it::

      python -m omnigent.provenance verify \\
          --db ~/.familiar-studio/chat.db --conversation <hex-id>

- from a JSON document on stdin, for pipelines that already fetched the
  state and the transcript::

      python -m omnigent.provenance verify --input -

The second subcommand answers the reviewer's other question — *what did
this session actually do?* — by rendering the ordered manifest of
observed tool uses, arguments and digests included::

    python -m omnigent.provenance replay --db ~/.familiar-studio/chat.db \\
        --conversation <hex-id> --tool sys_os_shell

Exit codes are the contract, and they refuse to conflate "nothing was
verified" with "everything checks out":

===== ================================================================
 code  meaning
===== ================================================================
 0     every tool output in the transcript is provenanced
 2     a defect: at least one unprovenanced output, or an inconsistent
       ledger
 3     undecidable: no ledger, pruned records, or nothing to verify
 1     usage or I/O error
===== ================================================================
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from omnigent.provenance.ledger import read_ledger
from omnigent.provenance.replay import (
    build_manifest,
    render_json,
    render_script,
    render_text,
)
from omnigent.provenance.sources import load_conversation
from omnigent.provenance.verify import (
    TranscriptItem,
    Verdict,
    VerificationReport,
    verify_item,
    verify_transcript,
)

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_DEFECT = 2
EXIT_UNDECIDABLE = 3

# Verdicts that mean a control was violated rather than merely unusable.
_DEFECT_VERDICTS = frozenset(
    {Verdict.UNPROVENANCED, Verdict.UNDECIDABLE_LEDGER_INCONSISTENT},
)


@dataclass(frozen=True)
class _Input:
    """
    Resolved verification input.

    :param session_state: The conversation's session state.
    :param items: The transcript's tool outputs.
    :param note: Optional line printed before the report, e.g. a warning
        that the conversation id was not found.
    """

    session_state: dict[str, Any]  # type: ignore[explicit-any]
    items: tuple[TranscriptItem, ...]
    note: str | None


def _load_from_json(raw: str) -> _Input:
    """
    Parse the ``--input`` JSON document.

    :param raw: The document text — ``{"session_state": {...}, "items":
        [{"item_id", "call_id", "output", "position"}]}``.
    :returns: The resolved input.
    :raises ValueError: If the document is not an object, or ``items`` is
        not a list of objects carrying a string ``output``.
    """
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("input must be a JSON object")
    state = parsed.get("session_state")
    if state is not None and not isinstance(state, dict):
        raise ValueError("input.session_state must be an object when present")
    raw_items = parsed.get("items")
    if raw_items is None:
        raw_items = []
    if not isinstance(raw_items, list):
        raise ValueError("input.items must be a list")
    items: list[TranscriptItem] = []
    for index, entry in enumerate(raw_items):
        if not isinstance(entry, dict):
            raise ValueError(f"input.items[{index}] must be an object")
        output = entry.get("output")
        if not isinstance(output, str):
            raise ValueError(f"input.items[{index}].output must be a string")
        position = entry.get("position")
        tool = entry.get("tool")
        items.append(
            TranscriptItem(
                item_id=str(entry.get("item_id", f"item_{index}")),
                call_id=str(entry.get("call_id", "")),
                output=output,
                position=position if isinstance(position, int) else index,
                tool=tool if isinstance(tool, str) and tool else None,
            ),
        )
    return _Input(session_state=state or {}, items=tuple(items), note=None)


def _load_from_db(args: argparse.Namespace) -> _Input:
    """
    Read the conversation out of a database file.

    :param args: Parsed arguments carrying ``db``, ``conversation`` and
        optional ``items_db``.
    :returns: The resolved input.
    """
    snapshot = load_conversation(
        Path(args.db).expanduser(),
        args.conversation,
        items_db_path=Path(args.items_db).expanduser() if args.items_db else None,
    )
    note = None
    if not snapshot.found:
        note = (
            f"conversation {args.conversation} has no metadata row in {args.db} — "
            "wrong id, or this is not the database that ran the session"
        )
    return _Input(session_state=snapshot.session_state, items=snapshot.items, note=note)


def _exit_code(report: VerificationReport) -> int:
    """
    Map a report onto the exit-code contract.

    :param report: The verification report.
    :returns: One of :data:`EXIT_OK`, :data:`EXIT_DEFECT`,
        :data:`EXIT_UNDECIDABLE`.
    """
    worst = report.worst_verdict
    if worst is None:
        # Nothing was verified. Never 0 — an empty run must not read as a
        # pass, which is exactly how a gate ends up green without working.
        return EXIT_UNDECIDABLE
    if worst in _DEFECT_VERDICTS:
        return EXIT_DEFECT
    if worst is Verdict.PROVENANCED:
        return EXIT_OK
    return EXIT_UNDECIDABLE


def _report_as_json(report: VerificationReport) -> dict[str, Any]:  # type: ignore[explicit-any]
    """
    Render the report as a JSON-serializable dict.

    :param report: The verification report.
    :returns: The document written by ``--json``.
    """
    ledger = report.ledger
    return {
        "ledger": {
            "attested": ledger.attested,
            "consistent": ledger.consistent,
            "records": len(ledger.records),
            "malformed": ledger.malformed,
            "count": ledger.count,
            "pruned": ledger.pruned,
            "errors": ledger.errors,
            "recorder": (ledger.attestation or {}).get("recorder"),
        },
        "summary": {verdict.value: total for verdict, total in report.counts.items()},
        "worst_verdict": report.worst_verdict.value if report.worst_verdict else None,
        "items": [
            {
                "item_id": entry.item.item_id,
                "call_id": entry.item.call_id,
                "position": entry.item.position,
                "digest": entry.digest,
                "verdict": entry.verdict.value,
                "detail": entry.detail,
                "output_bytes": entry.matched.output_bytes if entry.matched else None,
                "tool": entry.item.tool or (entry.matched.tool if entry.matched else None),
            }
            for entry in report.items
        ],
    }


def _print_text_report(report: VerificationReport, note: str | None) -> None:
    """
    Print the human-readable report.

    :param report: The verification report.
    :param note: Optional leading warning line.
    """
    if note:
        print(f"warning: {note}")
    ledger = report.ledger
    if ledger.attested:
        recorder = (ledger.attestation or {}).get("recorder", "unknown recorder")
        print(
            f"ledger: attested by {recorder}; {len(ledger.records)} record(s), "
            f"count={ledger.count}, pruned={ledger.pruned}, "
            f"errors={ledger.errors}, malformed={ledger.malformed}, "
            f"consistent={ledger.consistent}",
        )
    else:
        print("ledger: ABSENT — no provenance recorder ever wrote to this conversation")

    print(f"tool outputs checked: {len(report.items)}")
    for verdict, total in sorted(report.counts.items(), key=lambda pair: pair[0].value):
        print(f"  {verdict.value}: {total}")

    for entry in report.items:
        if entry.ok:
            continue
        print(
            f"  - {entry.verdict.value} item={entry.item.item_id} "
            f"call={entry.item.call_id or '?'} pos={entry.item.position} "
            f"digest={entry.digest[:16]}…: {entry.detail}",
        )

    if not report.items:
        print("nothing to verify: this conversation holds no tool outputs")


def _run_replay(args: argparse.Namespace) -> int:
    """
    Render the observed-tool-use manifest for one conversation.

    Exit codes follow ``verify``: the manifest carries the same verdicts,
    so a reviewer scripting against it gets one contract, not two.

    :param args: Parsed ``replay`` arguments.
    :returns: The process exit code.
    """
    try:
        snapshot = load_conversation(
            Path(args.db).expanduser(),
            args.conversation,
            items_db_path=Path(args.items_db).expanduser() if args.items_db else None,
        )
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    if not snapshot.found:
        print(
            f"warning: conversation {args.conversation} has no metadata row in {args.db} — "
            "wrong id, or this is not the database that ran the session",
            file=sys.stderr,
        )

    ledger = read_ledger(snapshot.session_state)
    items = snapshot.items
    if args.tool:
        items = tuple(item for item in items if item.tool == args.tool)

    manifest = build_manifest(items, snapshot.calls, ledger)

    if args.script:
        print(render_script(manifest, args.conversation), end="")
    elif args.json:
        print(json.dumps(render_json(manifest), indent=2, ensure_ascii=False))
    else:
        print(render_text(manifest))

    report = VerificationReport(
        items=tuple(verify_item(item, ledger) for item in items),
        ledger=ledger,
    )
    return _exit_code(report)


def _build_parser() -> argparse.ArgumentParser:
    """
    Build the argument parser.

    :returns: The configured parser.
    """
    parser = argparse.ArgumentParser(
        prog="python -m omnigent.provenance",
        description="Verify that tool results in a conversation were actually observed.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    verify = sub.add_parser(
        "verify",
        help="Verify a conversation's tool outputs against its provenance ledger.",
    )
    verify.add_argument(
        "--db",
        help="SQLite database holding omnigent_conversation_metadata, "
        "e.g. ~/.familiar-studio/chat.db",
    )
    verify.add_argument(
        "--items-db",
        dest="items_db",
        help="Database holding conversation_items when hosted separately. Defaults to --db.",
    )
    verify.add_argument("--conversation", help="Bare 32-char hex conversation id.")
    verify.add_argument(
        "--input",
        help='JSON document with {"session_state", "items"}; "-" reads stdin.',
    )
    verify.add_argument("--json", action="store_true", help="Emit the report as JSON.")

    replay = sub.add_parser(
        "replay",
        help="List the tool uses this conversation is recorded as having made.",
        description=(
            "Render the ordered manifest of observed tool uses — arguments, output "
            "digest, and verdict — so a reviewer can check the work instead of "
            "reading a summary of it. Useful with or without a provenance ledger."
        ),
    )
    replay.add_argument(
        "--db",
        required=True,
        help="SQLite database holding omnigent_conversation_metadata.",
    )
    replay.add_argument(
        "--items-db",
        dest="items_db",
        help="Database holding conversation_items when hosted separately. Defaults to --db.",
    )
    replay.add_argument("--conversation", required=True, help="Bare 32-char hex conversation id.")
    replay.add_argument("--tool", help="Only include uses of this tool, e.g. sys_os_shell.")
    replay.add_argument("--json", action="store_true", help="Emit the manifest as JSON.")
    replay.add_argument(
        "--script",
        action="store_true",
        help=(
            "Emit the shell commands as a guarded script for a DISPOSABLE SANDBOX. "
            "These are the agent's own commands; they will do again whatever they "
            "did the first time."
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """
    Entry point.

    :param argv: Argument vector, defaulting to ``sys.argv[1:]``.
    :returns: The process exit code.
    """
    args = _build_parser().parse_args(argv)

    if args.command == "replay":
        return _run_replay(args)

    if args.input:
        if args.db or args.conversation:
            print("error: --input cannot be combined with --db/--conversation", file=sys.stderr)
            return EXIT_USAGE
        raw = sys.stdin.read() if args.input == "-" else Path(args.input).read_text("utf-8")
        try:
            resolved = _load_from_json(raw)
        except (ValueError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_USAGE
    else:
        if not args.db or not args.conversation:
            print(
                "error: pass either --input, or both --db and --conversation",
                file=sys.stderr,
            )
            return EXIT_USAGE
        try:
            resolved = _load_from_db(args)
        except (OSError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_USAGE

    report = verify_transcript(resolved.items, read_ledger(resolved.session_state))

    if args.json:
        document = _report_as_json(report)
        if resolved.note:
            document["warning"] = resolved.note
        print(json.dumps(document, indent=2, ensure_ascii=False))
    else:
        _print_text_report(report, resolved.note)

    return _exit_code(report)


if __name__ == "__main__":
    raise SystemExit(main())
