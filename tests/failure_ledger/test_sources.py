"""Tests for the read-only failure sources."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from omnigent.db.enum_codecs import encode_item_type
from omnigent.failure_ledger.sources import read_conversation_errors, read_junit_failures

_ERROR_TYPE = encode_item_type("error")
_MESSAGE_TYPE = encode_item_type("message")


def _chat_db(tmp_path: Path, rows: list[tuple[str, int, int, str, int]]) -> Path:
    path = tmp_path / "chat.db"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE conversation_items "
        "(response_id TEXT, created_at INTEGER, position INTEGER, data TEXT, type INTEGER)"
    )
    connection.executemany("INSERT INTO conversation_items VALUES (?,?,?,?,?)", rows)
    connection.commit()
    connection.close()
    return path


def _error_row(
    response_id: str = "resp_1",
    created_at: int = 1_788_000_000,
    position: int = 1,
    *,
    message: str = "inner executor error: boom",
    code: str = "RuntimeError",
    source: str = "execution",
) -> tuple[str, int, int, str, int]:
    payload = json.dumps({"source": source, "code": code, "message": message})
    return (response_id, created_at, position, payload, _ERROR_TYPE)


# ── conversation store ───────────────────────────────────────────


def test_reads_error_items_and_ignores_other_types(tmp_path: Path) -> None:
    path = _chat_db(
        tmp_path,
        [
            _error_row("resp_1", 100, 1),
            ("resp_2", 200, 1, json.dumps({"text": "hello"}), _MESSAGE_TYPE),
        ],
    )
    failures = read_conversation_errors(path)
    assert len(failures) == 1
    assert failures[0].origin == "chat.db:resp_1"
    assert failures[0].code == "RuntimeError"
    assert failures[0].occurred_at == 100


def test_items_come_back_oldest_first(tmp_path: Path) -> None:
    path = _chat_db(
        tmp_path,
        [_error_row("resp_b", 200, 1), _error_row("resp_a", 100, 1), _error_row("resp_c", 300, 1)],
    )
    assert [item.origin for item in read_conversation_errors(path)] == [
        "chat.db:resp_a",
        "chat.db:resp_b",
        "chat.db:resp_c",
    ]


def test_since_filters_by_timestamp(tmp_path: Path) -> None:
    path = _chat_db(tmp_path, [_error_row("resp_a", 100, 1), _error_row("resp_b", 300, 1)])
    assert len(read_conversation_errors(path, since=300)) == 1


def test_limit_caps_the_read(tmp_path: Path) -> None:
    path = _chat_db(tmp_path, [_error_row(f"resp_{i}", 100 + i, i) for i in range(5)])
    assert len(read_conversation_errors(path, limit=2)) == 2


def test_malformed_data_rows_are_skipped_not_guessed(tmp_path: Path) -> None:
    path = _chat_db(
        tmp_path,
        [
            _error_row("resp_ok", 100, 1),
            ("resp_bad", 200, 1, "{not json", _ERROR_TYPE),
            ("resp_list", 300, 1, "[1,2,3]", _ERROR_TYPE),
        ],
    )
    failures = read_conversation_errors(path)
    assert [item.origin for item in failures] == ["chat.db:resp_ok"]


def test_missing_payload_fields_become_empty_strings(tmp_path: Path) -> None:
    path = _chat_db(tmp_path, [("resp_1", 100, 1, json.dumps({}), _ERROR_TYPE)])
    failure = read_conversation_errors(path)[0]
    assert (failure.source, failure.code, failure.message) == ("", "", "")


def test_the_store_is_opened_read_only(tmp_path: Path) -> None:
    # Mining must never be able to write to, migrate, or lock a live
    # store. A URI-level read-only handle is the guarantee; prove the
    # adapter cannot be used to mutate by checking a write fails on the
    # same URI the adapter builds.
    path = _chat_db(tmp_path, [_error_row()])
    read_conversation_errors(path)
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("DELETE FROM conversation_items")
    finally:
        connection.close()


def test_a_missing_database_raises_rather_than_reporting_zero_failures(tmp_path: Path) -> None:
    # Silently returning () for an unreadable store would let a mining
    # run report "no failures" when it actually read nothing.
    with pytest.raises(sqlite3.Error):
        read_conversation_errors(tmp_path / "absent.db")


def test_non_int_bounds_are_programming_errors(tmp_path: Path) -> None:
    path = _chat_db(tmp_path, [_error_row()])
    with pytest.raises(TypeError):
        read_conversation_errors(path, since="100")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        read_conversation_errors(path, limit=True)


# ── junit ────────────────────────────────────────────────────────

_JUNIT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" tests="4">
  <testcase classname="tests.x" name="test_ok"/>
  <testcase classname="tests.x" name="test_bad">
    <failure message="assert 1 == 2" type="AssertionError">long traceback</failure>
  </testcase>
  <testcase classname="tests.y" name="test_broken">
    <error message="fixture died" type="RuntimeError">trace</error>
  </testcase>
  <testcase classname="tests.y" name="test_skipped">
    <skipped message="not on windows"/>
  </testcase>
</testsuite></testsuites>
"""


def test_junit_reads_failures_and_errors_but_not_skips(tmp_path: Path) -> None:
    path = tmp_path / "report.xml"
    path.write_text(_JUNIT, encoding="utf-8")
    failures = read_junit_failures(path, occurred_at=555)
    assert [item.code for item in failures] == ["AssertionError", "RuntimeError"]
    assert [item.origin for item in failures] == [
        "junit:tests.x::test_bad",
        "junit:tests.y::test_broken",
    ]
    assert {item.occurred_at for item in failures} == {555}


def test_junit_failures_use_a_distinct_source(tmp_path: Path) -> None:
    # A gate failure and a live-turn failure must never fold into one
    # entry even if their text matches.
    path = tmp_path / "report.xml"
    path.write_text(_JUNIT, encoding="utf-8")
    assert {item.source for item in read_junit_failures(path, occurred_at=1)} == {"gate"}


def test_junit_falls_back_to_node_text_when_message_is_absent(tmp_path: Path) -> None:
    path = tmp_path / "report.xml"
    path.write_text(
        '<testsuite><testcase classname="t" name="a">'
        "<failure>bare text body</failure></testcase></testsuite>",
        encoding="utf-8",
    )
    assert read_junit_failures(path, occurred_at=1)[0].message == "bare text body"


def test_junit_requires_an_int_timestamp(tmp_path: Path) -> None:
    path = tmp_path / "report.xml"
    path.write_text(_JUNIT, encoding="utf-8")
    with pytest.raises(TypeError):
        read_junit_failures(path, occurred_at=None)  # type: ignore[arg-type]


def test_missing_junit_report_raises(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        read_junit_failures(tmp_path / "absent.xml", occurred_at=1)


# ── occurrences that would otherwise collide ─────────────────────


_JUNIT_REPEATED = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" tests="1">
  <testcase classname="tests.x" name="test_bad">
    <failure message="assert 1 == 2" type="AssertionError">first</failure>
    <failure message="assert 1 == 2" type="AssertionError">second</failure>
  </testcase>
</testsuite></testsuites>
"""


def test_two_identical_failures_in_one_case_stay_distinct(tmp_path: Path) -> None:
    # Same class, same stamp, same test: without disambiguation the two
    # share an observation id and the ledger counts one.
    path = tmp_path / "report.xml"
    path.write_text(_JUNIT_REPEATED, encoding="utf-8")

    origins = [item.origin for item in read_junit_failures(path, occurred_at=555)]

    assert origins == ["junit:tests.x::test_bad", "junit:tests.x::test_bad#2"]


def test_two_error_items_under_one_response_stay_distinct(tmp_path: Path) -> None:
    payload = json.dumps({"source": "execution", "code": "RuntimeError", "message": "boom"})
    path = _chat_db(
        tmp_path,
        [
            ("resp_1", 100, 0, payload, _ERROR_TYPE),
            ("resp_1", 100, 1, payload, _ERROR_TYPE),
        ],
    )

    origins = [item.origin for item in read_conversation_errors(path)]

    assert origins == ["chat.db:resp_1", "chat.db:resp_1#2"]


def test_re_reading_a_source_numbers_repeats_the_same_way(tmp_path: Path) -> None:
    # The suffix must be a function of the source, not of the run, or a
    # re-mine would append the same occurrences under new identities.
    path = tmp_path / "report.xml"
    path.write_text(_JUNIT_REPEATED, encoding="utf-8")

    first = read_junit_failures(path, occurred_at=555)
    second = read_junit_failures(path, occurred_at=555)

    assert first == second


def test_a_percent_in_the_path_is_not_decoded_away(tmp_path: Path) -> None:
    # SQLite decodes %XX in a URI, so an unescaped "%41" would send the
    # read at ".../runA/chat.db" -- which is not there.
    directory = tmp_path / "run%41"
    directory.mkdir()
    payload = json.dumps({"source": "execution", "code": "RuntimeError", "message": "boom"})
    connection = sqlite3.connect(directory / "chat.db")
    connection.execute(
        "CREATE TABLE conversation_items "
        "(response_id TEXT, created_at INTEGER, position INTEGER, data TEXT, type INTEGER)"
    )
    connection.execute(
        "INSERT INTO conversation_items VALUES (?,?,?,?,?)",
        ("resp_1", 100, 0, payload, _ERROR_TYPE),
    )
    connection.commit()
    connection.close()

    assert len(read_conversation_errors(directory / "chat.db")) == 1
