"""Tests for the evidence-independence ladder.

Encodes this platform's own readiness doctrine mechanically: a claim is
worth less than a run the claimant reported, which is worth less than a
run the framework performed, which is worth less than a check another
actor performed. Grading taxonomy adapted from mikehasa/agentacct (MIT),
"evidence tiers, not vibes" plus its attribution-confidence labels.
"""

from __future__ import annotations

from omnigent.orchestration.evidence_tier import (
    ACCEPTED,
    ACTOR_IS_PRODUCER,
    BELOW_REQUIRED_TIER,
    CLAIM,
    EXACT,
    FRAMEWORK_RUN,
    HIGH,
    INDEPENDENT_REVIEW,
    INSUFFICIENT,
    LOW,
    MALFORMED_EVIDENCE,
    MEDIUM,
    NO_ARTIFACT,
    NO_EVIDENCE,
    NONE,
    SAME_MODEL_FAMILY,
    SELF_REPORTED,
    UNKNOWN_EVIDENCE_KIND,
    AttributionFacts,
    EvidenceItem,
    attribution_confidence,
    best_evidence,
    grade_evidence,
    meets_required_tier,
    tier_rank,
)


def _item(**overrides: object) -> EvidenceItem:
    base: dict[str, object] = {
        "kind": FRAMEWORK_RUN,
        "actor": "framework",
        "artifact": "pytest: 97 passed",
        "actor_family": "",
    }
    base.update(overrides)
    return EvidenceItem(**base)  # type: ignore[arg-type]


# ── ranking ──────────────────────────────────────────────────────────────────


def test_tier_rank_is_strictly_ordered() -> None:
    ranks = [tier_rank(k) for k in (CLAIM, SELF_REPORTED, FRAMEWORK_RUN, INDEPENDENT_REVIEW)]
    assert ranks == sorted(ranks)
    assert len(set(ranks)) == 4


def test_unknown_kind_ranks_as_the_weakest() -> None:
    assert tier_rank("hand-waving") == tier_rank(CLAIM)


# ── grading ──────────────────────────────────────────────────────────────────


def test_framework_run_with_artifact_keeps_its_tier() -> None:
    graded = grade_evidence(_item(), producer="claude_code")
    assert graded.tier == FRAMEWORK_RUN
    assert graded.reason_codes == ()


def test_claim_without_artifact_is_fine_as_a_claim() -> None:
    graded = grade_evidence(
        _item(kind=CLAIM, actor="claude_code", artifact=""), producer="claude_code"
    )
    assert graded.tier == CLAIM
    assert graded.reason_codes == ()


def test_run_evidence_without_artifact_falls_back_to_claim() -> None:
    # "I ran the tests" with nothing attached is words, not evidence.
    graded = grade_evidence(_item(artifact="  "), producer="claude_code")
    assert graded.tier == CLAIM
    assert graded.reason_codes == (NO_ARTIFACT,)


def test_self_review_is_downgraded_to_self_reported() -> None:
    # The author cannot be its own independent reviewer.
    graded = grade_evidence(
        _item(kind=INDEPENDENT_REVIEW, actor="claude_code", artifact="APPROVE"),
        producer="claude_code",
    )
    assert graded.tier == SELF_REPORTED
    assert graded.reason_codes == (ACTOR_IS_PRODUCER,)


def test_independent_review_by_another_actor_holds() -> None:
    graded = grade_evidence(
        _item(kind=INDEPENDENT_REVIEW, actor="grok", artifact="APPROVE", actor_family="xai"),
        producer="claude_code",
        producer_family="anthropic",
    )
    assert graded.tier == INDEPENDENT_REVIEW
    assert graded.reason_codes == ()


def test_same_family_review_is_flagged_but_not_downgraded() -> None:
    # Different agent, same vendor family: our own rule calls this weaker
    # independence than a cross-family review, but it is still independent.
    graded = grade_evidence(
        _item(
            kind=INDEPENDENT_REVIEW,
            actor="claude_opus_reviewer",
            artifact="APPROVE",
            actor_family="anthropic",
        ),
        producer="claude_fable_producer",
        producer_family="anthropic",
    )
    assert graded.tier == INDEPENDENT_REVIEW
    assert graded.reason_codes == (SAME_MODEL_FAMILY,)


def test_unknown_kind_is_graded_as_a_claim() -> None:
    graded = grade_evidence(_item(kind="vibes"), producer="p")
    assert graded.tier == CLAIM
    assert UNKNOWN_EVIDENCE_KIND in graded.reason_codes


def test_malformed_item_fails_closed() -> None:
    graded = grade_evidence(_item(actor=""), producer="p")
    assert graded.tier == CLAIM
    assert graded.reason_codes == (MALFORMED_EVIDENCE,)
    graded_bad_kind = grade_evidence(_item(kind=7), producer="p")
    assert graded_bad_kind.reason_codes == (MALFORMED_EVIDENCE,)


# ── best_evidence / meets_required_tier ──────────────────────────────────────


def test_best_evidence_picks_the_highest_effective_tier() -> None:
    items = [
        _item(kind=CLAIM, actor="claude_code", artifact=""),
        _item(kind=SELF_REPORTED, actor="claude_code", artifact="ran it, all good"),
        _item(),
    ]
    graded = best_evidence(items, producer="claude_code")
    assert graded is not None
    assert graded.tier == FRAMEWORK_RUN


def test_best_evidence_of_nothing_is_none() -> None:
    assert best_evidence([], producer="p") is None


def test_required_tier_met_is_accepted() -> None:
    decision = meets_required_tier([_item()], required=FRAMEWORK_RUN, producer="claude_code")
    assert decision.outcome == ACCEPTED
    assert decision.best_tier == FRAMEWORK_RUN
    assert decision.reason_codes == ()


def test_required_tier_unmet_is_insufficient() -> None:
    decision = meets_required_tier(
        [_item(kind=SELF_REPORTED, actor="claude_code", artifact="looks green")],
        required=INDEPENDENT_REVIEW,
        producer="claude_code",
    )
    assert decision.outcome == INSUFFICIENT
    assert decision.best_tier == SELF_REPORTED
    assert decision.reason_codes == (BELOW_REQUIRED_TIER,)


def test_self_approval_cannot_satisfy_an_independence_requirement() -> None:
    # The exact hole this kernel exists to close.
    decision = meets_required_tier(
        [_item(kind=INDEPENDENT_REVIEW, actor="claude_code", artifact="APPROVE")],
        required=INDEPENDENT_REVIEW,
        producer="claude_code",
    )
    assert decision.outcome == INSUFFICIENT
    assert ACTOR_IS_PRODUCER in decision.reason_codes


def test_no_evidence_is_insufficient() -> None:
    decision = meets_required_tier([], required=CLAIM, producer="p")
    assert decision.outcome == INSUFFICIENT
    assert decision.reason_codes == (NO_EVIDENCE,)


def test_unknown_required_tier_fails_closed() -> None:
    decision = meets_required_tier([_item()], required="whatever", producer="p")
    assert decision.outcome == INSUFFICIENT
    assert MALFORMED_EVIDENCE in decision.reason_codes


def test_decision_is_deterministic() -> None:
    items = [_item()]
    first = meets_required_tier(items, required=FRAMEWORK_RUN, producer="p")
    second = meets_required_tier(items, required=FRAMEWORK_RUN, producer="p")
    assert first == second


# ── attribution confidence ───────────────────────────────────────────────────


def test_session_match_is_exact() -> None:
    facts = AttributionFacts(session_id_match=True, actor_match=True, window_match=True)
    assert attribution_confidence(facts) == EXACT


def test_actor_plus_window_is_high() -> None:
    facts = AttributionFacts(actor_match=True, window_match=True)
    assert attribution_confidence(facts) == HIGH


def test_window_only_is_medium() -> None:
    assert attribution_confidence(AttributionFacts(window_match=True)) == MEDIUM


def test_day_only_is_low() -> None:
    assert attribution_confidence(AttributionFacts(day_match=True)) == LOW


def test_nothing_matched_is_none_not_a_guess() -> None:
    assert attribution_confidence(AttributionFacts()) == NONE


def test_actor_without_time_is_not_high() -> None:
    # An actor match alone cannot separate two runs of the same agent.
    assert attribution_confidence(AttributionFacts(actor_match=True)) == LOW
