"""
Failure sources — the only I/O in the mining path.

Two adapters, both read-only:

- :func:`read_conversation_errors` reads ``error`` items straight out of
  a conversation store's SQLite file. This is the platform's own durable
  failure record, and it is thin: ``{source, code, message}`` per item,
  where ``code`` is an exception class name rather than an
  :class:`omnigent.errors.ErrorCode`. That thinness is why
  :mod:`omnigent.failure_ledger.patterns` exists.
- :func:`read_junit_failures` reads a JUnit XML report, which stock
  pytest already writes with ``--junit-xml``. No extra dependency, and
  it gives the ledger the other half of its diet: failures from gates,
  not just from live turns.

The SQLite adapter opens the database with ``mode=ro`` and issues plain
SELECTs rather than going through the ORM stores. That is deliberate:
mining must never be able to write to, migrate, or lock a live store,
and a URI-level read-only handle is a stronger guarantee of that than a
convention about which methods to call.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from xml.etree import ElementTree

from omnigent.db.enum_codecs import encode_item_type
from omnigent.failure_ledger.mining import RawFailure, disambiguate_origins

#: Item-type code for a persisted error item. Resolved through the
#: codec rather than hardcoded, so a renumbering upstream cannot make
#: this adapter silently mine the wrong item type.
_ERROR_ITEM_TYPE = encode_item_type("error")


def _read_only_uri(path: str | Path) -> str:
    """Build a SQLite read-only URI for a path.

    :param path: Filesystem path to the database.
    :returns: A ``file:...?mode=ro`` URI with the path's special URI
        characters escaped.
    """
    resolved = Path(path).expanduser()
    # Percent-encode the characters SQLite's URI parser treats
    # specially; POSIX and Windows paths otherwise pass through. "%"
    # goes first: it opens an escape sequence, so a directory named
    # "run%41" would otherwise be read as "runA" and the open would fail.
    escaped = str(resolved).replace("%", "%25").replace("?", "%3f").replace("#", "%23")
    return f"file:{escaped}?mode=ro"


def read_conversation_errors(
    database_path: str | Path,
    *,
    since: int | None = None,
    limit: int | None = None,
) -> tuple[RawFailure, ...]:
    """Read persisted ``error`` items as raw failures.

    :param database_path: Path to a conversation-store SQLite file, e.g.
        ``~/.familiar-studio/chat.db``. Opened read-only.
    :param since: Keep only items with ``created_at >= since`` (unix
        seconds). ``None`` reads the whole history.
    :param limit: Cap on the number of items read, newest last. ``None``
        reads everything matching.
    :returns: Raw failures, oldest first. An item whose ``data`` is not
        a JSON object is skipped rather than guessed at — a malformed
        row is not a failure class.
    :raises sqlite3.Error: When the database cannot be opened or read.
    """
    if since is not None and (isinstance(since, bool) or not isinstance(since, int)):
        raise TypeError("since is not an int")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int)):
        raise TypeError("limit is not an int")

    query = "SELECT response_id, created_at, data FROM conversation_items WHERE type = ?"
    params: list[object] = [_ERROR_ITEM_TYPE]
    if since is not None:
        query += " AND created_at >= ?"
        params.append(since)
    query += " ORDER BY created_at, position"
    if limit is not None:
        query += " LIMIT ?"
        params.append(limit)

    connection = sqlite3.connect(_read_only_uri(database_path), uri=True)
    try:
        rows = connection.execute(query, params).fetchall()
    finally:
        connection.close()

    failures: list[RawFailure] = []
    for response_id, created_at, data in rows:
        payload = _json_object(data)
        if payload is None:
            continue
        failures.append(
            RawFailure(
                source=str(payload.get("source") or ""),
                code=str(payload.get("code") or ""),
                message=str(payload.get("message") or ""),
                occurred_at=int(created_at or 0),
                origin=f"chat.db:{response_id or 'unknown'}",
            )
        )
    return disambiguate_origins(failures)


def _json_object(data: object) -> dict[str, object] | None:
    """Decode an item's ``data`` column to a JSON object, or ``None``."""
    if isinstance(data, bytes):
        try:
            data = data.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not isinstance(data, str):
        return None
    try:
        parsed = json.loads(data)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


def read_junit_failures(
    report_path: str | Path,
    *,
    occurred_at: int,
) -> tuple[RawFailure, ...]:
    """Read failing and erroring test cases from a JUnit XML report.

    Written by stock pytest via ``--junit-xml=<path>``; no plugin
    needed. Skipped cases are not failures and are ignored.

    :param report_path: Path to the JUnit XML file.
    :param occurred_at: Timestamp to stamp on every record, supplied by
        the caller — the report carries a wall-clock ``timestamp``
        attribute in local time with no zone, which is not something to
        silently reinterpret as unix seconds.
    :returns: Raw failures, in document order.
    :raises OSError: When the report cannot be read.
    :raises xml.etree.ElementTree.ParseError: When it is not valid XML.
    """
    if isinstance(occurred_at, bool) or not isinstance(occurred_at, int):
        raise TypeError("occurred_at is not an int")

    tree = ElementTree.parse(Path(report_path).expanduser())
    failures: list[RawFailure] = []
    for case in tree.iter("testcase"):
        classname = case.get("classname") or ""
        name = case.get("name") or ""
        for kind in ("failure", "error"):
            for node in case.findall(kind):
                message = node.get("message") or (node.text or "").strip()
                failures.append(
                    RawFailure(
                        # "gate" separates a test-suite failure from a
                        # live turn failure at the fingerprint level, so
                        # the two never fold into one entry.
                        source="gate",
                        code=node.get("type") or kind,
                        message=message,
                        occurred_at=occurred_at,
                        origin=f"junit:{classname}::{name}" if classname else f"junit:{name}",
                    )
                )
    return disambiguate_origins(failures)
