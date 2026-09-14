"""Tests for the project startup protocol state machine."""

from __future__ import annotations

from omnigent.orchestration.startup_protocol import (
    ADVANCED,
    INVALID,
    PROTOCOL_ARCHIVED,
    STATE_ARCHIVE,
    STATE_ASSESS,
    STATE_BLUEPRINT,
    STATE_BLUEPRINT_PREVIEW,
    STATE_BOOTSTRAP_DRAFT,
    STATE_BOOTSTRAP_PREVIEW,
    STATE_BOOTSTRAP_PROVISION,
    STATE_DEBATE,
    STATE_FINGERPRINT,
    STATE_RUN,
    STATE_WORKER_PROVISION,
    TRANSITION_EVIDENCE_REQUIRED,
    TRANSITION_NOT_ALLOWED,
    UNKNOWN_PROTOCOL_STATE,
    USER_GATE_REQUIRED,
    StartupProtocolRecord,
    advance,
    new_protocol,
)

_EVIDENCE = "sha256:" + "e" * 64

_HAPPY_PATH: tuple[tuple[str, dict[str, object]], ...] = (
    (STATE_BOOTSTRAP_DRAFT, {}),
    (STATE_BOOTSTRAP_PREVIEW, {"evidence": _EVIDENCE}),
    (STATE_BOOTSTRAP_PROVISION, {"user_gate": True}),
    (STATE_ASSESS, {}),
    (STATE_DEBATE, {"evidence": _EVIDENCE}),
    (STATE_BLUEPRINT, {"evidence": _EVIDENCE}),
    (STATE_BLUEPRINT_PREVIEW, {"evidence": _EVIDENCE}),
    (STATE_WORKER_PROVISION, {"user_gate": True}),
    (STATE_RUN, {}),
    (STATE_ARCHIVE, {}),
)


def _advance_through(
    record: StartupProtocolRecord,
    steps: tuple[tuple[str, dict[str, object]], ...],
) -> StartupProtocolRecord:
    for to_state, kwargs in steps:
        decision = advance(record, to_state, **kwargs)  # type: ignore[arg-type]
        assert decision.outcome == ADVANCED, (to_state, decision.reason_codes)
        assert decision.record is not None
        record = decision.record
    return record


class TestHappyPath:
    def test_new_protocol_starts_at_fingerprint(self) -> None:
        record = new_protocol("proto-1")
        assert record.protocol_id == "proto-1"
        assert record.state == STATE_FINGERPRINT
        assert record.history == ()

    def test_full_walk_to_archive(self) -> None:
        record = _advance_through(new_protocol("proto-1"), _HAPPY_PATH)
        assert record.state == STATE_ARCHIVE
        assert len(record.history) == len(_HAPPY_PATH)

    def test_history_records_transitions_in_order(self) -> None:
        record = _advance_through(new_protocol("proto-1"), _HAPPY_PATH[:2])
        assert [entry.to_state for entry in record.history] == [
            STATE_BOOTSTRAP_DRAFT,
            STATE_BOOTSTRAP_PREVIEW,
        ]
        assert record.history[1].evidence == _EVIDENCE

    def test_advance_does_not_mutate_input_record(self) -> None:
        record = new_protocol("proto-1")
        advance(record, STATE_BOOTSTRAP_DRAFT)
        assert record.state == STATE_FINGERPRINT
        assert record.history == ()


class TestLoops:
    def test_debate_can_loop_back_for_expansion(self) -> None:
        record = _advance_through(new_protocol("p"), _HAPPY_PATH[:5])
        decision = advance(record, STATE_BOOTSTRAP_DRAFT)
        assert decision.outcome == ADVANCED

    def test_run_can_replan_to_blueprint(self) -> None:
        record = _advance_through(new_protocol("p"), _HAPPY_PATH[:9])
        assert record.state == STATE_RUN
        decision = advance(record, STATE_BLUEPRINT, evidence=_EVIDENCE)
        assert decision.outcome == ADVANCED

    def test_preview_can_loop_back_to_draft(self) -> None:
        record = _advance_through(new_protocol("p"), _HAPPY_PATH[:2])
        decision = advance(record, STATE_BOOTSTRAP_DRAFT)
        assert decision.outcome == ADVANCED


class TestFailClosed:
    def test_skipping_states_is_rejected(self) -> None:
        decision = advance(new_protocol("p"), STATE_RUN)
        assert decision.outcome == INVALID
        assert TRANSITION_NOT_ALLOWED in decision.reason_codes
        assert decision.record is None

    def test_provision_requires_user_gate(self) -> None:
        record = _advance_through(new_protocol("p"), _HAPPY_PATH[:2])
        decision = advance(record, STATE_BOOTSTRAP_PROVISION)
        assert decision.outcome == INVALID
        assert USER_GATE_REQUIRED in decision.reason_codes

    def test_worker_provision_requires_user_gate(self) -> None:
        record = _advance_through(new_protocol("p"), _HAPPY_PATH[:7])
        decision = advance(record, STATE_WORKER_PROVISION)
        assert USER_GATE_REQUIRED in decision.reason_codes

    def test_evidence_required_for_debate_entry(self) -> None:
        record = _advance_through(new_protocol("p"), _HAPPY_PATH[:4])
        decision = advance(record, STATE_DEBATE)
        assert TRANSITION_EVIDENCE_REQUIRED in decision.reason_codes

    def test_evidence_required_for_blueprint_after_debate(self) -> None:
        record = _advance_through(new_protocol("p"), _HAPPY_PATH[:5])
        decision = advance(record, STATE_BLUEPRINT)
        assert TRANSITION_EVIDENCE_REQUIRED in decision.reason_codes

    def test_archive_is_terminal(self) -> None:
        record = _advance_through(new_protocol("p"), _HAPPY_PATH)
        decision = advance(record, STATE_RUN)
        assert decision.outcome == INVALID
        assert PROTOCOL_ARCHIVED in decision.reason_codes

    def test_unknown_target_state_rejected(self) -> None:
        decision = advance(new_protocol("p"), "warp")
        assert UNKNOWN_PROTOCOL_STATE in decision.reason_codes

    def test_unknown_current_state_rejected(self) -> None:
        broken = StartupProtocolRecord(protocol_id="p", state="warp", history=())
        decision = advance(broken, STATE_BOOTSTRAP_DRAFT)
        assert UNKNOWN_PROTOCOL_STATE in decision.reason_codes

    def test_malformed_record_fails_closed(self) -> None:
        decision = advance(None, STATE_BOOTSTRAP_DRAFT)  # type: ignore[arg-type]
        assert decision.outcome == INVALID

    def test_truthy_non_bool_user_gate_is_malformed(self) -> None:
        """`user_gate=1` must not pass a user gate."""
        record = _advance_through(new_protocol("p"), _HAPPY_PATH[:2])
        decision = advance(
            record,
            STATE_BOOTSTRAP_PROVISION,
            user_gate=1,  # type: ignore[arg-type]
        )
        assert decision.outcome == INVALID
        assert decision.record is None
