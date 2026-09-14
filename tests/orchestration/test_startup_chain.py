"""Tests for the cross-stage startup chain evaluation."""

from __future__ import annotations

from omnigent.orchestration.council import (
    DIVERSITY_UNAVAILABLE,
    SEAT_ARCHITECT,
    SEAT_LEAD,
    STANCE_AGREE,
    CouncilComposition,
    CouncilDecisionRecord,
    CouncilProposal,
    CouncilRebuttal,
    CouncilSeat,
)
from omnigent.orchestration.startup_chain import (
    BLUEPRINT_INVALID,
    COUNCIL_BELOW_GOVERNANCE_CORE,
    COUNCIL_EXCEEDS_GOVERNANCE_CORE,
    DEBATE_INVALID,
    DEGRADED,
    FINGERPRINT_INVALID,
    INVALID,
    MALFORMED_CHAIN_INPUT,
    TIER_MISMATCH,
    TIER_SOLO_NO_COUNCIL,
    VALID,
    evaluate_startup_chain,
)
from omnigent.orchestration.task_fingerprint import (
    INTENT_ADVISE,
    INTENT_EXECUTE,
    INTENT_TALK,
    LEVEL_HIGH,
    LEVEL_LOW,
    LEVEL_MEDIUM,
    RISK_LOW,
    RISK_MEDIUM,
    TaskFingerprint,
)
from omnigent.orchestration.team_blueprint import (
    EFFORT_HIGH,
    EFFORT_XHIGH,
    MUTATION_NONE,
    MUTATION_SOURCE,
    ROLE_LEAD,
    ReviewBinding,
    RosterSeat,
    TeamBlueprint,
)

_DIGEST = "d" * 64


def _fingerprint(**overrides: object) -> TaskFingerprint:
    base: dict[str, object] = {
        "intent": INTENT_EXECUTE,
        "complexity": LEVEL_HIGH,
        "risk": RISK_MEDIUM,
        "novelty": LEVEL_LOW,
        "requires_mutation": True,
        "external_effects": False,
        "parallelizable": True,
        "expected_artifacts": ("alpha",),
    }
    base.update(overrides)
    return TaskFingerprint(**base)  # type: ignore[arg-type]


def _seat(seat_id: str, role: str, family: str) -> CouncilSeat:
    return CouncilSeat(
        seat_id=seat_id, role=role, provider_family=family, agent_identity=f"a-{seat_id}"
    )


def _two_plus_two() -> CouncilComposition:
    return CouncilComposition(
        seats=(
            _seat("l1", SEAT_LEAD, "openai"),
            _seat("l2", SEAT_LEAD, "anthropic"),
            _seat("a1", SEAT_ARCHITECT, "openai"),
            _seat("a2", SEAT_ARCHITECT, "anthropic"),
        ),
        chair_seat_id="l1",
        available_strong_families=("openai", "anthropic"),
    )


def _debate_for(
    composition: CouncilComposition,
) -> tuple[
    tuple[CouncilProposal, ...],
    tuple[CouncilRebuttal, ...],
    CouncilDecisionRecord,
]:
    proposals = tuple(
        CouncilProposal(
            proposal_id=f"p-{seat.seat_id}",
            seat_id=seat.seat_id,
            round_index=1,
            content_digest=_DIGEST,
            declared_inputs=(),
        )
        for seat in composition.seats
    )
    rebuttals = tuple(
        CouncilRebuttal(
            rebuttal_id=f"r-{seat.seat_id}",
            seat_id=seat.seat_id,
            round_index=2,
            references=(proposals[0].proposal_id,),
            stance=STANCE_AGREE,
            content_digest=_DIGEST,
        )
        for seat in composition.seats
        if seat.seat_id != composition.chair_seat_id
    )
    decision = CouncilDecisionRecord(
        decision_id="dec-1",
        chair_seat_id=composition.chair_seat_id,
        adopted_proposal_ids=(proposals[0].proposal_id,),
        rationale_digest=_DIGEST,
        dissents=(),
        escalate_to_user=False,
        expansion_requested=False,
    )
    return proposals, rebuttals, decision


def _blueprint(tier: str = "orchestrated_project") -> TeamBlueprint:
    return TeamBlueprint(
        blueprint_id="bp-1",
        version=1,
        parent_version=None,
        tier=tier,
        roster=(
            RosterSeat(
                agent_name="lead-1",
                role_key=ROLE_LEAD,
                provider_family="openai",
                mutation_class=MUTATION_NONE,
                scope="",
                effort=EFFORT_XHIGH,
                reason="chair",
                evaluative=True,
            ),
            RosterSeat(
                agent_name="dev-1",
                role_key="developer",
                provider_family="openai",
                mutation_class=MUTATION_SOURCE,
                scope="src/core",
                effort=EFFORT_HIGH,
                reason="writer",
                evaluative=False,
            ),
            RosterSeat(
                agent_name="rev-1",
                role_key="reviewer",
                provider_family="anthropic",
                mutation_class=MUTATION_NONE,
                scope="",
                effort=EFFORT_HIGH,
                reason="cross-family reviewer",
                evaluative=True,
            ),
        ),
        review_bindings=(ReviewBinding(producer_agent_name="dev-1", reviewer_agent_name="rev-1"),),
    )


def _valid_chain_args() -> dict[str, object]:
    composition = _two_plus_two()
    proposals, rebuttals, decision = _debate_for(composition)
    return {
        "fingerprint": _fingerprint(),
        "composition": composition,
        "proposals": proposals,
        "rebuttals": rebuttals,
        "decision": decision,
        "blueprint": _blueprint(),
    }


class TestChain:
    def test_consistent_chain_is_valid(self) -> None:
        chain = evaluate_startup_chain(**_valid_chain_args())  # type: ignore[arg-type]
        assert chain.outcome == VALID
        assert chain.reason_codes == ()
        assert chain.tier == "orchestrated_project"

    def test_invalid_fingerprint_blocks_everything(self) -> None:
        args = _valid_chain_args()
        args["fingerprint"] = _fingerprint(risk="none")
        chain = evaluate_startup_chain(**args)  # type: ignore[arg-type]
        assert chain.outcome == INVALID
        assert chain.reason_codes == (FINGERPRINT_INVALID,)
        assert "UNKNOWN_RISK" in chain.fingerprint_reason_codes

    def test_small_council_cannot_pass_orchestrated_chain(self) -> None:
        """The join the reviewer flagged: minima come from the
        fingerprint automatically, the chair cannot forget them."""
        args = _valid_chain_args()
        small = CouncilComposition(
            seats=(
                _seat("l1", SEAT_LEAD, "openai"),
                _seat("a1", SEAT_ARCHITECT, "anthropic"),
            ),
            chair_seat_id="l1",
            available_strong_families=("openai", "anthropic"),
        )
        proposals, rebuttals, decision = _debate_for(small)
        args.update(composition=small, proposals=proposals, rebuttals=rebuttals, decision=decision)
        chain = evaluate_startup_chain(**args)  # type: ignore[arg-type]
        assert chain.outcome == INVALID
        assert COUNCIL_BELOW_GOVERNANCE_CORE in chain.reason_codes

    def test_oversized_council_rejected(self) -> None:
        args = _valid_chain_args()
        big = CouncilComposition(
            seats=(
                _seat("l1", SEAT_LEAD, "openai"),
                _seat("l2", SEAT_LEAD, "anthropic"),
                _seat("l3", SEAT_LEAD, "openai"),
                _seat("l4", SEAT_LEAD, "anthropic"),
                _seat("a1", SEAT_ARCHITECT, "openai"),
                _seat("a2", SEAT_ARCHITECT, "anthropic"),
            ),
            chair_seat_id="l1",
            available_strong_families=("openai", "anthropic"),
        )
        proposals, rebuttals, decision = _debate_for(big)
        args.update(composition=big, proposals=proposals, rebuttals=rebuttals, decision=decision)
        chain = evaluate_startup_chain(**args)  # type: ignore[arg-type]
        assert COUNCIL_EXCEEDS_GOVERNANCE_CORE in chain.reason_codes

    def test_blueprint_tier_must_match_fingerprint_tier(self) -> None:
        args = _valid_chain_args()
        args["blueprint"] = _blueprint(tier="advisory_council")
        chain = evaluate_startup_chain(**args)  # type: ignore[arg-type]
        assert TIER_MISMATCH in chain.reason_codes

    def test_solo_tier_needs_no_council(self) -> None:
        args = _valid_chain_args()
        args["fingerprint"] = _fingerprint(
            intent=INTENT_TALK,
            complexity=LEVEL_LOW,
            risk=RISK_LOW,
            requires_mutation=False,
            parallelizable=False,
        )
        chain = evaluate_startup_chain(**args)  # type: ignore[arg-type]
        assert chain.outcome == INVALID
        assert chain.reason_codes == (TIER_SOLO_NO_COUNCIL,)

    def test_broken_debate_surfaces_as_debate_invalid(self) -> None:
        args = _valid_chain_args()
        args["rebuttals"] = ()
        chain = evaluate_startup_chain(**args)  # type: ignore[arg-type]
        assert DEBATE_INVALID in chain.reason_codes
        assert chain.debate_reason_codes != ()

    def test_broken_blueprint_surfaces_as_blueprint_invalid(self) -> None:
        args = _valid_chain_args()
        blueprint = _blueprint()
        args["blueprint"] = TeamBlueprint(
            blueprint_id=blueprint.blueprint_id,
            version=blueprint.version,
            parent_version=None,
            tier=blueprint.tier,
            roster=blueprint.roster,
            review_bindings=(),
        )
        chain = evaluate_startup_chain(**args)  # type: ignore[arg-type]
        assert BLUEPRINT_INVALID in chain.reason_codes
        assert chain.blueprint_reason_codes != ()

    def test_degraded_composition_degrades_chain(self) -> None:
        args = _valid_chain_args()
        single_family = CouncilComposition(
            seats=(
                _seat("l1", SEAT_LEAD, "openai"),
                _seat("l2", SEAT_LEAD, "openai"),
                _seat("a1", SEAT_ARCHITECT, "openai"),
                _seat("a2", SEAT_ARCHITECT, "openai"),
            ),
            chair_seat_id="l1",
            available_strong_families=("openai",),
        )
        proposals, rebuttals, decision = _debate_for(single_family)
        args.update(
            composition=single_family,
            proposals=proposals,
            rebuttals=rebuttals,
            decision=decision,
        )
        chain = evaluate_startup_chain(**args)  # type: ignore[arg-type]
        assert chain.outcome == DEGRADED
        assert chain.reason_codes == (DIVERSITY_UNAVAILABLE,)
        assert DIVERSITY_UNAVAILABLE in chain.debate_reason_codes

    def test_advisory_one_plus_one_chain_is_valid(self) -> None:
        """An advisory-tier task is satisfied by a 1+1 council."""
        args = _valid_chain_args()
        args["fingerprint"] = _fingerprint(
            intent=INTENT_ADVISE,
            complexity=LEVEL_MEDIUM,
            risk=RISK_LOW,
            requires_mutation=False,
            parallelizable=False,
        )
        pair = CouncilComposition(
            seats=(
                _seat("l1", SEAT_LEAD, "openai"),
                _seat("a1", SEAT_ARCHITECT, "anthropic"),
            ),
            chair_seat_id="l1",
            available_strong_families=("openai", "anthropic"),
        )
        proposals, rebuttals, decision = _debate_for(pair)
        args.update(
            composition=pair,
            proposals=proposals,
            rebuttals=rebuttals,
            decision=decision,
            blueprint=_blueprint(tier="advisory_council"),
        )
        chain = evaluate_startup_chain(**args)  # type: ignore[arg-type]
        assert chain.outcome == VALID
        assert chain.tier == "advisory_council"

    def test_combined_failures_report_in_canonical_order(self) -> None:
        args = _valid_chain_args()
        small = CouncilComposition(
            seats=(
                _seat("l1", SEAT_LEAD, "openai"),
                _seat("a1", SEAT_ARCHITECT, "anthropic"),
            ),
            chair_seat_id="l1",
            available_strong_families=("openai", "anthropic"),
        )
        proposals, rebuttals, decision = _debate_for(small)
        args.update(
            composition=small,
            proposals=proposals,
            rebuttals=rebuttals,
            decision=decision,
            blueprint=_blueprint(tier="advisory_council"),
        )
        chain = evaluate_startup_chain(**args)  # type: ignore[arg-type]
        assert chain.reason_codes == (
            COUNCIL_BELOW_GOVERNANCE_CORE,
            DEBATE_INVALID,
            TIER_MISMATCH,
        )

    def test_none_fingerprint_is_fingerprint_invalid(self) -> None:
        """derive_orchestration_tier is total, so a None fingerprint is
        an invalid fingerprint, not a malformed chain call."""
        args = _valid_chain_args()
        args["fingerprint"] = None
        chain = evaluate_startup_chain(**args)  # type: ignore[arg-type]
        assert chain.outcome == INVALID
        assert chain.reason_codes == (FINGERPRINT_INVALID,)

    def test_malformed_later_argument_fails_closed_alone(self) -> None:
        args = _valid_chain_args()
        args["composition"] = None
        chain = evaluate_startup_chain(**args)  # type: ignore[arg-type]
        assert chain.outcome == INVALID
        assert chain.reason_codes == (MALFORMED_CHAIN_INPUT,)

    def test_equal_inputs_equal_decisions(self) -> None:
        args = _valid_chain_args()
        assert evaluate_startup_chain(**args) == evaluate_startup_chain(**args)  # type: ignore[arg-type]
