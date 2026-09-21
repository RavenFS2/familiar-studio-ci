"""Tests for the council roster membership kernel."""

from __future__ import annotations

from omnigent.orchestration.council_roster import (
    ALLOWED,
    CALLER_NOT_SEAT,
    CHAIR_PEER_FORBIDDEN,
    COUNCIL_ID_MISMATCH,
    COUNCIL_ID_MISSING,
    COUNCIL_STILL_BLIND,
    DENIED,
    LABEL_CHAIR,
    LABEL_COUNCIL_ID,
    LABEL_SEAT,
    LABEL_STAGE,
    MALFORMED_ADVANCE_INPUT,
    MALFORMED_ROSTER_INPUT,
    SEAT_ABSENT_AT_QUORUM,
    STAGE_BLIND,
    STAGE_DEBATE,
    STAGE_DECISION,
    STAGE_NOT_DEBATE,
    STAGE_REOPENED,
    STAGE_SKIPPED,
    TARGET_NOT_SEAT,
    UNKNOWN_STAGE,
    evaluate_peer_membership,
    evaluate_stage_advance,
)


def _labels(**overrides: object) -> dict[str, str]:
    base = {
        LABEL_SEAT: "true",
        LABEL_COUNCIL_ID: "council-1",
        LABEL_STAGE: STAGE_DEBATE,
    }
    base.update(overrides)  # type: ignore[arg-type]
    return {k: v for k, v in base.items() if v is not None}


class TestMembership:
    def test_two_seats_same_council_in_debate_allowed(self) -> None:
        decision = evaluate_peer_membership(_labels(), _labels())
        assert decision.outcome == ALLOWED
        assert decision.reason_codes == ()

    def test_caller_without_seat_label_denied(self) -> None:
        decision = evaluate_peer_membership(_labels(**{LABEL_SEAT: None}), _labels())
        assert decision.outcome == DENIED
        assert decision.reason_codes == (CALLER_NOT_SEAT,)

    def test_caller_with_false_seat_label_denied(self) -> None:
        decision = evaluate_peer_membership(_labels(**{LABEL_SEAT: "false"}), _labels())
        assert decision.reason_codes == (CALLER_NOT_SEAT,)

    def test_target_without_seat_label_denied(self) -> None:
        """A worker in the same tree is not a seat — the escalation the
        live council flagged."""
        decision = evaluate_peer_membership(
            _labels(), {LABEL_COUNCIL_ID: "council-1", LABEL_STAGE: STAGE_DEBATE}
        )
        assert decision.outcome == DENIED
        assert decision.reason_codes == (TARGET_NOT_SEAT,)

    def test_council_id_mismatch_denied(self) -> None:
        decision = evaluate_peer_membership(_labels(), _labels(**{LABEL_COUNCIL_ID: "council-2"}))
        assert decision.reason_codes == (COUNCIL_ID_MISMATCH,)

    def test_padded_council_id_never_matches(self) -> None:
        """A padded real id must not be coerced into matching the
        clean one - non-canonical reserved values are malformed."""
        decision = evaluate_peer_membership(
            _labels(), _labels(**{LABEL_COUNCIL_ID: " council-1 "})
        )
        assert decision.outcome == DENIED
        assert decision.reason_codes == (MALFORMED_ROSTER_INPUT,)

    def test_missing_council_id_denied(self) -> None:
        decision = evaluate_peer_membership(_labels(**{LABEL_COUNCIL_ID: None}), _labels())
        assert decision.reason_codes == (COUNCIL_ID_MISSING,)

    def test_whitespace_council_id_is_missing(self) -> None:
        decision = evaluate_peer_membership(
            _labels(**{LABEL_COUNCIL_ID: "  "}), _labels(**{LABEL_COUNCIL_ID: "  "})
        )
        assert decision.outcome == DENIED
        assert COUNCIL_ID_MISSING in decision.reason_codes
        assert COUNCIL_ID_MISMATCH not in decision.reason_codes


class TestChairExclusion:
    def test_chair_as_target_denied(self) -> None:
        """The chair is not a legal peer target (chair decision v2)."""
        decision = evaluate_peer_membership(_labels(), _labels(**{LABEL_CHAIR: "true"}))
        assert decision.outcome == DENIED
        assert decision.reason_codes == (CHAIR_PEER_FORBIDDEN,)

    def test_chair_as_caller_denied(self) -> None:
        """Chair-originated peer sends are topology-forbidden; the chair
        drives children through sys_session_send."""
        decision = evaluate_peer_membership(_labels(**{LABEL_CHAIR: "true"}), _labels())
        assert decision.reason_codes == (CHAIR_PEER_FORBIDDEN,)


class TestStageGate:
    def test_blind_stage_denies_peer_send(self) -> None:
        """No peer messaging while the blind round runs."""
        decision = evaluate_peer_membership(
            _labels(**{LABEL_STAGE: STAGE_BLIND}),
            _labels(**{LABEL_STAGE: STAGE_BLIND}),
        )
        assert decision.outcome == DENIED
        assert decision.reason_codes == (STAGE_NOT_DEBATE,)

    def test_missing_stage_denies(self) -> None:
        decision = evaluate_peer_membership(
            _labels(**{LABEL_STAGE: None}), _labels(**{LABEL_STAGE: None})
        )
        assert decision.reason_codes == (STAGE_NOT_DEBATE,)

    def test_caller_stage_alone_is_not_enough(self) -> None:
        """Both ends must be in the debate stage — a stale seat cannot
        be messaged mid-transition."""
        decision = evaluate_peer_membership(_labels(), _labels(**{LABEL_STAGE: STAGE_BLIND}))
        assert decision.reason_codes == (STAGE_NOT_DEBATE,)

    def test_decision_stage_denies(self) -> None:
        decision = evaluate_peer_membership(
            _labels(**{LABEL_STAGE: STAGE_DECISION}),
            _labels(**{LABEL_STAGE: STAGE_DECISION}),
        )
        assert decision.reason_codes == (STAGE_NOT_DEBATE,)

    def test_one_sided_missing_stage_denies(self) -> None:
        decision = evaluate_peer_membership(_labels(**{LABEL_STAGE: None}), _labels())
        assert decision.reason_codes == (STAGE_NOT_DEBATE,)


class TestStrictness:
    def test_unknown_seat_value_is_malformed(self) -> None:
        """`seat: yes` is neither true nor false — malformed, not open."""
        decision = evaluate_peer_membership(_labels(**{LABEL_SEAT: "yes"}), _labels())
        assert decision.outcome == DENIED
        assert decision.reason_codes == (MALFORMED_ROSTER_INPUT,)

    def test_unknown_chair_value_is_malformed(self) -> None:
        decision = evaluate_peer_membership(_labels(), _labels(**{LABEL_CHAIR: "maybe"}))
        assert decision.reason_codes == (MALFORMED_ROSTER_INPUT,)

    def test_unknown_stage_value_is_malformed(self) -> None:
        decision = evaluate_peer_membership(_labels(**{LABEL_STAGE: "afterparty"}), _labels())
        assert decision.reason_codes == (MALFORMED_ROSTER_INPUT,)

    def test_non_string_label_value_is_malformed(self) -> None:
        labels = _labels()
        labels[LABEL_SEAT] = True  # type: ignore[assignment]
        decision = evaluate_peer_membership(labels, _labels())
        assert decision.reason_codes == (MALFORMED_ROSTER_INPUT,)

    def test_malformed_input_fails_closed(self) -> None:
        decision = evaluate_peer_membership(None, None)  # type: ignore[arg-type]
        assert decision.outcome == DENIED
        assert decision.reason_codes == (MALFORMED_ROSTER_INPUT,)

    def test_extra_unrelated_labels_are_ignored(self) -> None:
        caller = _labels()
        caller["omnigent.something.else"] = "whatever"
        decision = evaluate_peer_membership(caller, _labels())
        assert decision.outcome == ALLOWED


class TestDeterminism:
    def test_equal_inputs_equal_decisions(self) -> None:
        assert evaluate_peer_membership(_labels(), _labels()) == evaluate_peer_membership(
            _labels(), _labels()
        )

    def test_reason_codes_in_canonical_order(self) -> None:
        caller = {LABEL_STAGE: STAGE_BLIND}
        target = {LABEL_CHAIR: "true", LABEL_COUNCIL_ID: "council-2"}
        decision = evaluate_peer_membership(caller, target)
        assert decision.reason_codes == (
            CALLER_NOT_SEAT,
            TARGET_NOT_SEAT,
            CHAIR_PEER_FORBIDDEN,
            COUNCIL_ID_MISSING,
            STAGE_NOT_DEBATE,
        )

    def test_reason_codes_order_includes_mismatch(self) -> None:
        caller = {LABEL_COUNCIL_ID: "council-a", LABEL_STAGE: STAGE_BLIND}
        target = {LABEL_CHAIR: "true", LABEL_COUNCIL_ID: "council-b"}
        decision = evaluate_peer_membership(caller, target)
        assert decision.reason_codes == (
            CALLER_NOT_SEAT,
            TARGET_NOT_SEAT,
            CHAIR_PEER_FORBIDDEN,
            COUNCIL_ID_MISMATCH,
            STAGE_NOT_DEBATE,
        )


# ── Stage advance ────────────────────────────────────────────────


def _at(stage: str) -> dict[str, str]:
    """One seat's labels, sitting in *stage*."""
    return {LABEL_SEAT: "true", LABEL_COUNCIL_ID: "c-1", LABEL_STAGE: stage}


class TestStageAdvance:
    def test_the_blind_round_opens_into_debate(self) -> None:
        decision = evaluate_stage_advance(STAGE_DEBATE, [_at(STAGE_BLIND)])
        assert decision.outcome == ALLOWED
        assert decision.reason_codes == ()

    def test_debate_closes_into_a_decision(self) -> None:
        decision = evaluate_stage_advance(STAGE_DECISION, [_at(STAGE_DEBATE)], [_at(STAGE_DEBATE)])
        assert decision.outcome == ALLOWED

    def test_blind_cannot_jump_to_a_decision(self) -> None:
        """A decision declared before any debate happened."""
        decision = evaluate_stage_advance(STAGE_DECISION, [_at(STAGE_BLIND)], [_at(STAGE_BLIND)])
        assert decision.outcome == DENIED
        assert STAGE_SKIPPED in decision.reason_codes

    def test_a_seat_still_blind_blocks_the_whole_decision(self) -> None:
        decision = evaluate_stage_advance(
            STAGE_DECISION, [_at(STAGE_DEBATE)], [_at(STAGE_DEBATE), _at(STAGE_BLIND)]
        )
        assert decision.outcome == DENIED
        assert decision.reason_codes == (COUNCIL_STILL_BLIND,)

    def test_a_recorded_decision_is_final(self) -> None:
        for stage in (STAGE_BLIND, STAGE_DEBATE):
            decision = evaluate_stage_advance(stage, [_at(STAGE_DECISION)])
            assert decision.outcome == DENIED
            assert STAGE_REOPENED in decision.reason_codes

    def test_restaging_the_same_stage_is_allowed(self) -> None:
        """A second debate round restages the seats it already holds."""
        assert evaluate_stage_advance(STAGE_DEBATE, [_at(STAGE_DEBATE)]).outcome == ALLOWED

    def test_an_absent_seat_at_quorum_degrades_the_decision(self) -> None:
        """Two of three seats debated; the third never left blind and is declared absent."""
        decision = evaluate_stage_advance(
            STAGE_DECISION,
            [_at(STAGE_DEBATE)],
            [_at(STAGE_DEBATE), _at(STAGE_DEBATE), _at(STAGE_BLIND)],
            absent_labels=[_at(STAGE_BLIND)],
        )
        assert decision.outcome == ALLOWED
        assert decision.reason_codes == (SEAT_ABSENT_AT_QUORUM,)

    def test_an_absent_seat_below_quorum_still_blocks(self) -> None:
        decision = evaluate_stage_advance(
            STAGE_DECISION,
            [_at(STAGE_DEBATE)],
            [_at(STAGE_DEBATE), _at(STAGE_BLIND)],
            absent_labels=[_at(STAGE_BLIND)],
        )
        assert decision.outcome == DENIED
        assert decision.reason_codes == (COUNCIL_STILL_BLIND,)

    def test_an_excuse_must_match_a_seat_still_blind(self) -> None:
        decision = evaluate_stage_advance(
            STAGE_DECISION,
            [_at(STAGE_DEBATE)],
            [_at(STAGE_DEBATE), _at(STAGE_DEBATE), _at(STAGE_BLIND)],
            absent_labels=[_at(STAGE_DEBATE)],
        )
        assert decision.outcome == DENIED
        assert decision.reason_codes == (COUNCIL_STILL_BLIND,)

    def test_a_malformed_excuse_fails_closed(self) -> None:
        decision = evaluate_stage_advance(
            STAGE_DECISION,
            [_at(STAGE_DEBATE)],
            [_at(STAGE_DEBATE), _at(STAGE_DEBATE), _at(STAGE_BLIND)],
            absent_labels=[{LABEL_STAGE: "asleep"}],
        )
        assert decision.outcome == DENIED
        assert decision.reason_codes == (MALFORMED_ADVANCE_INPUT,)

    def test_an_expanded_council_may_re_run_the_blind_round(self) -> None:
        assert evaluate_stage_advance(STAGE_BLIND, [_at(STAGE_DEBATE)]).outcome == ALLOWED

    def test_one_illegal_seat_denies_the_batch(self) -> None:
        decision = evaluate_stage_advance(
            STAGE_DECISION,
            [_at(STAGE_DEBATE), _at(STAGE_BLIND)],
            [_at(STAGE_DEBATE), _at(STAGE_BLIND)],
        )
        assert decision.outcome == DENIED
        assert STAGE_SKIPPED in decision.reason_codes

    def test_an_unknown_requested_stage_is_reported_alone(self) -> None:
        decision = evaluate_stage_advance("afterparty", [_at(STAGE_DEBATE)])
        assert decision.reason_codes == (UNKNOWN_STAGE,)

    def test_an_unstaged_seat_is_not_guessed_open(self) -> None:
        decision = evaluate_stage_advance(STAGE_DEBATE, [{LABEL_SEAT: "true"}])
        assert decision.outcome == DENIED
        assert decision.reason_codes == (UNKNOWN_STAGE,)

    def test_a_decision_without_the_roster_is_malformed(self) -> None:
        """The roster is the proof; absent proof is not a pass."""
        decision = evaluate_stage_advance(STAGE_DECISION, [_at(STAGE_DEBATE)])
        assert decision.reason_codes == (MALFORMED_ADVANCE_INPUT,)

    def test_no_targets_is_malformed(self) -> None:
        assert evaluate_stage_advance(STAGE_DEBATE, []).reason_codes == (MALFORMED_ADVANCE_INPUT,)

    def test_a_malformed_stage_label_fails_closed(self) -> None:
        decision = evaluate_stage_advance(STAGE_DEBATE, [{LABEL_STAGE: "afterparty"}])
        assert decision.outcome == DENIED
        assert decision.reason_codes == (MALFORMED_ADVANCE_INPUT,)
