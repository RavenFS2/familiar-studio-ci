"""Tests for the read-only database loaders.

A reviewer's real situation is "I have somebody's ``chat.db`` and an id".
These tests build exactly that — a SQLite file with the two tables, the
real zstd framing on ``session_state``, and real 16-byte ids — so the
loader is exercised against the on-disk shapes rather than against a
mock of them.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path

import pytest

from omnigent.db.compression import encode
from omnigent.db.db_models import uuid_to_bytes
from omnigent.db.enum_codecs import ITEM_TYPE
from omnigent.provenance.sources import (
    FUNCTION_CALL_OUTPUT_TYPE_CODE,
    FUNCTION_CALL_TYPE_CODE,
    load_conversation,
    load_session_state,
    load_transcript,
    load_transcript_items,
)

_CONVERSATION = uuid.uuid4().hex


def test_the_item_type_code_matches_the_platform_codec() -> None:
    """The duplicated constant tracks ``ITEM_TYPE``.

    The loader hard-codes ``3`` so it can run without importing the ORM
    stack; this test is the guard that keeps the shortcut honest if the
    code table ever changes.
    """
    assert ITEM_TYPE["function_call_output"] == FUNCTION_CALL_OUTPUT_TYPE_CODE
    assert ITEM_TYPE["function_call"] == FUNCTION_CALL_TYPE_CODE


def _build_db(
    path: Path,
    *,
    conversation_id: str | None = _CONVERSATION,
    session_state: dict[str, object] | None = None,
    items: list[dict[str, object]] | None = None,
    calls: list[dict[str, object]] | None = None,
    legacy_text_ids: bool = False,
) -> None:
    """
    Create a minimal database with the two tables the loader reads.

    :param path: File to create.
    :param conversation_id: Conversation to write a metadata row for, or
        ``None`` to write no row at all.
    :param session_state: State to store, framed the way the ORM frames
        it. ``None`` stores SQL NULL.
    :param items: Item payloads; each is stored as one
        ``function_call_output`` row in list order.
    :param calls: ``function_call`` payloads (``{"call_id", "name"}``),
        written before the outputs so the tool join has something to
        match against.
    :param legacy_text_ids: Store ids as hex text instead of 16 raw
        bytes, reproducing rows written before the column became a BLOB.
    """
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE omnigent_conversation_metadata "
            "(workspace_id INTEGER, id BLOB, session_state BLOB)",
        )
        connection.execute(
            "CREATE TABLE conversation_items "
            "(workspace_id INTEGER, conversation_id BLOB, id BLOB, "
            "position INTEGER, type INTEGER, data TEXT)",
        )
        if conversation_id is not None:
            stored_id = (
                uuid_to_bytes(conversation_id).hex()
                if legacy_text_ids
                else uuid_to_bytes(conversation_id)
            )
            connection.execute(
                "INSERT INTO omnigent_conversation_metadata VALUES (?, ?, ?)",
                (
                    0,
                    stored_id,
                    encode(json.dumps(session_state)) if session_state is not None else None,
                ),
            )
            position = 0
            for payload in calls or []:
                connection.execute(
                    "INSERT INTO conversation_items VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        0,
                        stored_id,
                        uuid_to_bytes(uuid.uuid4().hex),
                        position,
                        FUNCTION_CALL_TYPE_CODE,
                        json.dumps(payload),
                    ),
                )
                position += 1
            for payload in items or []:
                connection.execute(
                    "INSERT INTO conversation_items VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        0,
                        stored_id,
                        uuid_to_bytes(uuid.uuid4().hex),
                        position,
                        FUNCTION_CALL_OUTPUT_TYPE_CODE,
                        json.dumps(payload),
                    ),
                )
                position += 1
        connection.commit()
    finally:
        connection.close()


def test_a_framed_session_state_round_trips_out_of_the_database(tmp_path: Path) -> None:
    """The loader decodes the same framing the ORM writes.

    The state is large enough to cross the compression threshold, so the
    zstd path — not just the raw-framed path — is exercised.
    """
    db = tmp_path / "chat.db"
    state = {"tool_provenance.records": [{"d": "x" * 64}], "padding": "y" * 200}
    _build_db(db, session_state=state)

    loaded, found = load_session_state(db, _CONVERSATION)

    assert found
    assert loaded == state


def test_a_short_session_state_uses_the_uncompressed_frame(tmp_path: Path) -> None:
    """Values below the compression threshold decode too."""
    db = tmp_path / "chat.db"
    _build_db(db, session_state={"a": 1})

    loaded, found = load_session_state(db, _CONVERSATION)

    assert (loaded, found) == ({"a": 1}, True)


def test_a_missing_conversation_reports_not_found(tmp_path: Path) -> None:
    """Wrong id or wrong database is a reported fact, not an empty pass."""
    db = tmp_path / "chat.db"
    _build_db(db, conversation_id=None)

    loaded, found = load_session_state(db, _CONVERSATION)

    assert loaded == {}
    assert not found


def test_a_null_session_state_reads_as_empty_but_found(tmp_path: Path) -> None:
    """The row exists and has never had state written."""
    db = tmp_path / "chat.db"
    _build_db(db, session_state=None)

    loaded, found = load_session_state(db, _CONVERSATION)

    assert loaded == {}
    assert found


def test_legacy_text_ids_still_resolve(tmp_path: Path) -> None:
    """SQLite's dynamic typing means old rows come back as hex text."""
    db = tmp_path / "chat.db"
    _build_db(db, session_state={"a": 1}, legacy_text_ids=True)

    _loaded, found = load_session_state(db, _CONVERSATION)

    assert found


def test_a_dashed_conversation_id_is_accepted(tmp_path: Path) -> None:
    """Reviewers paste ids in whatever form they were shown."""
    db = tmp_path / "chat.db"
    _build_db(db, session_state={"a": 1})
    dashed = str(uuid.UUID(hex=_CONVERSATION))

    _loaded, found = load_session_state(db, dashed)

    assert found


def test_tool_outputs_are_returned_in_transcript_order(tmp_path: Path) -> None:
    """Items come back ordered by position with their call ids."""
    db = tmp_path / "chat.db"
    _build_db(
        db,
        session_state={},
        items=[
            {"call_id": "call_1", "output": "first"},
            {"call_id": "call_2", "output": "second"},
        ],
    )

    items = load_transcript_items(db, _CONVERSATION)

    assert [(item.call_id, item.output, item.position) for item in items] == [
        ("call_1", "first", 0),
        ("call_2", "second", 1),
    ]
    assert all(len(item.item_id) == 32 for item in items)


def test_rows_that_are_not_tool_outputs_are_skipped(tmp_path: Path) -> None:
    """A payload without a string ``output`` cannot be verified as one."""
    db = tmp_path / "chat.db"
    _build_db(
        db,
        session_state={},
        items=[
            {"call_id": "call_1", "output": "kept"},
            {"call_id": "call_2"},
            {"call_id": "call_3", "output": 42},
            ["not an object"],
        ],
    )

    items = load_transcript_items(db, _CONVERSATION)

    assert [item.output for item in items] == ["kept"]


def test_the_tool_name_is_joined_from_the_paired_call(tmp_path: Path) -> None:
    """The output row does not name its tool; the call row does.

    Verification needs the name to tell "this tool is never observed
    here" from "this output was invented", so the join is not cosmetic.
    """
    db = tmp_path / "chat.db"
    _build_db(
        db,
        session_state={},
        calls=[
            {"call_id": "call_1", "name": "sys_os_shell", "arguments": "{}"},
            {"call_id": "call_2", "name": "web_fetch", "arguments": "{}"},
        ],
        items=[
            {"call_id": "call_1", "output": "uid=0(root)"},
            {"call_id": "call_2", "output": "<html>"},
        ],
    )

    items = load_transcript_items(db, _CONVERSATION)

    assert [(item.call_id, item.tool) for item in items] == [
        ("call_1", "sys_os_shell"),
        ("call_2", "web_fetch"),
    ]


def test_a_reused_call_id_still_pairs_each_output_with_its_own_call(tmp_path: Path) -> None:
    """``call_id`` is not unique, and keying on it corrupts the pairing.

    Taken from a real conversation in the installed desktop app: the
    native Claude harness reuses one id across consecutive calls, so a
    dict keyed by ``call_id`` keeps only the last and hands the earlier
    output the wrong command — and, worse, the wrong *tool name*, which
    then drives the coverage verdict.
    """
    db = tmp_path / "chat.db"
    connection = sqlite3.connect(db)
    connection.execute(
        "CREATE TABLE omnigent_conversation_metadata "
        "(workspace_id INTEGER, id BLOB, session_state BLOB)",
    )
    connection.execute(
        "CREATE TABLE conversation_items "
        "(workspace_id INTEGER, conversation_id BLOB, id BLOB, "
        "position INTEGER, type INTEGER, data TEXT)",
    )
    stored_id = uuid_to_bytes(_CONVERSATION)
    connection.execute(
        "INSERT INTO omnigent_conversation_metadata VALUES (?, ?, ?)",
        (0, stored_id, encode(json.dumps({}))),
    )
    # One id, two different calls, interleaved with their outputs — the
    # exact shape observed on disk.
    rows: list[tuple[int, int, dict[str, object]]] = [
        (
            0,
            FUNCTION_CALL_TYPE_CODE,
            {"call_id": "toolu_X", "name": "ToolSearch", "arguments": "{}"},
        ),
        (1, FUNCTION_CALL_OUTPUT_TYPE_CODE, {"call_id": "toolu_X", "output": "search result"}),
        (
            2,
            FUNCTION_CALL_TYPE_CODE,
            {"call_id": "toolu_X", "name": "sys_os_shell", "arguments": '{"command": "ls"}'},
        ),
        (3, FUNCTION_CALL_OUTPUT_TYPE_CODE, {"call_id": "toolu_X", "output": "shell result"}),
    ]
    for position, item_type, payload in rows:
        connection.execute(
            "INSERT INTO conversation_items VALUES (?, ?, ?, ?, ?, ?)",
            (
                0,
                stored_id,
                uuid_to_bytes(uuid.uuid4().hex),
                position,
                item_type,
                json.dumps(payload),
            ),
        )
    connection.commit()
    connection.close()

    items, calls = load_transcript(db, _CONVERSATION)

    assert [(item.output, item.tool) for item in items] == [
        ("search result", "ToolSearch"),
        ("shell result", "sys_os_shell"),
    ]
    assert calls[items[0].item_id].tool == "ToolSearch"
    assert calls[items[1].item_id].arguments == '{"command": "ls"}'


def test_the_call_mapping_is_keyed_by_output_item_id(tmp_path: Path) -> None:
    """Item ids are uuids; call ids are not guaranteed unique."""
    db = tmp_path / "chat.db"
    _build_db(
        db,
        session_state={},
        calls=[{"call_id": "call_1", "name": "sys_os_shell", "arguments": '{"command": "id"}'}],
        items=[{"call_id": "call_1", "output": "uid=0"}],
    )

    items, calls = load_transcript(db, _CONVERSATION)

    assert set(calls) == {items[0].item_id}
    assert calls[items[0].item_id].parsed_arguments() == {"command": "id"}


def test_unparsable_call_arguments_decode_to_none(tmp_path: Path) -> None:
    """A malformed arguments blob must not crash a review."""
    db = tmp_path / "chat.db"
    _build_db(
        db,
        session_state={},
        calls=[{"call_id": "call_1", "name": "sys_os_shell", "arguments": "{not json"}],
        items=[{"call_id": "call_1", "output": "out"}],
    )

    _items, calls = load_transcript(db, _CONVERSATION)

    assert next(iter(calls.values())).parsed_arguments() is None


def test_an_output_with_no_paired_call_has_no_tool(tmp_path: Path) -> None:
    """Unknown is represented as ``None``, never guessed."""
    db = tmp_path / "chat.db"
    _build_db(db, session_state={}, items=[{"call_id": "orphan", "output": "x"}])

    assert load_transcript_items(db, _CONVERSATION)[0].tool is None


def test_a_call_row_is_not_returned_as_an_output(tmp_path: Path) -> None:
    """Both types are read, only outputs are verified."""
    db = tmp_path / "chat.db"
    _build_db(
        db,
        session_state={},
        calls=[{"call_id": "call_1", "name": "sys_os_shell", "arguments": "{}"}],
        items=[{"call_id": "call_1", "output": "only this"}],
    )

    items = load_transcript_items(db, _CONVERSATION)

    assert [item.output for item in items] == ["only this"]


def test_an_item_without_a_call_id_still_loads(tmp_path: Path) -> None:
    """The digest, not the call id, is what verification matches on."""
    db = tmp_path / "chat.db"
    _build_db(db, session_state={}, items=[{"output": "orphan"}])

    items = load_transcript_items(db, _CONVERSATION)

    assert items[0].call_id == ""


def test_load_conversation_reads_state_and_items_together(tmp_path: Path) -> None:
    """The convenience loader returns one snapshot."""
    db = tmp_path / "chat.db"
    _build_db(db, session_state={"k": "v"}, items=[{"call_id": "c", "output": "o"}])

    snapshot = load_conversation(db, _CONVERSATION)

    assert snapshot.found
    assert snapshot.session_state == {"k": "v"}
    assert len(snapshot.items) == 1
    assert snapshot.conversation_id == _CONVERSATION


def test_items_may_live_in_a_second_database(tmp_path: Path) -> None:
    """``conversation_storage_location`` can split the two tables apart."""
    metadata_db = tmp_path / "omnigent.db"
    items_db = tmp_path / "conversations.db"
    _build_db(metadata_db, session_state={"k": "v"})
    _build_db(items_db, session_state={}, items=[{"call_id": "c", "output": "o"}])

    snapshot = load_conversation(metadata_db, _CONVERSATION, items_db_path=items_db)

    assert snapshot.session_state == {"k": "v"}
    assert [item.output for item in snapshot.items] == ["o"]


def test_a_missing_database_file_fails_loudly(tmp_path: Path) -> None:
    """SQLite's own ``mode=ro`` error does not say which path failed."""
    with pytest.raises(FileNotFoundError, match="database not found"):
        load_session_state(tmp_path / "absent.db", _CONVERSATION)


def test_the_loader_never_writes(tmp_path: Path) -> None:
    """The connection is read-only, so a stray write would fail.

    Pinned by asserting the file's bytes are untouched after a load —
    a plain ``mode=rw`` connection would rewrite the WAL/journal state.
    """
    db = tmp_path / "chat.db"
    _build_db(db, session_state={"a": 1}, items=[{"call_id": "c", "output": "o"}])
    before = db.read_bytes()

    load_conversation(db, _CONVERSATION)

    assert db.read_bytes() == before


def test_a_malformed_conversation_id_is_refused(tmp_path: Path) -> None:
    """A truncated id must not silently match nothing."""
    db = tmp_path / "chat.db"
    _build_db(db, session_state={})

    with pytest.raises(ValueError, match="uuid"):
        load_session_state(db, "not-a-uuid")
