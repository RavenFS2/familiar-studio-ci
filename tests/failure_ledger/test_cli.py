"""Tests for ``python -m omnigent.failure_ledger``."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from omnigent.db.enum_codecs import encode_item_type
from omnigent.failure_ledger.__main__ import EXIT_FINDING, EXIT_OK, EXIT_UNUSABLE, run

_ERROR_TYPE = encode_item_type("error")
QUOTA = "inner executor error: You've hit your session limit · resets {clock} (UTC)"


def _chat_db(tmp_path: Path, messages: list[tuple[str, int]]) -> Path:
    path = tmp_path / "chat.db"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE conversation_items "
        "(response_id TEXT, created_at INTEGER, position INTEGER, data TEXT, type INTEGER)"
    )
    connection.executemany(
        "INSERT INTO conversation_items VALUES (?,?,?,?,?)",
        [
            (
                f"resp_{index}",
                created_at,
                index,
                json.dumps({"source": "execution", "code": "RuntimeError", "message": message}),
                _ERROR_TYPE,
            )
            for index, (message, created_at) in enumerate(messages)
        ],
    )
    connection.commit()
    connection.close()
    return path


def _quota_db(tmp_path: Path, count: int = 6) -> Path:
    return _chat_db(
        tmp_path,
        [
            (QUOTA.format(clock=f"{hour}:10pm"), 1_788_000_000 + hour)
            for hour in range(1, count + 1)
        ],
    )


def test_mine_then_report_text(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ledger = tmp_path / "obs.jsonl"
    assert run(["mine", "--ledger", str(ledger), "--chat-db", str(_quota_db(tmp_path))]) == EXIT_OK
    assert "appended 6" in capsys.readouterr().out

    assert run(["report", "--ledger", str(ledger), "--now", "1788000010"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "observations 6" in out
    assert "failure classes 1" in out
    assert "established" in out
    assert "provider_quota" in out
    # The measured gap is reported, not hidden.
    assert "classifier could not name 6" in out


def test_report_json_is_machine_readable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = tmp_path / "obs.jsonl"
    run(["mine", "--ledger", str(ledger), "--chat-db", str(_quota_db(tmp_path))])
    capsys.readouterr()
    assert run(["report", "--ledger", str(ledger), "--json", "--now", "1"]) == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["observation_count"] == 6
    assert payload["classifier_unknown_count"] == 6
    entry = payload["entries"][0]
    assert entry["count"] == 6
    assert entry["confidence"] == "established"
    assert entry["surface"] == "provider_quota"
    assert entry["retry"] == "retry_after_reset"
    assert len(entry["fingerprint"]) == 64


def test_mining_twice_appends_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ledger = tmp_path / "obs.jsonl"
    database = _quota_db(tmp_path)
    run(["mine", "--ledger", str(ledger), "--chat-db", str(database)])
    capsys.readouterr()
    run(["mine", "--ledger", str(ledger), "--chat-db", str(database)])
    assert "appended 0; already present 6" in capsys.readouterr().out


def test_report_on_an_empty_ledger_is_not_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(["report", "--ledger", str(tmp_path / "absent.jsonl")]) == EXIT_OK
    assert "observations 0" in capsys.readouterr().out


def test_fail_if_established_is_opt_in(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ledger = tmp_path / "obs.jsonl"
    run(["mine", "--ledger", str(ledger), "--chat-db", str(_quota_db(tmp_path))])
    capsys.readouterr()
    assert run(["report", "--ledger", str(ledger)]) == EXIT_OK
    capsys.readouterr()
    assert run(["report", "--ledger", str(ledger), "--fail-if-established"]) == EXIT_FINDING


def test_fail_if_established_respects_pruning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A class pruned out of the report cannot fail the run: the gate
    # judges what it printed.
    ledger = tmp_path / "obs.jsonl"
    run(["mine", "--ledger", str(ledger), "--chat-db", str(_quota_db(tmp_path))])
    capsys.readouterr()
    code = run(
        [
            "report",
            "--ledger",
            str(ledger),
            "--fail-if-established",
            "--now",
            "9999999999",
            "--max-age-days",
            "1",
        ]
    )
    assert code == EXIT_OK


def test_min_count_prunes_thin_classes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ledger = tmp_path / "obs.jsonl"
    database = _chat_db(
        tmp_path,
        [
            (QUOTA.format(clock="1:10pm"), 100),
            (QUOTA.format(clock="2:10pm"), 200),
            ("inner executor error: one-off oddity", 300),
        ],
    )
    run(["mine", "--ledger", str(ledger), "--chat-db", str(database)])
    capsys.readouterr()
    run(["report", "--ledger", str(ledger), "--json", "--now", "400", "--min-count", "2"])
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["entries"]) == 1
    # The digest header still reports every observation that was mined;
    # pruning filters the listing, it does not rewrite the corpus.
    assert payload["observation_count"] == 3


def test_junit_source_is_mined_with_the_given_stamp(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report = tmp_path / "report.xml"
    report.write_text(
        '<testsuite><testcase classname="tests.x" name="test_bad">'
        '<failure message="assert 1 == 2" type="AssertionError"/></testcase></testsuite>',
        encoding="utf-8",
    )
    ledger = tmp_path / "obs.jsonl"
    assert (
        run(
            [
                "mine",
                "--ledger",
                str(ledger),
                "--junit",
                str(report),
                "--junit-at",
                "1788000000",
            ]
        )
        == EXIT_OK
    )
    capsys.readouterr()
    run(["report", "--ledger", str(ledger), "--json", "--now", "1788000001"])
    entry = json.loads(capsys.readouterr().out)["entries"][0]
    assert entry["source"] == "gate"
    assert entry["first_seen"] == 1788000000
    assert entry["origins"] == ["junit:tests.x::test_bad"]


def test_mine_with_no_records_reports_and_succeeds(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty = _chat_db(tmp_path, [])
    args = ["mine", "--ledger", str(tmp_path / "obs.jsonl"), "--chat-db", str(empty)]
    assert run(args) == EXIT_OK
    assert "no failure records" in capsys.readouterr().err


def test_unreadable_source_is_unusable_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = run(
        ["mine", "--ledger", str(tmp_path / "obs.jsonl"), "--chat-db", str(tmp_path / "absent.db")]
    )
    assert code == EXIT_UNUSABLE
    assert "unusable input" in capsys.readouterr().err


def test_malformed_junit_report_is_unusable_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # ElementTree.ParseError inherits from SyntaxError, not ValueError,
    # so it needs naming explicitly or it escapes as a traceback.
    report = tmp_path / "report.xml"
    report.write_text("<testsuite><testcase", encoding="utf-8")
    code = run(
        [
            "mine",
            "--ledger",
            str(tmp_path / "obs.jsonl"),
            "--junit",
            str(report),
            "--junit-at",
            "1",
        ]
    )
    assert code == EXIT_UNUSABLE
    assert "unusable input" in capsys.readouterr().err


def test_ledger_path_is_required(capsys: pytest.CaptureFixture[str]) -> None:
    # Never defaulted: running the miner must not be able to create
    # state inside a live runtime's data directory by accident.
    assert run(["mine", "--chat-db", "whatever.db"]) == EXIT_UNUSABLE
    assert run(["report"]) == EXIT_UNUSABLE
    capsys.readouterr()


def test_unknown_subcommand_is_unusable(capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["polish"]) == EXIT_UNUSABLE
    capsys.readouterr()


_DAY = 86400
_CHANGE = 1_788_100_000


def _split_db(tmp_path: Path) -> Path:
    """A corpus with the quota wall before a change and silence after."""
    return _chat_db(
        tmp_path,
        [
            (QUOTA.format(clock=f"{1 + hour % 12}:10pm"), _CHANGE - _DAY * 6 + hour * 3600)
            for hour in range(8)
        ],
    )


def _mined_ledger(tmp_path: Path, database: Path) -> Path:
    ledger = tmp_path / "obs.jsonl"
    run(["mine", "--ledger", str(ledger), "--chat-db", str(database)])
    return ledger


def _quota_fingerprint(ledger: Path, capsys: pytest.CaptureFixture[str]) -> str:
    run(["report", "--ledger", str(ledger), "--json", "--now", str(_CHANGE)])
    payload = json.loads(capsys.readouterr().out)
    return str(payload["entries"][0]["fingerprint"])


def test_evaluate_reports_a_resolved_target_and_exits_clean(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = _mined_ledger(tmp_path, _split_db(tmp_path))
    capsys.readouterr()
    target = _quota_fingerprint(ledger, capsys)
    code = run(
        [
            "evaluate",
            "--ledger",
            str(ledger),
            "--changed-at",
            str(_CHANGE),
            "--now",
            str(_CHANGE + _DAY * 3),
            "--target",
            target,
        ]
    )
    out = capsys.readouterr().out
    assert code == EXIT_OK
    assert "verdict PASS" in out
    assert "resolved 1" in out
    assert "8 -> 0" in out


def test_evaluate_json_carries_the_windows_and_rates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = _mined_ledger(tmp_path, _split_db(tmp_path))
    capsys.readouterr()
    target = _quota_fingerprint(ledger, capsys)
    run(
        [
            "evaluate",
            "--ledger",
            str(ledger),
            "--changed-at",
            str(_CHANGE),
            "--now",
            str(_CHANGE + _DAY * 3),
            "--target",
            target,
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["verdict"] == "PASS"
    assert payload["held_out_seconds"] == _DAY * 3
    assert payload["baseline_observations"] == 8
    assert payload["target"]["baseline_per_day"] is not None
    # No --evidence was asked for, so the payload must not carry one.
    assert "evidence_ref" not in payload


def test_evaluate_emits_the_gates_evidence_ref_on_request(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = _mined_ledger(tmp_path, _split_db(tmp_path))
    capsys.readouterr()
    target = _quota_fingerprint(ledger, capsys)
    run(
        [
            "evaluate",
            "--ledger",
            str(ledger),
            "--changed-at",
            str(_CHANGE),
            "--now",
            str(_CHANGE + _DAY * 3),
            "--target",
            target,
            "--evidence",
            "f" * 64,
            "--json",
        ]
    )
    evidence = json.loads(capsys.readouterr().out)["evidence_ref"]
    assert evidence == {
        "kind": "failure_mining",
        "split": "held-out",
        "bound_fingerprint": "f" * 64,
        "passed": True,
    }


def test_evaluate_prints_the_evidence_ref_in_text_mode_too(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = _mined_ledger(tmp_path, _split_db(tmp_path))
    capsys.readouterr()
    run(
        [
            "evaluate",
            "--ledger",
            str(ledger),
            "--changed-at",
            str(_CHANGE),
            "--now",
            str(_CHANGE + _DAY * 3),
            "--evidence",
            "abc",
        ]
    )
    assert "evidence_ref " in capsys.readouterr().out


def test_an_insufficient_verdict_exits_one_not_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # "Not proven" must not read as "fine" to a caller that only looks
    # at the exit code.
    ledger = _mined_ledger(tmp_path, _split_db(tmp_path))
    capsys.readouterr()
    code = run(
        [
            "evaluate",
            "--ledger",
            str(ledger),
            "--changed-at",
            str(_CHANGE),
            "--now",
            str(_CHANGE + 600),
        ]
    )
    assert code == EXIT_FINDING
    assert "verdict INSUFFICIENT" in capsys.readouterr().out


def test_evaluate_reports_a_regression(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    database = _chat_db(
        tmp_path,
        [
            *[
                (QUOTA.format(clock=f"{1 + hour % 12}:10pm"), _CHANGE - _DAY * 6 + hour * 3600)
                for hour in range(8)
            ],
            *[
                ("inner executor error: Timeout waiting for ACP response", _CHANGE + hour * 3600)
                for hour in range(6)
            ],
        ],
    )
    ledger = _mined_ledger(tmp_path, database)
    capsys.readouterr()
    code = run(
        [
            "evaluate",
            "--ledger",
            str(ledger),
            "--changed-at",
            str(_CHANGE),
            "--now",
            str(_CHANGE + _DAY * 3),
        ]
    )
    out = capsys.readouterr().out
    assert code == EXIT_FINDING
    assert "verdict FAIL" in out
    assert "NEW_ESTABLISHED_FAILURE" in out
    assert "REGRESSED x6 harness_protocol" in out


def test_evaluate_requires_a_change_moment(capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["evaluate", "--ledger", "x.jsonl"]) == EXIT_UNUSABLE
    capsys.readouterr()


def test_evaluate_on_an_empty_ledger_is_insufficient(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = run(
        [
            "evaluate",
            "--ledger",
            str(tmp_path / "absent.jsonl"),
            "--changed-at",
            str(_CHANGE),
            "--now",
            str(_CHANGE + _DAY * 3),
        ]
    )
    assert code == EXIT_FINDING
    assert "BASELINE_WINDOW_EMPTY" in capsys.readouterr().out


def test_rules_prints_the_grounding_for_review(capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["rules"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "normalization rules" in out
    assert "grounded failure patterns" in out
    assert "provider_session_limit" in out
    assert "session limit" in out


def test_report_warns_about_unreadable_ledger_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = tmp_path / "obs.jsonl"
    run(["mine", "--ledger", str(ledger), "--chat-db", str(_quota_db(tmp_path, 2))])
    capsys.readouterr()
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write("{corrupt\n")
    run(["report", "--ledger", str(ledger)])
    assert "1 unreadable ledger line" in capsys.readouterr().err


def test_mining_the_same_junit_report_twice_appends_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The stamp reaches the observation id, so a wall-clock default made
    # every re-read of one unchanged report look like fresh failures --
    # five runs promoted a single test failure to an established class.
    report = tmp_path / "report.xml"
    report.write_text(
        '<testsuite><testcase classname="tests.x" name="test_bad">'
        '<failure message="assert 1 == 2" type="AssertionError"/></testcase></testsuite>',
        encoding="utf-8",
    )
    ledger = tmp_path / "obs.jsonl"
    for _ in range(5):
        assert run(["mine", "--ledger", str(ledger), "--junit", str(report)]) == EXIT_OK
    assert "appended 0; already present 1" in capsys.readouterr().out

    run(["report", "--ledger", str(ledger), "--json", "--now", "1788000001"])
    entries = json.loads(capsys.readouterr().out)["entries"]
    assert [entry["count"] for entry in entries] == [1]
    assert entries[0]["confidence"] == "single"


def test_a_rewritten_junit_report_is_a_new_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # mtime is the default, not a lock: a later run that overwrites the
    # report is genuinely a second occurrence.
    report = tmp_path / "report.xml"
    body = (
        '<testsuite><testcase classname="tests.x" name="test_bad">'
        '<failure message="assert 1 == 2" type="AssertionError"/></testcase></testsuite>'
    )
    report.write_text(body, encoding="utf-8")
    ledger = tmp_path / "obs.jsonl"
    run(["mine", "--ledger", str(ledger), "--junit", str(report)])
    report.write_text(body, encoding="utf-8")
    os.utime(report, (1788000000, 1788000000))
    capsys.readouterr()
    run(["mine", "--ledger", str(ledger), "--junit", str(report)])

    assert "appended 1; already present 0" in capsys.readouterr().out
