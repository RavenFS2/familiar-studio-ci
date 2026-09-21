"""Tests for council composition and debate evaluation."""

from __future__ import annotations

from omnigent.orchestration.council import (
    BLIND_PROPOSAL_NOT_ROUND_ONE,
    BLIND_PROPOSAL_REFERENCES_PEER,
    BLIND_ROUND_INCOMPLETE,
    CHAIR_NOT_A_SEAT,
    COMPOSITION_INVALID,
    COUNCIL_TOO_SMALL,
    DEBATE_ROUND_INCOMPLETE,
    DECISION_ADOPTS_NOTHING,
    DECISION_ADOPTS_UNKNOWN_PROPOSAL,
    DECISION_NOT_BY_CHAIR,
    DEGRADED,
    DISSENT_ERASED,
    DISSENT_FROM_UNKNOWN_SEAT,
    DIVERSITY_UNAVAILABLE,
    DUPLICATE_PROPOSAL_ID,
    DUPLICATE_REBUTTAL_ID,
    DUPLICATE_SEAT_ID,
    INSUFFICIENT_ARCHITECTS,
    INSUFFICIENT_LEADS,
    INVALID,
    MULTIPLE_PROPOSALS_FROM_SEAT,
    PROPOSAL_FROM_UNKNOWN_SEAT,
    REBUTTAL_FROM_UNKNOWN_SEAT,
    REBUTTAL_NO_REFERENCES,
    REBUTTAL_ROUND_INVALID,
    REBUTTAL_STANCE_UNKNOWN,
    REBUTTAL_UNKNOWN_REFERENCE,
    SEAT_ABSENT_AT_QUORUM,
    SEAT_ARCHITECT,
    SEAT_FAMILY_MISSING,
    SEAT_IDENTITY_MISSING,
    SEAT_LEAD,
    SINGLE_FAMILY_MONOPOLY,
    STANCE_AGREE,
    STANCE_OBJECT,
    UNKNOWN_SEAT_ROLE,
    UNRESOLVED_CROSS_FAMILY_DISSENT,
    VALID,
    CouncilComposition,
    CouncilDecisionRecord,
    CouncilProposal,
    CouncilRebuttal,
    CouncilSeat,
    DissentRecord,
    evaluate_council_debate,
    validate_council_composition,
)

_DIGEST = "d" * 64


def _seat(seat_id: str, role: str = SEAT_LEAD, family: str = "openai") -> CouncilSeat:
    return CouncilSeat(
        seat_id=seat_id,
        role=role,
        provider_family=family,
        agent_identity=f"agent-{seat_id}",
    )


def _composition(**overrides: object) -> CouncilComposition:
    base: dict[str, object] = {
        "seats": (
            _seat("lead-1", SEAT_LEAD, "openai"),
            _seat("arch-1", SEAT_ARCHITECT, "anthropic"),
        ),
        "chair_seat_id": "lead-1",
        "available_strong_families": ("openai", "anthropic"),
    }
    base.update(overrides)
    return CouncilComposition(**base)  # type: ignore[arg-type]


def _proposal(proposal_id: str, seat_id: str, **overrides: object) -> CouncilProposal:
    base: dict[str, object] = {
        "proposal_id": proposal_id,
        "seat_id": seat_id,
        "round_index": 1,
        "content_digest": _DIGEST,
        "declared_inputs": (),
    }
    base.update(overrides)
    return CouncilProposal(**base)  # type: ignore[arg-type]


def _rebuttal(rebuttal_id: str, seat_id: str, **overrides: object) -> CouncilRebuttal:
    base: dict[str, object] = {
        "rebuttal_id": rebuttal_id,
        "seat_id": seat_id,
        "round_index": 2,
        "references": ("p-lead-1",),
        "stance": STANCE_AGREE,
        "content_digest": _DIGEST,
    }
    base.update(overrides)
    return CouncilRebuttal(**base)  # type: ignore[arg-type]


def _decision(**overrides: object) -> CouncilDecisionRecord:
    base: dict[str, object] = {
        "decision_id": "dec-1",
        "chair_seat_id": "lead-1",
        "adopted_proposal_ids": ("p-lead-1",),
        "rationale_digest": _DIGEST,
        "dissents": (),
        "escalate_to_user": False,
        "expansion_requested": False,
    }
    base.update(overrides)
    return CouncilDecisionRecord(**base)  # type: ignore[arg-type]


def _valid_debate() -> tuple[
    CouncilComposition,
    tuple[CouncilProposal, ...],
    tuple[CouncilRebuttal, ...],
    CouncilDecisionRecord,
]:
    composition = _composition()
    proposals = (
        _proposal("p-lead-1", "lead-1"),
        _proposal("p-arch-1", "arch-1"),
    )
    rebuttals = (_rebuttal("r-1", "arch-1", references=("p-lead-1",), stance=STANCE_AGREE),)
    return composition, proposals, rebuttals, _decision()


class TestComposition:
    def test_two_family_core_is_valid(self) -> None:
        decision = validate_council_composition(_composition())
        assert decision.outcome == VALID
        assert decision.reason_codes == ()

    def test_council_of_one_is_too_small(self) -> None:
        decision = validate_council_composition(_composition(seats=(_seat("lead-1"),)))
        assert decision.outcome == INVALID
        assert COUNCIL_TOO_SMALL in decision.reason_codes

    def test_duplicate_seat_id_rejected(self) -> None:
        decision = validate_council_composition(
            _composition(seats=(_seat("s"), _seat("s", SEAT_ARCHITECT, "anthropic")))
        )
        assert DUPLICATE_SEAT_ID in decision.reason_codes

    def test_unknown_role_rejected(self) -> None:
        decision = validate_council_composition(
            _composition(seats=(_seat("lead-1"), _seat("x", "emperor", "anthropic")))
        )
        assert UNKNOWN_SEAT_ROLE in decision.reason_codes

    def test_missing_identity_rejected(self) -> None:
        bad = CouncilSeat(
            seat_id="arch-1",
            role=SEAT_ARCHITECT,
            provider_family="anthropic",
            agent_identity="",
        )
        decision = validate_council_composition(_composition(seats=(_seat("lead-1"), bad)))
        assert SEAT_IDENTITY_MISSING in decision.reason_codes

    def test_missing_family_rejected(self) -> None:
        bad = CouncilSeat(
            seat_id="arch-1",
            role=SEAT_ARCHITECT,
            provider_family="",
            agent_identity="agent-arch-1",
        )
        decision = validate_council_composition(_composition(seats=(_seat("lead-1"), bad)))
        assert SEAT_FAMILY_MISSING in decision.reason_codes

    def test_chair_must_be_a_seat(self) -> None:
        decision = validate_council_composition(_composition(chair_seat_id="ghost"))
        assert CHAIR_NOT_A_SEAT in decision.reason_codes

    def test_required_leads_enforced(self) -> None:
        decision = validate_council_composition(
            _composition(), required_leads=2, required_architects=2
        )
        assert INSUFFICIENT_LEADS in decision.reason_codes
        assert INSUFFICIENT_ARCHITECTS in decision.reason_codes

    def test_single_family_monopoly_when_diversity_available(self) -> None:
        decision = validate_council_composition(
            _composition(
                seats=(
                    _seat("lead-1", SEAT_LEAD, "openai"),
                    _seat("arch-1", SEAT_ARCHITECT, "openai"),
                )
            )
        )
        assert decision.outcome == INVALID
        assert SINGLE_FAMILY_MONOPOLY in decision.reason_codes

    def test_single_available_family_degrades_instead_of_failing(self) -> None:
        decision = validate_council_composition(
            _composition(
                seats=(
                    _seat("lead-1", SEAT_LEAD, "openai"),
                    _seat("arch-1", SEAT_ARCHITECT, "openai"),
                ),
                available_strong_families=("openai",),
            )
        )
        assert decision.outcome == DEGRADED
        assert DIVERSITY_UNAVAILABLE in decision.reason_codes

    def test_malformed_input_fails_closed(self) -> None:
        decision = validate_council_composition(None)  # type: ignore[arg-type]
        assert decision.outcome == INVALID


class TestDebate:
    def test_valid_debate_passes(self) -> None:
        decision = evaluate_council_debate(*_valid_debate())
        assert decision.outcome == VALID
        assert decision.reason_codes == ()

    def test_invalid_composition_blocks_debate(self) -> None:
        _composition_unused, proposals, rebuttals, record = _valid_debate()
        broken = _composition(chair_seat_id="ghost")
        decision = evaluate_council_debate(broken, proposals, rebuttals, record)
        assert decision.outcome == INVALID
        assert COMPOSITION_INVALID in decision.reason_codes

    def test_every_seat_must_submit_blind_proposal(self) -> None:
        composition, proposals, rebuttals, record = _valid_debate()
        decision = evaluate_council_debate(composition, proposals[:1], rebuttals, record)
        assert BLIND_ROUND_INCOMPLETE in decision.reason_codes

    def test_blind_proposal_must_be_round_one(self) -> None:
        composition, proposals, rebuttals, record = _valid_debate()
        late = (_proposal("p-lead-1", "lead-1", round_index=2), proposals[1])
        decision = evaluate_council_debate(composition, late, rebuttals, record)
        assert BLIND_PROPOSAL_NOT_ROUND_ONE in decision.reason_codes

    def test_blind_proposal_must_not_reference_peers(self) -> None:
        composition, proposals, rebuttals, record = _valid_debate()
        tainted = (
            _proposal("p-lead-1", "lead-1", declared_inputs=("p-arch-1",)),
            proposals[1],
        )
        decision = evaluate_council_debate(composition, tainted, rebuttals, record)
        assert BLIND_PROPOSAL_REFERENCES_PEER in decision.reason_codes

    def test_proposal_from_unknown_seat_rejected(self) -> None:
        composition, proposals, rebuttals, record = _valid_debate()
        decision = evaluate_council_debate(
            composition, (*proposals, _proposal("p-x", "ghost")), rebuttals, record
        )
        assert PROPOSAL_FROM_UNKNOWN_SEAT in decision.reason_codes

    def test_duplicate_proposal_id_rejected(self) -> None:
        composition, proposals, rebuttals, record = _valid_debate()
        decision = evaluate_council_debate(
            composition,
            (*proposals, _proposal("p-lead-1", "arch-1")),
            rebuttals,
            record,
        )
        assert DUPLICATE_PROPOSAL_ID in decision.reason_codes

    def test_rebuttal_from_unknown_seat_rejected(self) -> None:
        composition, proposals, _rebuttals_unused, record = _valid_debate()
        decision = evaluate_council_debate(
            composition, proposals, (_rebuttal("r-x", "ghost"),), record
        )
        assert REBUTTAL_FROM_UNKNOWN_SEAT in decision.reason_codes

    def test_rebuttal_round_must_follow_blind_round(self) -> None:
        composition, proposals, _, record = _valid_debate()
        decision = evaluate_council_debate(
            composition, proposals, (_rebuttal("r-1", "arch-1", round_index=1),), record
        )
        assert REBUTTAL_ROUND_INVALID in decision.reason_codes

    def test_rebuttal_must_reference_known_proposals(self) -> None:
        composition, proposals, _, record = _valid_debate()
        decision = evaluate_council_debate(
            composition,
            proposals,
            (_rebuttal("r-1", "arch-1", references=("p-ghost",)),),
            record,
        )
        assert REBUTTAL_UNKNOWN_REFERENCE in decision.reason_codes

    def test_rebuttal_stance_must_be_known(self) -> None:
        composition, proposals, _, record = _valid_debate()
        decision = evaluate_council_debate(
            composition,
            proposals,
            (_rebuttal("r-1", "arch-1", stance="whatever"),),
            record,
        )
        assert REBUTTAL_STANCE_UNKNOWN in decision.reason_codes

    def test_duplicate_rebuttal_id_rejected(self) -> None:
        composition, proposals, _, record = _valid_debate()
        decision = evaluate_council_debate(
            composition,
            proposals,
            (_rebuttal("r-1", "arch-1"), _rebuttal("r-1", "lead-1")),
            record,
        )
        assert DUPLICATE_REBUTTAL_ID in decision.reason_codes

    def test_decision_must_come_from_chair(self) -> None:
        composition, proposals, rebuttals, _ = _valid_debate()
        decision = evaluate_council_debate(
            composition, proposals, rebuttals, _decision(chair_seat_id="arch-1")
        )
        assert DECISION_NOT_BY_CHAIR in decision.reason_codes

    def test_decision_cannot_adopt_unknown_proposal(self) -> None:
        composition, proposals, rebuttals, _ = _valid_debate()
        decision = evaluate_council_debate(
            composition,
            proposals,
            rebuttals,
            _decision(adopted_proposal_ids=("p-ghost",)),
        )
        assert DECISION_ADOPTS_UNKNOWN_PROPOSAL in decision.reason_codes

    def test_decision_must_adopt_or_escalate(self) -> None:
        composition, proposals, rebuttals, _ = _valid_debate()
        decision = evaluate_council_debate(
            composition, proposals, rebuttals, _decision(adopted_proposal_ids=())
        )
        assert DECISION_ADOPTS_NOTHING in decision.reason_codes

    def test_empty_adoption_with_escalation_is_legal(self) -> None:
        composition, proposals, rebuttals, _ = _valid_debate()
        decision = evaluate_council_debate(
            composition,
            proposals,
            rebuttals,
            _decision(adopted_proposal_ids=(), escalate_to_user=True),
        )
        assert DECISION_ADOPTS_NOTHING not in decision.reason_codes

    def test_objecting_seat_dissent_cannot_be_erased(self) -> None:
        composition, proposals, _, _ = _valid_debate()
        objection = (_rebuttal("r-1", "arch-1", stance=STANCE_OBJECT),)
        record = _decision(escalate_to_user=True)
        decision = evaluate_council_debate(composition, proposals, objection, record)
        assert DISSENT_ERASED in decision.reason_codes

    def test_recorded_dissent_preserves_objection(self) -> None:
        composition, proposals, _, _ = _valid_debate()
        objection = (_rebuttal("r-1", "arch-1", stance=STANCE_OBJECT),)
        record = _decision(
            dissents=(DissentRecord(seat_id="arch-1", summary_digest=_DIGEST),),
            escalate_to_user=True,
        )
        decision = evaluate_council_debate(composition, proposals, objection, record)
        assert decision.outcome == VALID

    def test_agreement_after_objection_clears_dissent_requirement(self) -> None:
        composition, proposals, _, record = _valid_debate()
        history = (
            _rebuttal("r-1", "arch-1", round_index=2, stance=STANCE_OBJECT),
            _rebuttal("r-2", "arch-1", round_index=3, stance=STANCE_AGREE),
        )
        decision = evaluate_council_debate(composition, proposals, history, record)
        assert DISSENT_ERASED not in decision.reason_codes
        assert UNRESOLVED_CROSS_FAMILY_DISSENT not in decision.reason_codes

    def test_dissent_from_unknown_seat_rejected(self) -> None:
        composition, proposals, rebuttals, _ = _valid_debate()
        record = _decision(dissents=(DissentRecord(seat_id="ghost", summary_digest=_DIGEST),))
        decision = evaluate_council_debate(composition, proposals, rebuttals, record)
        assert DISSENT_FROM_UNKNOWN_SEAT in decision.reason_codes

    def test_cross_family_objection_requires_escalation_or_expansion(self) -> None:
        composition, proposals, _, _ = _valid_debate()
        objection = (_rebuttal("r-1", "arch-1", stance=STANCE_OBJECT),)
        record = _decision(dissents=(DissentRecord(seat_id="arch-1", summary_digest=_DIGEST),))
        decision = evaluate_council_debate(composition, proposals, objection, record)
        assert UNRESOLVED_CROSS_FAMILY_DISSENT in decision.reason_codes

    def test_cross_family_objection_with_expansion_is_legal(self) -> None:
        composition, proposals, _, _ = _valid_debate()
        objection = (_rebuttal("r-1", "arch-1", stance=STANCE_OBJECT),)
        record = _decision(
            dissents=(DissentRecord(seat_id="arch-1", summary_digest=_DIGEST),),
            expansion_requested=True,
        )
        decision = evaluate_council_debate(composition, proposals, objection, record)
        assert decision.outcome == VALID

    def test_orchestrated_minima_apply_to_debate_gate(self) -> None:
        """A 1+1 council cannot pass the debate gate of a 2+2 project."""
        composition, proposals, rebuttals, record = _valid_debate()
        decision = evaluate_council_debate(
            composition,
            proposals,
            rebuttals,
            record,
            required_leads=2,
            required_architects=2,
        )
        assert decision.outcome == INVALID
        assert COMPOSITION_INVALID in decision.reason_codes

    def test_seat_submits_exactly_one_blind_proposal(self) -> None:
        composition, proposals, rebuttals, record = _valid_debate()
        extra = (*proposals, _proposal("p-extra", "lead-1"))
        decision = evaluate_council_debate(composition, extra, rebuttals, record)
        assert MULTIPLE_PROPOSALS_FROM_SEAT in decision.reason_codes

    def test_rebuttal_must_reference_something(self) -> None:
        composition, proposals, _, record = _valid_debate()
        decision = evaluate_council_debate(
            composition, proposals, (_rebuttal("r-1", "arch-1", references=()),), record
        )
        assert REBUTTAL_NO_REFERENCES in decision.reason_codes

    def test_debate_without_any_rebuttal_is_incomplete(self) -> None:
        """Two monologues plus a decision is not a debate."""
        composition, proposals, _, record = _valid_debate()
        decision = evaluate_council_debate(composition, proposals, (), record)
        assert decision.outcome == INVALID
        assert DEBATE_ROUND_INCOMPLETE in decision.reason_codes

    def test_malformed_input_fails_closed(self) -> None:
        decision = evaluate_council_debate(None, None, None, None)  # type: ignore[arg-type]
        assert decision.outcome == INVALID


class TestSeatAbsentAtQuorum:
    """One silent seat degrades a quorate debate instead of blocking it forever."""

    @staticmethod
    def _three_seats() -> CouncilComposition:
        return _composition(
            seats=(
                _seat("lead-1", SEAT_LEAD, "openai"),
                _seat("arch-1", SEAT_ARCHITECT, "anthropic"),
                _seat("lead-2", SEAT_LEAD, "xai"),
            ),
            available_strong_families=("openai", "anthropic", "xai"),
        )

    def test_a_declared_absent_seat_degrades_the_debate(self) -> None:
        _unused, proposals, rebuttals, _record = _valid_debate()
        record = _decision(absent_seat_ids=("lead-2",))
        decision = evaluate_council_debate(self._three_seats(), proposals, rebuttals, record)
        assert decision.outcome == DEGRADED
        assert decision.reason_codes == (SEAT_ABSENT_AT_QUORUM,)

    def test_an_undeclared_missing_seat_still_blocks(self) -> None:
        _unused, proposals, rebuttals, record = _valid_debate()
        decision = evaluate_council_debate(self._three_seats(), proposals, rebuttals, record)
        assert decision.outcome == INVALID
        assert BLIND_ROUND_INCOMPLETE in decision.reason_codes
        assert DEBATE_ROUND_INCOMPLETE in decision.reason_codes
        assert SEAT_ABSENT_AT_QUORUM not in decision.reason_codes

    def test_absence_below_quorum_blocks(self) -> None:
        """Two seats, one absent: one voice is not a council."""
        composition, proposals, _rebuttals, _record = _valid_debate()
        record = _decision(absent_seat_ids=("arch-1",))
        decision = evaluate_council_debate(composition, proposals[:1], (), record)
        assert decision.outcome == INVALID
        assert BLIND_ROUND_INCOMPLETE in decision.reason_codes
        assert SEAT_ABSENT_AT_QUORUM not in decision.reason_codes

    def test_absence_is_not_a_licence_for_other_defects(self) -> None:
        _unused, proposals, rebuttals, _record = _valid_debate()
        record = _decision(absent_seat_ids=("lead-2",), adopted_proposal_ids=("p-ghost",))
        decision = evaluate_council_debate(self._three_seats(), proposals, rebuttals, record)
        assert decision.outcome == INVALID
        assert DECISION_ADOPTS_UNKNOWN_PROPOSAL in decision.reason_codes
        assert SEAT_ABSENT_AT_QUORUM in decision.reason_codes

    def test_absence_of_an_unknown_seat_is_malformed(self) -> None:
        _unused, proposals, rebuttals, _record = _valid_debate()
        record = _decision(absent_seat_ids=("ghost",))
        decision = evaluate_council_debate(self._three_seats(), proposals, rebuttals, record)
        assert decision.outcome == INVALID
        assert DISSENT_FROM_UNKNOWN_SEAT in decision.reason_codes
