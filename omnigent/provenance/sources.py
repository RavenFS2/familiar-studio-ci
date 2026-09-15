"""Read-only loaders: pull a conversation's ledger and transcript.

Verification must be possible for someone who has the database file and
nothing else — no running server, no session, no write access. That is
the same read-only route ``METRIC.md`` already prescribes for counting
delivery receipts, and it is the only route a reviewer of somebody else's
run actually has.

Two tables are involved, and they can live in two files:

- ``omnigent_conversation_metadata.session_state`` — the ledger, a
  zstd-framed JSON blob (:mod:`omnigent.db.compression`);
- ``conversation_items`` — the transcript, whose
  ``function_call_output`` rows (type code ``3``) hold
  ``{"call_id", "output"}`` as plain JSON, and whose ``function_call``
  rows (type code ``2``) hold ``{"call_id", "name", …}``. Both are read:
  the output row does not name its tool, and verification needs the
  name to tell "this tool is never observed here" from "this output was
  invented".

They are the same SQLite file in a default install, but the conversation
tables can be hosted separately, so the loader takes an optional second
path rather than assuming.

Everything here opens SQLite with ``mode=ro`` and never issues a write.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from omnigent.provenance.verify import TranscriptItem

# ``omnigent.db.enum_codecs.ITEM_TYPE["function_call_output"]``. Duplicated
# as a constant with an assertion in the tests rather than imported at
# module scope, so a reviewer can run this loader against a database
# without importing the ORM stack.
FUNCTION_CALL_OUTPUT_TYPE_CODE = 3

# ``omnigent.db.enum_codecs.ITEM_TYPE["function_call"]`` — the row that
# names the tool. Same duplication, same test guarding it.
FUNCTION_CALL_TYPE_CODE = 2


@dataclass(frozen=True)
class ToolCall:
    """
    A ``function_call`` row — the request half of one tool use.

    :param call_id: Correlation key shared with the output item, e.g.
        ``"call_abc123"``.
    :param tool: Tool name, e.g. ``"sys_os_shell"``.
    :param arguments: The stored arguments, JSON-encoded as the model
        emitted them.
    :param position: Zero-based ordering index within the conversation.
    """

    call_id: str
    tool: str
    arguments: str
    position: int = -1

    def parsed_arguments(self) -> dict[str, Any] | None:  # type: ignore[explicit-any]
        """
        Decode :attr:`arguments`, or ``None`` when it is not an object.

        :returns: The parsed arguments mapping, or ``None``.
        """
        try:
            parsed = json.loads(self.arguments)
        except (TypeError, ValueError):
            return None
        return parsed if isinstance(parsed, dict) else None


@dataclass(frozen=True)
class ConversationSnapshot:
    """
    What verification needs about one conversation, read once.

    :param conversation_id: Bare 32-char hex id as requested.
    :param session_state: The decoded session state, empty when the row
        exists but has never had state written.
    :param items: ``function_call_output`` items in transcript order.
    :param calls: Each output's originating ``function_call`` row, keyed
        by the **output item's** id — ``call_id`` is reused by some
        harnesses and cannot key this. Carries the arguments, which the
        output rows do not; replay needs them.
    :param found: Whether a metadata row for this conversation exists at
        all. ``False`` means the id is wrong or the database is not the
        one that ran the session — reported instead of silently
        verifying an empty transcript.
    """

    conversation_id: str
    session_state: dict[str, Any]  # type: ignore[explicit-any]
    items: tuple[TranscriptItem, ...]
    found: bool
    calls: dict[str, ToolCall] = field(default_factory=dict)


def _connect_read_only(path: Path) -> sqlite3.Connection:
    """
    Open *path* strictly read-only.

    :param path: Path to the SQLite database file.
    :returns: An open connection.
    :raises FileNotFoundError: If the file does not exist — SQLite's own
        ``mode=ro`` error is opaque about which path failed.
    """
    if not path.exists():
        raise FileNotFoundError(f"database not found: {path}")
    uri = f"file:{path.as_posix()}?mode=ro"
    return sqlite3.connect(uri, uri=True)


def _id_variants(conversation_id: str) -> tuple[object, ...]:
    """
    Every stored form the id might take.

    ``Uuid16`` columns hold 16 raw bytes, but SQLite's dynamic typing
    means a row written before the column became a BLOB comes back as
    text — so both forms are offered to the query.

    :param conversation_id: Bare, dashed, or legacy-prefixed id.
    :returns: Values to match against the ``id`` column.
    :raises ValueError: If the id is not a 32-char hex uuid.
    """
    from omnigent.db.db_models import uuid_to_bytes

    raw = uuid_to_bytes(conversation_id)
    return (raw, raw.hex())


def _decode_session_state(value: object) -> dict[str, Any]:  # type: ignore[explicit-any]
    """
    Decode one ``session_state`` column value into a dict.

    :param value: The stored column value — framed bytes, legacy text, or
        ``None``.
    :returns: The parsed state, or an empty dict when absent or unparsable
        as an object.
    """
    from omnigent.db.compression import decode

    text = decode(value)  # type: ignore[arg-type]
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def load_session_state(
    db_path: Path,
    conversation_id: str,
) -> tuple[dict[str, Any], bool]:  # type: ignore[explicit-any]
    """
    Read one conversation's ``session_state``.

    :param db_path: Path to the database holding
        ``omnigent_conversation_metadata``.
    :param conversation_id: Bare 32-char hex conversation id.
    :returns: ``(state, found)``; *found* is ``False`` when no metadata
        row exists for the id.
    """
    variants = _id_variants(conversation_id)
    connection = _connect_read_only(db_path)
    try:
        cursor = connection.execute(
            "SELECT session_state FROM omnigent_conversation_metadata "
            "WHERE id = ? OR id = ? LIMIT 1",
            variants,
        )
        row = cursor.fetchone()
    finally:
        connection.close()
    if row is None:
        return {}, False
    return _decode_session_state(row[0]), True


def load_transcript_items(
    db_path: Path,
    conversation_id: str,
) -> tuple[TranscriptItem, ...]:
    """
    Read one conversation's ``function_call_output`` items, in order.

    :param db_path: Path to the database holding ``conversation_items``.
    :param conversation_id: Bare 32-char hex conversation id.
    :returns: The items, oldest first, each carrying the tool name from
        its paired ``function_call`` row when one exists. Rows whose
        payload does not parse as ``{"call_id", "output"}`` are skipped
        — they are not tool outputs and cannot be verified as such.
    """
    return load_transcript(db_path, conversation_id)[0]


def load_transcript(
    db_path: Path,
    conversation_id: str,
) -> tuple[tuple[TranscriptItem, ...], dict[str, ToolCall]]:
    """
    Read both halves of every tool use in one conversation.

    **``call_id`` is not unique.** Measured on a real conversation from
    the installed desktop app: the native Claude harness reuses one id
    across consecutive calls, so ``toolu_01BKYEAb…`` names both a
    ``command -v claude …`` at position 11 and a ``command -v yt-dlp …``
    at position 13, each with its own output. Keying the request rows by
    ``call_id`` therefore pairs half the outputs with the wrong command
    — last write wins, and the wrong one wins.

    Pairing walks the rows in position order and gives each output the
    **oldest still-unclaimed request sharing its id** — chronological
    order, so two calls issued before either answers still line up with
    their own outputs. The returned mapping is keyed by output *item
    id*, which is a uuid and genuinely unique.

    (This is also why verification matches on the output digest rather
    than on ``call_id`` — an id-based correlation would have been built
    on a key the store does not guarantee.)

    :param db_path: Path to the database holding ``conversation_items``.
    :param conversation_id: Bare 32-char hex conversation id.
    :returns: ``(outputs, calls_by_item_id)`` — outputs oldest first with
        their tool names joined on, and each output's originating
        request row keyed by the output's item id.
    """
    variants = _id_variants(conversation_id)
    connection = _connect_read_only(db_path)
    try:
        cursor = connection.execute(
            "SELECT id, data, position, type FROM conversation_items "
            "WHERE (conversation_id = ? OR conversation_id = ?) AND type IN (?, ?) "
            "ORDER BY position",
            (*variants, FUNCTION_CALL_OUTPUT_TYPE_CODE, FUNCTION_CALL_TYPE_CODE),
        )
        rows = cursor.fetchall()
    finally:
        connection.close()

    # Requests awaiting an output, newest last, per call id. An output
    # pops the most recent one — the nearest preceding call — so a reused
    # id cannot hand an output somebody else's command.
    pending: dict[str, list[ToolCall]] = {}
    items: list[TranscriptItem] = []
    calls_by_item: dict[str, ToolCall] = {}

    for raw_item_id, data, position, item_type in rows:
        try:
            payload = json.loads(data)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        call_id = payload.get("call_id")
        call_id = call_id if isinstance(call_id, str) else ""
        ordering = position if isinstance(position, int) else -1

        if item_type == FUNCTION_CALL_TYPE_CODE:
            name = payload.get("name")
            if call_id and isinstance(name, str) and name:
                arguments = payload.get("arguments")
                pending.setdefault(call_id, []).append(
                    ToolCall(
                        call_id=call_id,
                        tool=name,
                        arguments=arguments if isinstance(arguments, str) else "",
                        position=ordering,
                    ),
                )
            continue

        output = payload.get("output")
        if not isinstance(output, str):
            continue
        item_id = _hex_id(raw_item_id)
        queued = pending.get(call_id)
        call = queued.pop(0) if queued else None
        if call is not None:
            calls_by_item[item_id] = call
        items.append(
            TranscriptItem(
                item_id=item_id,
                call_id=call_id,
                output=output,
                position=ordering,
                tool=call.tool if call is not None else None,
            ),
        )

    return tuple(items), calls_by_item


def _hex_id(value: object) -> str:
    """
    Present a stored id as bare hex.

    :param value: The stored ``id`` column value — bytes or text.
    :returns: Bare lowercase hex, or the value's string form.
    """
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, memoryview):
        return bytes(value).hex()
    return str(value)


def load_conversation(
    db_path: Path,
    conversation_id: str,
    *,
    items_db_path: Path | None = None,
) -> ConversationSnapshot:
    """
    Read everything verification needs about one conversation.

    :param db_path: Path to the database holding
        ``omnigent_conversation_metadata``, e.g.
        ``~/.familiar-studio/chat.db``.
    :param conversation_id: Bare 32-char hex conversation id.
    :param items_db_path: Path to the database holding
        ``conversation_items`` when it is hosted separately. ``None``
        uses *db_path*.
    :returns: The snapshot.
    """
    state, found = load_session_state(db_path, conversation_id)
    items, calls = load_transcript(items_db_path or db_path, conversation_id)
    return ConversationSnapshot(
        conversation_id=conversation_id,
        session_state=state,
        items=items,
        found=found,
        calls=calls,
    )
