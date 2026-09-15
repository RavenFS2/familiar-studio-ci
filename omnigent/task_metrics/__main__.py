"""
``python -m omnigent.task_metrics`` — read the completion numbers.

Reads a task store and prints what closed in a window and what those
closings rest on.

Read-only, and proven so rather than asserted. Two things write to a
database merely by connecting to it, and both are disarmed here:

- the shared engine factory runs Alembic to head on first open, so a
  metric pointed at a live database still served by the previous build
  would upgrade it silently. This opens its own engine, and refuses with
  exit ``2`` when the schema predates the task tables instead of
  helpfully migrating a database it does not own;
- opening a WAL-mode SQLite file read-write checkpoints the log into the
  main file and deletes the ``-wal``. SQLite is therefore opened with
  ``mode=ro``, which reads the same committed content and leaves both
  files byte-identical.

``--database-uri`` is required and never defaulted. A metric tool that
guesses at a database can silently report on the wrong one, and this
project has already spent a measurement cycle discovering that the
numbers came from a store nobody was writing to.

Exit codes: ``0`` success, ``2`` unusable input or a schema without the
task tables. ``--fail-if-unverified``
additionally exits ``1`` when any success in the window rests only on an
agent's own report — the gate to use when a completion claim is supposed
to mean something a machine or a person checked.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from urllib.parse import quote

from sqlalchemy import create_engine, inspect

from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore
from omnigent.task_metrics.report import build_report, render_text, to_dict

_SECONDS_PER_DAY = 86_400


_SQLITE_PREFIX = "sqlite:///"


def read_only_uri(database_uri: str) -> str | None:
    """Rewrite a SQLite URI so the file is opened read-only.

    Opening a WAL-mode SQLite database read-write checkpoints the log
    into the main file and deletes the ``-wal`` — a real modification of
    a database this tool does not own, and one that happens merely by
    connecting. SQLite's ``mode=ro`` reads the same committed content
    (the WAL included) and leaves both files byte-identical.

    Non-SQLite URIs are returned unchanged: a server-backed dialect has
    no such connect-time write, and this tool only issues SELECTs.

    :param database_uri: The URI as given on the command line.
    :returns: The URI to connect with, or ``None`` when a SQLite URI
        carries a query string. Merging query parameters into SQLite's
        own URI namespace can change connection semantics silently, so
        that case is refused rather than guessed at.
    """
    if not database_uri.startswith(_SQLITE_PREFIX):
        return database_uri
    path = database_uri[len(_SQLITE_PREFIX) :]
    if not path or path == ":memory:" or path.startswith("file:"):
        return database_uri
    if "?" in path:
        return None
    # Backslashes are not valid in a URI filename; SQLite accepts the
    # forward-slash form on Windows.
    quoted = quote(path.replace("\\", "/"), safe="/:")
    return f"{_SQLITE_PREFIX}file:{quoted}?mode=ro&uri=true"


def _build_parser() -> argparse.ArgumentParser:
    """Build the argument parser.

    :returns: The configured parser.
    """
    parser = argparse.ArgumentParser(
        prog="python -m omnigent.task_metrics",
        description="Report task completion and what each success rests on.",
    )
    parser.add_argument(
        "--database-uri",
        required=True,
        help='SQLAlchemy URI of the task store, e.g. "sqlite:///chat.db". Never defaulted.',
    )
    parser.add_argument(
        "--days",
        type=float,
        default=None,
        help="Window size in days, counted back from now. Omit for all tasks ever.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=10_000,
        help="Maximum tasks to read (default 10000). Narrow the window instead of raising it.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of text.")
    parser.add_argument(
        "--fail-if-unverified",
        action="store_true",
        help="Exit 1 when any success rests only on the agent's own report.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the CLI.

    :param argv: Argument list, or ``None`` to read ``sys.argv``.
    :returns: Process exit code.
    """
    args = _build_parser().parse_args(argv)
    if args.days is not None and args.days <= 0:
        print("--days must be positive", file=sys.stderr)
        return 2
    if args.limit < 1:
        print("--limit must be at least 1", file=sys.stderr)
        return 2

    since = None if args.days is None else int(time.time() - args.days * _SECONDS_PER_DAY)
    # A plain engine, not the shared cached factory: that one migrates to
    # head on first open, and measuring a database is not permission to
    # change it.
    connect_uri = read_only_uri(args.database_uri)
    if connect_uri is None:
        print(
            "a sqlite:// URI with a query string cannot be opened read-only "
            "without changing its connection semantics; pass the plain file URI",
            file=sys.stderr,
        )
        return 2
    engine = create_engine(connect_uri)
    try:
        tables = set(inspect(engine).get_table_names())
    except Exception as error:  # noqa: BLE001 - any driver failure is unusable input
        print(f"cannot read {args.database_uri}: {error}", file=sys.stderr)
        return 2
    if "tasks" not in tables:
        print(
            "this database has no tasks table — its schema predates the task "
            "vertical. Migrate it deliberately (start the server that owns it) "
            "rather than letting a metric tool upgrade it.",
            file=sys.stderr,
        )
        return 2
    store = SqlAlchemyTaskStore(connect_uri, engine=engine)
    report = build_report(store.outcomes(since=since, limit=args.limit))

    if args.json:
        print(json.dumps(to_dict(report), indent=2, sort_keys=True))
    else:
        window = "all time" if args.days is None else f"last {args.days:g} days"
        print(f"Task completion — {window}")
        print(render_text(report))

    if args.fail_if_unverified and report.asserted_successes:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
