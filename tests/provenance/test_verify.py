"""Tests for verification, including the three-way answer it must give.

The single most important assertion in this file is the negative one:
verifying a transcript against a conversation that has no ledger must NOT
return "provenanced". A verifier that answers clean when no recorder ran
converts a missing control into a passing gate — the failure mode this
whole package is shaped around.
"""

from __future__ import annotations

from omnigent.provenance.ledger import (
    ATTESTATION_KEY,
    COUNT_KEY,
    ERRORS_KEY,
    PRUNED_KEY,
    RECORDS_KEY,
    read_ledger,
)
from omnigent.provenance.records import ToolResultRecord
from omnigent.provenance.verify import (
    TranscriptItem,
    Verdict,
    candidate_digests,
    verify_item,
    verify_transcript,
)


def _state(
    *payloads: object,
    pruned: int = 0,
    errors: int = 0,
    count: int | None = None,
) -> dict[str, object]:
    """
    Build a session state whose ledger holds records for *payloads*.

    :param payloads: Observed payloads, oldest first.
    :param pruned: Value for the pruned counter.
    :param errors: Value for the recorder-error counter.
    :param count: Override for the record counter; ``None`` derives a
        consistent value.
    :returns: The session-state mapping.
    """
    records = [
        ToolResultRecord.observe(payload=payload, tool="sys_os_shell", now=index).to_state_value()
        for index, payload in enumerate(payloads)
    ]
    state: dict[str, object] = {
        ATTESTATION_KEY: {"recorder": "tests.recorder", "max_records": 10},
        RECORDS_KEY: records,
        COUNT_KEY: len(records) + pruned if count is None else count,
    }
    if pruned:
        state[PRUNED_KEY] = pruned
    if errors:
        state[ERRORS_KEY] = errors
    return state


def _item(
    output: str,
    *,
    item_id: str = "fco_1",
    call_id: str = "call_1",
    tool: str | None = "sys_os_shell",
) -> TranscriptItem:
    """
    Build a transcript item carrying *output*.

    :param output: Stored tool output.
    :param item_id: Item id.
    :param call_id: Originating call id.
    :param tool: Tool the output came from. Defaults to the one
        :func:`_state` records under, so the default item is one the
        ledger is known to cover.
    :returns: The item.
    """
    return TranscriptItem(
        item_id=item_id,
        call_id=call_id,
        output=output,
        position=0,
        tool=tool,
    )


# ── the three answers ───────────────────────────────────────────────────────


def test_a_recorded_output_verifies_as_provenanced() -> None:
    """The platform observed this exact output leaving a tool."""
    verdict = verify_item(_item("uid=0(root)"), read_ledger(_state("uid=0(root)")))

    assert verdict.verdict is Verdict.PROVENANCED
    assert verdict.ok
    assert verdict.matched is not None
    assert verdict.matched.tool == "sys_os_shell"


def test_an_output_absent_from_a_complete_ledger_is_unprovenanced() -> None:
    """The finding: this text never came out of any observed execution."""
    verdict = verify_item(_item("dig +short evil.test\n10.0.0.1"), read_ledger(_state("ls -la")))

    assert verdict.verdict is Verdict.UNPROVENANCED
    assert not verdict.ok
    assert "indistinguishable" in verdict.detail


def test_a_tool_the_ledger_never_recorded_is_not_an_accusation() -> None:
    """A whole tool missing means the path is unobserved, not invented.

    The ``TOOL_RESULT`` phase does not run on every dispatch path — a
    locally dispatched builtin on an in-process harness reaches no
    evaluation at all. Reporting those as fabricated would turn a
    coverage gap into a finding against honest work.
    """
    verdict = verify_item(
        _item("total 0\ndrwxr-xr-x", tool="sys_os_write"),
        read_ledger(_state("recorded")),
    )

    assert verdict.verdict is Verdict.UNDECIDABLE_TOOL_UNCOVERED
    assert "not observed here" in verdict.detail


def test_an_output_whose_tool_is_unknown_is_not_an_accusation() -> None:
    """No paired ``function_call`` item, so nothing can be concluded."""
    verdict = verify_item(_item("mystery output", tool=None), read_ledger(_state("recorded")))

    assert verdict.verdict is Verdict.UNDECIDABLE_TOOL_UNCOVERED
    assert "could not be determined" in verdict.detail


def test_an_identical_output_from_another_tool_does_not_launder_provenance() -> None:
    """Digest alone is not enough; the record must be for the same tool.

    Short outputs collide constantly — an empty string, an ``OK``, a
    one-line ack. Matching on digest alone let an unobserved tool's
    output be vouched for by an identical output from an observed one:
    on a real 152-result conversation that inflated 49 records into 76
    provenanced items. A false clean is the worse direction of error
    here, so the search is scoped to the tool.
    """
    verdict = verify_item(_item("OK", tool="sys_os_shell"), read_ledger(_state("OK")))
    assert verdict.verdict is Verdict.PROVENANCED

    other = verify_item(_item("OK", tool="web_fetch"), read_ledger(_state("OK")))
    assert other.verdict is Verdict.UNDECIDABLE_TOOL_UNCOVERED


def test_a_record_with_no_tool_name_still_vouches_for_a_match() -> None:
    """Unnamed executions are recorded on purpose and must stay usable.

    Excluding them would manufacture findings against outputs the
    platform really did observe — it just could not name the tool.
    """
    state = _state()
    records = state[RECORDS_KEY]
    assert isinstance(records, list)
    records.append(
        ToolResultRecord.observe(payload="unnamed output", tool=None, now=5).to_state_value(),
    )
    state[COUNT_KEY] = len(records)

    verdict = verify_item(_item("unnamed output", tool="sys_os_shell"), read_ledger(state))

    assert verdict.verdict is Verdict.PROVENANCED


def test_a_covered_tool_still_yields_a_real_finding() -> None:
    """Coverage restraint must not swallow the case it was built around."""
    verdict = verify_item(_item("forged", tool="sys_os_shell"), read_ledger(_state("recorded")))

    assert verdict.verdict is Verdict.UNPROVENANCED
    assert "holds records for 'sys_os_shell'" in verdict.detail


def test_without_a_ledger_the_answer_is_undecidable_not_clean() -> None:
    """No recorder ran, so no conclusion — never a pass.

    This is the assertion that stops the package from becoming a gate
    that is green because it is not wired.
    """
    verdict = verify_item(_item("anything at all"), read_ledger({}))

    assert verdict.verdict is Verdict.UNDECIDABLE_NO_LEDGER
    assert not verdict.ok
    assert "never attached" in verdict.detail


def test_an_inconsistent_ledger_blocks_any_unprovenanced_finding() -> None:
    """Lost records must not be reported as forgery.

    The output really is absent from the stored records, but the counter
    proves records went missing, so the honest answer is that the ledger
    cannot be used.
    """
    state = _state("recorded", count=9)

    verdict = verify_item(_item("not recorded"), read_ledger(state))

    assert verdict.verdict is Verdict.UNDECIDABLE_LEDGER_INCONSISTENT
    assert "lost or corrupted" in verdict.detail


def test_a_pruned_ledger_downgrades_a_miss_to_undecidable() -> None:
    """Once the cap dropped records, absence proves nothing."""
    state = _state("recorded", pruned=4)

    verdict = verify_item(_item("aged out long ago"), read_ledger(state))

    assert verdict.verdict is Verdict.UNDECIDABLE_PRUNED
    assert "aged" in verdict.detail


def test_pruning_does_not_stop_a_present_record_from_matching() -> None:
    """Records still in the ledger verify normally after pruning."""
    verdict = verify_item(_item("recorded"), read_ledger(_state("recorded", pruned=4)))

    assert verdict.verdict is Verdict.PROVENANCED


def test_a_recorder_outage_downgrades_a_miss_to_undecidable() -> None:
    """A broken recorder must not turn its own outage into findings.

    Every evaluation the recorder failed on left a real output with no
    record. Reporting those as fabrications would make an incident in the
    control read as misconduct by the thing it watches.
    """
    verdict = verify_item(_item("ran while the recorder was down"), read_ledger(_state(errors=2)))

    assert verdict.verdict is Verdict.UNDECIDABLE_RECORDER_ERRORS
    assert "recorder failed on 2 evaluation(s)" in verdict.detail


def test_recorder_errors_are_reported_ahead_of_pruning() -> None:
    """A broken recorder and a full cap are different things to go fix."""
    verdict = verify_item(_item("missing"), read_ledger(_state(pruned=3, errors=1)))

    assert verdict.verdict is Verdict.UNDECIDABLE_RECORDER_ERRORS


def test_a_recorder_outage_does_not_stop_a_present_record_from_matching() -> None:
    """What was recorded is still vouched for."""
    verdict = verify_item(_item("recorded"), read_ledger(_state("recorded", errors=2)))

    assert verdict.verdict is Verdict.PROVENANCED


# ── object payloads ─────────────────────────────────────────────────────────


def test_an_object_result_matches_its_reserialized_transcript_form() -> None:
    """A dict recorded live still matches the string the store kept.

    The recorder hashed canonical JSON; the transcript holds the server's
    serialization, which differs in key order and whitespace. Without the
    second candidate digest, every MCP result would read as
    unprovenanced.
    """
    ledger = read_ledger(_state({"a": 2, "b": 1}))

    verdict = verify_item(_item('{"b": 1, "a": 2}'), ledger)

    assert verdict.verdict is Verdict.PROVENANCED


def test_candidate_digests_offers_one_form_for_plain_text() -> None:
    """Non-JSON output needs no second candidate."""
    assert len(candidate_digests("plain text")) == 1


def test_candidate_digests_ignores_json_that_does_not_parse() -> None:
    """Text that merely starts with a brace is not re-canonicalized."""
    assert len(candidate_digests("{not json at all")) == 1


def test_json_scalars_are_not_treated_as_objects() -> None:
    """Only object/array-shaped output gets a JSON candidate."""
    assert len(candidate_digests('"a string"')) == 1


# ── report level ────────────────────────────────────────────────────────────


def test_the_report_summarizes_the_worst_verdict_present() -> None:
    """One unprovenanced output dominates a transcript of good ones."""
    ledger = read_ledger(_state("good-1", "good-2"))
    report = verify_transcript(
        [
            _item("good-1", item_id="fco_1"),
            _item("forged", item_id="fco_2"),
            _item("good-2", item_id="fco_3"),
        ],
        ledger,
    )

    assert report.worst_verdict is Verdict.UNPROVENANCED
    assert report.counts == {Verdict.PROVENANCED: 2, Verdict.UNPROVENANCED: 1}
    assert [entry.item.item_id for entry in report.unprovenanced] == ["fco_2"]
    assert not report.all_provenanced


def test_a_fully_provenanced_transcript_reports_clean() -> None:
    """Every output accounted for."""
    report = verify_transcript([_item("a"), _item("b")], read_ledger(_state("a", "b")))

    assert report.worst_verdict is Verdict.PROVENANCED
    assert report.all_provenanced


def test_an_empty_transcript_is_not_a_pass() -> None:
    """Nothing verified is not the same as everything verified."""
    report = verify_transcript([], read_ledger(_state("a")))

    assert report.worst_verdict is None
    assert not report.all_provenanced
