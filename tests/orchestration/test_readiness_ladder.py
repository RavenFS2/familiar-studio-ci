"""Tests for the readiness ladder (six rungs that must not collapse).

The failure this kernel exists to prevent is one number: a completion
figure in the nineties reported while the riskiest rung — a real
deployment, a real user scenario — had no evidence at all. Every test
here is about keeping the rungs apart and refusing the single number.
"""

from __future__ import annotations

import pytest

from omnigent.orchestration.readiness_ladder import (
    AUTHORED_CHANGE,
    CANONICAL_ANCESTRY,
    CHECK_RUN,
    DEPLOYED,
    DEPLOYMENT_RECEIPT,
    END_TO_END_CHECK,
    IN_MAIN,
    MISSING_DEPLOYED,
    MISSING_IN_MAIN,
    MISSING_REVIEW_ACCEPTED,
    MISSING_SCENARIO_VERIFIED,
    MISSING_TESTS_PASSED,
    MISSING_WRITTEN,
    NO_ARTIFACT,
    NO_TOP_RUNG_EVIDENCE,
    NOTHING_COUNTED,
    NOTHING_ESTABLISHED,
    PROVENANCE_AGENT_REPORTED,
    PROVENANCE_HUMAN_ATTESTED,
    PROVENANCE_PLATFORM_OBSERVED,
    REVIEW_ACCEPTED,
    REVIEW_VERDICT,
    RUNGS,
    SCENARIO_VERIFIED,
    TESTS_PASSED,
    UNKNOWN_RUNG,
    WEAK_PROVENANCE,
    WRITTEN,
    ReadinessEvidence,
    highest_established,
    missing_for,
    summarize,
)


def _written() -> ReadinessEvidence:
    return ReadinessEvidence(
        kind=AUTHORED_CHANGE, provenance=PROVENANCE_AGENT_REPORTED, artifact="task-1"
    )


def _tests() -> ReadinessEvidence:
    return ReadinessEvidence(
        kind=CHECK_RUN, provenance=PROVENANCE_PLATFORM_OBSERVED, artifact="check-1"
    )


def _review() -> ReadinessEvidence:
    return ReadinessEvidence(
        kind=REVIEW_VERDICT, provenance=PROVENANCE_HUMAN_ATTESTED, artifact="review-1"
    )


def _in_main() -> ReadinessEvidence:
    return ReadinessEvidence(
        kind=CANONICAL_ANCESTRY, provenance=PROVENANCE_PLATFORM_OBSERVED, artifact="sha-1"
    )


def _deployed() -> ReadinessEvidence:
    return ReadinessEvidence(
        kind=DEPLOYMENT_RECEIPT, provenance=PROVENANCE_PLATFORM_OBSERVED, artifact="deploy-1"
    )


def _scenario() -> ReadinessEvidence:
    return ReadinessEvidence(
        kind=END_TO_END_CHECK, provenance=PROVENANCE_PLATFORM_OBSERVED, artifact="e2e-1"
    )


def test_the_six_rungs_are_ordered_and_distinct() -> None:
    """Six levels; none of them is a synonym for another."""
    assert RUNGS == (
        WRITTEN,
        TESTS_PASSED,
        REVIEW_ACCEPTED,
        IN_MAIN,
        DEPLOYED,
        SCENARIO_VERIFIED,
    )
    assert len(set(RUNGS)) == len(RUNGS)


def test_no_evidence_establishes_nothing() -> None:
    assert highest_established(()) == NOTHING_ESTABLISHED


def test_each_rung_needs_its_own_kind_of_evidence() -> None:
    """Passing tests never establishes that the change is in main."""
    assert highest_established([_written(), _tests()]) == TESTS_PASSED
    assert highest_established([_written(), _tests(), _review()]) == REVIEW_ACCEPTED
    assert highest_established([_written(), _tests(), _review(), _in_main()]) == IN_MAIN


def test_a_gap_low_on_the_ladder_stops_the_climb() -> None:
    """A deployment receipt with no review behind it does not read as deployed."""
    evidence = [_written(), _tests(), _in_main(), _deployed(), _scenario()]
    assert highest_established(evidence) == TESTS_PASSED


def test_the_full_ladder_reaches_the_top() -> None:
    evidence = [_written(), _tests(), _review(), _in_main(), _deployed(), _scenario()]
    assert highest_established(evidence) == SCENARIO_VERIFIED


def test_an_agent_report_cannot_establish_a_deployment() -> None:
    """The riskiest rungs need a platform observation, never a claim."""
    claimed = ReadinessEvidence(
        kind=DEPLOYMENT_RECEIPT, provenance=PROVENANCE_AGENT_REPORTED, artifact="deploy-1"
    )
    codes = missing_for(DEPLOYED, [_written(), _tests(), _review(), _in_main(), claimed])
    assert MISSING_DEPLOYED in codes
    assert WEAK_PROVENANCE in codes


def test_evidence_without_an_artifact_is_a_claim() -> None:
    bare = ReadinessEvidence(kind=CHECK_RUN, provenance=PROVENANCE_PLATFORM_OBSERVED, artifact="")
    codes = missing_for(TESTS_PASSED, [_written(), bare])
    assert MISSING_TESTS_PASSED in codes
    assert NO_ARTIFACT in codes
    assert highest_established([_written(), bare]) == WRITTEN


def test_missing_for_names_every_rung_that_is_not_established() -> None:
    codes = missing_for(SCENARIO_VERIFIED, ())
    assert codes == (
        MISSING_WRITTEN,
        MISSING_TESTS_PASSED,
        MISSING_REVIEW_ACCEPTED,
        MISSING_IN_MAIN,
        MISSING_DEPLOYED,
        MISSING_SCENARIO_VERIFIED,
    )


def test_missing_for_stops_at_the_target_rung() -> None:
    codes = missing_for(REVIEW_ACCEPTED, [_written(), _tests()])
    assert codes == (MISSING_REVIEW_ACCEPTED,)


def test_missing_for_refuses_an_unknown_target() -> None:
    assert missing_for("shipped", [_written()]) == (UNKNOWN_RUNG,)


def test_a_summary_refuses_a_single_percentage_with_no_top_rung_evidence() -> None:
    """The exact failure: a high number reported before the riskiest gate ran."""
    summary = summarize([[_written(), _tests(), _review(), _in_main()]] * 4)
    assert summary.counted == 4
    assert summary.by_highest_rung == {IN_MAIN: 4}
    assert summary.established_counts[IN_MAIN] == 4
    assert summary.established_counts[DEPLOYED] == 0
    assert summary.established_counts[SCENARIO_VERIFIED] == 0
    assert summary.readiness_rate is None
    assert NO_TOP_RUNG_EVIDENCE in summary.reason_codes


def test_a_summary_with_top_rung_evidence_may_report_a_rate() -> None:
    full = [_written(), _tests(), _review(), _in_main(), _deployed(), _scenario()]
    partial = [_written(), _tests(), _review(), _in_main()]
    summary = summarize([full, partial], target_rung=SCENARIO_VERIFIED)
    assert summary.readiness_rate == pytest.approx(0.5)
    assert summary.reason_codes == ()
    assert summary.by_highest_rung == {SCENARIO_VERIFIED: 1, IN_MAIN: 1}


def test_an_empty_summary_counts_nothing_and_says_so() -> None:
    summary = summarize([])
    assert summary.counted == 0
    assert summary.readiness_rate is None
    assert NOTHING_COUNTED in summary.reason_codes
    assert summary.by_highest_rung == {}


def test_a_summary_counts_work_that_established_nothing_apart() -> None:
    summary = summarize([[], [_written()]])
    assert summary.by_highest_rung == {NOTHING_ESTABLISHED: 1, WRITTEN: 1}
    assert summary.established_counts[WRITTEN] == 1


def test_an_unknown_target_rung_never_yields_a_rate() -> None:
    full = [_written(), _tests(), _review(), _in_main(), _deployed(), _scenario()]
    summary = summarize([full], target_rung="shipped")
    assert summary.readiness_rate is None
    assert UNKNOWN_RUNG in summary.reason_codes
