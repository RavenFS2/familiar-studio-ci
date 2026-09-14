"""Tests for the ``python -m omnigent.provenance`` exit-code contract.

The exit code is what a review gate will actually branch on, so the
mapping is pinned case by case — in particular that "undecidable" and
"nothing to verify" never come back as ``0``.
"""

from __future__ import annotations

import io
import json
import sqlite3
import uuid
from pathlib import Path

import pytest

from omnigent.db.compression import encode
from omnigent.db.db_models import uuid_to_bytes
from omnigent.provenance.__main__ import (
    EXIT_DEFECT,
    EXIT_OK,
    EXIT_UNDECIDABLE,
    EXIT_USAGE,
    main,
)
from omnigent.provenance.ledger import (
    ATTESTATION_KEY,
    COUNT_KEY,
    ERRORS_KEY,
    PRUNED_KEY,
    RECORDS_KEY,
)
from omnigent.provenance.records import ToolResultRecord

_REPLAY_CONVERSATION = uuid.uuid4().hex


def _document(
    *,
    recorded: list[str],
    transcript: list[str],
    pruned: int = 0,
    errors: int = 0,
    count: int | None = None,
    attested: bool = True,
) -> str:
    """
    Build an ``--input`` document.

    :param recorded: Payloads the ledger holds records for.
    :param transcript: Outputs present in the transcript.
    :param pruned: Pruned-record counter.
    :param errors: Recorder-failure counter.
    :param count: Override for the record counter.
    :param attested: Whether the ledger carries an attestation.
    :returns: The JSON document text.
    """
    records = [
        ToolResultRecord.observe(payload=payload, tool="sys_os_shell", now=index).to_state_value()
        for index, payload in enumerate(recorded)
    ]
    state: dict[str, object] = {
        RECORDS_KEY: records,
        COUNT_KEY: len(records) + pruned if count is None else count,
    }
    if attested:
        state[ATTESTATION_KEY] = {"recorder": "tests.recorder", "max_records": 10}
    if pruned:
        state[PRUNED_KEY] = pruned
    if errors:
        state[ERRORS_KEY] = errors
    return json.dumps(
        {
            "session_state": state,
            "items": [
                {
                    "item_id": f"fco_{index}",
                    "call_id": f"call_{index}",
                    "output": output,
                    # The tool the ledger records under, so a miss is a
                    # real finding rather than an uncovered-path report.
                    "tool": "sys_os_shell",
                }
                for index, output in enumerate(transcript)
            ],
        },
    )


def _run(document: str, tmp_path: Path, *extra: str) -> int:
    """
    Run ``verify`` against *document* written to a temp file.

    :param document: The JSON input document.
    :param tmp_path: Pytest temp directory.
    :param extra: Extra CLI flags.
    :returns: The exit code.
    """
    path = tmp_path / "input.json"
    path.write_text(document, encoding="utf-8")
    return main(["verify", "--input", str(path), *extra])


def test_a_fully_provenanced_transcript_exits_zero(tmp_path: Path) -> None:
    """Every output accounted for."""
    code = _run(_document(recorded=["a", "b"], transcript=["a", "b"]), tmp_path)

    assert code == EXIT_OK


def test_an_unprovenanced_output_exits_two(tmp_path: Path) -> None:
    """A concrete defect gets the defect code."""
    code = _run(_document(recorded=["a"], transcript=["a", "forged"]), tmp_path)

    assert code == EXIT_DEFECT


def test_an_inconsistent_ledger_exits_two(tmp_path: Path) -> None:
    """A control that was wired and stopped holding is also a defect."""
    code = _run(_document(recorded=["a"], transcript=["a"], count=9), tmp_path)

    assert code == EXIT_DEFECT


def test_a_missing_ledger_exits_three_not_zero(tmp_path: Path) -> None:
    """The central guard: unwired must not read as passing."""
    code = _run(_document(recorded=[], transcript=["a"], attested=False), tmp_path)

    assert code == EXIT_UNDECIDABLE


def test_a_pruned_miss_exits_three(tmp_path: Path) -> None:
    """Aged-out records make the answer unusable, not damning."""
    code = _run(_document(recorded=["a"], transcript=["gone"], pruned=3), tmp_path)

    assert code == EXIT_UNDECIDABLE


def test_a_recorder_outage_exits_three_not_two(tmp_path: Path) -> None:
    """An outage in the control is not misconduct by what it watches."""
    code = _run(_document(recorded=["a"], transcript=["unrecorded"], errors=1), tmp_path)

    assert code == EXIT_UNDECIDABLE


def test_the_report_names_the_recorder_error_count(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A reviewer must be able to see that the recorder was failing."""
    _run(_document(recorded=["a"], transcript=["unrecorded"], errors=2), tmp_path, "--json")
    document = json.loads(capsys.readouterr().out)

    assert document["ledger"]["errors"] == 2
    assert document["worst_verdict"] == "UNDECIDABLE_RECORDER_ERRORS"


def test_a_transcript_with_no_tool_outputs_exits_three(tmp_path: Path) -> None:
    """Nothing verified is not success."""
    code = _run(_document(recorded=["a"], transcript=[]), tmp_path)

    assert code == EXIT_UNDECIDABLE


def test_stdin_is_accepted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``--input -`` is the pipeline form."""
    document = _document(recorded=["a"], transcript=["a"])
    monkeypatch.setattr("sys.stdin", io.StringIO(document))

    assert main(["verify", "--input", "-"]) == EXIT_OK


def test_the_text_report_names_the_unprovenanced_item(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A reviewer must be able to find the offending item."""
    _run(_document(recorded=["a"], transcript=["a", "forged"]), tmp_path)
    out = capsys.readouterr().out

    assert "UNPROVENANCED item=fco_1" in out
    assert "ledger: attested by tests.recorder" in out


def test_the_text_report_says_the_ledger_is_absent(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The absent-ledger case is stated, not implied by silence."""
    _run(_document(recorded=[], transcript=["a"], attested=False), tmp_path)

    assert "ledger: ABSENT" in capsys.readouterr().out


def test_the_json_report_carries_the_ledger_and_per_item_verdicts(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--json`` is the machine-readable half."""
    _run(_document(recorded=["a"], transcript=["a", "forged"]), tmp_path, "--json")
    document = json.loads(capsys.readouterr().out)

    assert document["worst_verdict"] == "UNPROVENANCED"
    assert document["ledger"]["attested"] is True
    assert document["ledger"]["consistent"] is True
    assert document["summary"] == {"PROVENANCED": 1, "UNPROVENANCED": 1}
    assert [item["verdict"] for item in document["items"]] == [
        "PROVENANCED",
        "UNPROVENANCED",
    ]
    assert document["items"][0]["tool"] == "sys_os_shell"


# ── replay ──────────────────────────────────────────────────────────────────


def _replay_db(tmp_path: Path) -> Path:
    """
    Build a minimal database with one recorded shell call.

    :param tmp_path: Pytest temp directory.
    :returns: Path to the database.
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
    stored = uuid_to_bytes(_REPLAY_CONVERSATION)
    state = {
        ATTESTATION_KEY: {"recorder": "tests.recorder", "max_records": 10},
        RECORDS_KEY: [
            ToolResultRecord.observe(
                payload="total 0", tool="sys_os_shell", now=1
            ).to_state_value(),
        ],
        COUNT_KEY: 1,
    }
    connection.execute(
        "INSERT INTO omnigent_conversation_metadata VALUES (?, ?, ?)",
        (0, stored, encode(json.dumps(state))),
    )
    for position, item_type, payload in (
        (0, 2, {"call_id": "c1", "name": "sys_os_shell", "arguments": '{"command": "ls -la"}'}),
        (1, 3, {"call_id": "c1", "output": "total 0"}),
        (2, 2, {"call_id": "c2", "name": "web_fetch", "arguments": '{"url": "https://x"}'}),
        (3, 3, {"call_id": "c2", "output": "{}"}),
    ):
        connection.execute(
            "INSERT INTO conversation_items VALUES (?, ?, ?, ?, ?, ?)",
            (0, stored, uuid_to_bytes(uuid.uuid4().hex), position, item_type, json.dumps(payload)),
        )
    connection.commit()
    connection.close()
    return db


def test_replay_lists_the_observed_calls(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The reviewer sees the commands, not a summary of them."""
    db = _replay_db(tmp_path)

    code = main(["replay", "--db", str(db), "--conversation", _REPLAY_CONVERSATION])
    out = capsys.readouterr().out

    assert "$ ls -la" in out
    assert "PROVENANCED" in out
    # The unrecorded web_fetch is reported as an uncovered path, not a forgery.
    assert "UNDECIDABLE_TOOL_UNCOVERED" in out
    assert code == EXIT_UNDECIDABLE


def test_replay_can_filter_to_one_tool(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Reviewing 85 shell calls should not mean reading the file writes."""
    db = _replay_db(tmp_path)

    code = main(
        [
            "replay",
            "--db",
            str(db),
            "--conversation",
            _REPLAY_CONVERSATION,
            "--tool",
            "sys_os_shell",
        ],
    )
    out = capsys.readouterr().out

    assert "sys_os_shell" in out
    assert "web_fetch" not in out
    assert code == EXIT_OK


def test_replay_json_carries_the_arguments(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The machine-readable manifest."""
    db = _replay_db(tmp_path)

    main(["replay", "--db", str(db), "--conversation", _REPLAY_CONVERSATION, "--json"])
    records = json.loads(capsys.readouterr().out)

    assert [record["tool"] for record in records] == ["sys_os_shell", "web_fetch"]
    assert records[0]["arguments"] == {"command": "ls -la"}


def test_replay_script_is_guarded_and_annotated(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A stray ``| sh`` must be inert, and each command carries its digest."""
    db = _replay_db(tmp_path)

    main(["replay", "--db", str(db), "--conversation", _REPLAY_CONVERSATION, "--script"])
    script = capsys.readouterr().out

    assert "OMNIGENT_PROVENANCE_REPLAY" in script
    assert "exit 2" in script
    assert "ls -la" in script
    assert "# [3] not reproducible here: web_fetch" in script


def test_replay_on_an_unknown_conversation_warns_and_reports_nothing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A wrong id must not read as a clean, empty session."""
    db = _replay_db(tmp_path)

    code = main(["replay", "--db", str(db), "--conversation", uuid.uuid4().hex])
    captured = capsys.readouterr()

    assert "no metadata row" in captured.err
    assert "no tool uses" in captured.out
    assert code == EXIT_UNDECIDABLE


def test_replay_reports_a_missing_database_as_a_usage_error(tmp_path: Path) -> None:
    """I/O failure is reported, not crashed on."""
    code = main(
        [
            "replay",
            "--db",
            str(tmp_path / "absent.db"),
            "--conversation",
            _REPLAY_CONVERSATION,
        ],
    )

    assert code == EXIT_USAGE


# ── usage errors ────────────────────────────────────────────────────────────


def test_combining_input_with_db_is_a_usage_error() -> None:
    """The two input routes are exclusive."""
    code = main(["verify", "--input", "-", "--db", "x.db"])

    assert code == EXIT_USAGE


def test_omitting_both_routes_is_a_usage_error() -> None:
    """Neither route given."""
    assert main(["verify"]) == EXIT_USAGE


def test_a_db_without_a_conversation_is_a_usage_error() -> None:
    """Half a route is not a route."""
    assert main(["verify", "--db", "x.db"]) == EXIT_USAGE


def test_a_malformed_input_document_is_a_usage_error(tmp_path: Path) -> None:
    """Bad JSON is reported, not treated as an empty conversation."""
    path = tmp_path / "input.json"
    path.write_text("{not json", encoding="utf-8")

    assert main(["verify", "--input", str(path)]) == EXIT_USAGE


@pytest.mark.parametrize(
    "document",
    [
        '["not an object"]',
        '{"session_state": "not an object"}',
        '{"items": "not a list"}',
        '{"items": ["not an object"]}',
        '{"items": [{"output": 42}]}',
    ],
)
def test_structurally_invalid_documents_are_usage_errors(
    document: str,
    tmp_path: Path,
) -> None:
    """Each rejected shape would otherwise verify as an empty pass."""
    path = tmp_path / "input.json"
    path.write_text(document, encoding="utf-8")

    assert main(["verify", "--input", str(path)]) == EXIT_USAGE


def test_a_missing_database_is_a_usage_error(tmp_path: Path) -> None:
    """The db route reports I/O failure rather than crashing."""
    code = main(
        [
            "verify",
            "--db",
            str(tmp_path / "absent.db"),
            "--conversation",
            uuid.uuid4().hex,
        ],
    )

    assert code == EXIT_USAGE
