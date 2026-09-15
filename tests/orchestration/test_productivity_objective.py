import math

import pytest

from omnigent.orchestration.productivity_objective import (
    CANDIDATE,
    COMPARISON_VALID,
    CONFLICTING_EVIDENCE,
    DUPLICATE_RUN,
    ELIGIBLE,
    EVIDENCE_BLOCKED,
    INELIGIBLE_EVIDENCE,
    INSUFFICIENT_EVIDENCE,
    INSUFFICIENT_EXPOSURE,
    INVALID_EVIDENCE_COUNT,
    MALFORMED_BUNDLE,
    MEDIAN_EVIDENCE,
    MIXED_POLICY,
    MIXED_STRATUM,
    MODEL_SELECTION_MISMATCH,
    MODEL_SELECTION_UNVERIFIED,
    PROMOTION_REVIEW_ELIGIBLE,
    PROVENANCE_MISMATCH,
    QUALITY_FLOOR_FAILED,
    ROUTINE_USER_INTERVENTION,
    SMOKE_EVIDENCE,
    SUMMARY_INELIGIBLE,
    UNCERTAIN_EFFECT,
    compare_policy_summaries,
    evaluate_run,
    evidence_stage,
    summarize_policy,
)


def valid_run(**overrides: object) -> dict[str, object]:
    value: dict[str, object] = {
        "schema_version": 1,
        "run_id": "run-1",
        "task_stratum": "bugfix",
        "task_id": "task-1",
        "attempt": 1,
        "contract_digest": "a" * 64,
        "graph_digest": "b" * 64,
        "policy_digest": "c" * 64,
        "starting_revision": "d" * 40,
        "source_revision": "e" * 40,
        "package_revision": None,
        "live_revision": None,
        "artifact_digest": "f" * 64,
        "requested_model": "model-a",
        "observed_provider": "provider-a",
        "observed_model": "model-a",
        "terminal_state": "accepted",
        "accepted": True,
        "evidence_scope": "platform_observed",
        "quality_floor": ["tests"],
        "quality_checks": [
            {
                "check_id": "check-1",
                "predicate_id": "tests",
                "task_id": "task-1",
                "attempt": 1,
                "artifact_digest": "f" * 64,
                "passed": True,
                "evidence_scope": "platform_observed",
            }
        ],
        "contract_frozen_s": 10.0,
        "observed_until_s": 30.0,
        "accepted_at_s": 30.0,
        "stage_timings": [
            {"name": "execution", "duration_s": 12.0, "on_accepted_path": True},
            {
                "name": "integration_wait",
                "duration_s": 8.0,
                "on_accepted_path": True,
            },
        ],
        "interventions": [],
        "conflicting_evidence": False,
        "uncertain_effect": False,
        "cost_usd": None,
        "tokens": None,
    }
    value.update(overrides)
    return value


def test_valid_observed_run_is_eligible() -> None:
    decision = evaluate_run(valid_run())

    assert decision.outcome == ELIGIBLE
    assert decision.reason_codes == ()
    assert decision.time_to_accepted_s == 20.0
    assert decision.run is not None
    assert decision.run.cost_usd is None
    assert decision.run.tokens is None


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"evidence_scope": "agent_reported"}, INELIGIBLE_EVIDENCE),
        ({"artifact_digest": ""}, PROVENANCE_MISMATCH),
        ({"observed_model": None}, MODEL_SELECTION_UNVERIFIED),
        ({"observed_provider": None}, MODEL_SELECTION_UNVERIFIED),
        ({"observed_model": "model-b"}, MODEL_SELECTION_MISMATCH),
        ({"conflicting_evidence": True}, CONFLICTING_EVIDENCE),
        ({"uncertain_effect": True}, UNCERTAIN_EFFECT),
    ],
)
def test_provenance_and_observation_fail_closed(changes: dict[str, object], reason: str) -> None:
    assert reason in evaluate_run(valid_run(**changes)).reason_codes


@pytest.mark.parametrize(
    "check_change",
    [
        {"attempt": 2},
        {"artifact_digest": "0" * 64},
        {"task_id": "stale-task"},
        {"passed": False},
        {"evidence_scope": "agent_reported"},
    ],
)
def test_quality_check_must_bind_current_observed_artifact(
    check_change: dict[str, object],
) -> None:
    check = valid_run()["quality_checks"][0].copy()  # type: ignore[index,union-attr]
    check.update(check_change)

    decision = evaluate_run(valid_run(quality_checks=[check]))

    assert QUALITY_FLOOR_FAILED in decision.reason_codes


def test_every_quality_floor_predicate_must_have_a_passing_check() -> None:
    decision = evaluate_run(valid_run(quality_floor=["tests", "lint"]))

    assert QUALITY_FLOOR_FAILED in decision.reason_codes


def test_routine_intervention_disqualifies_otherwise_valid_run() -> None:
    decision = evaluate_run(
        valid_run(
            interventions=[
                {
                    "kind": "routine",
                    "duration_s": 2.0,
                    "classification_evidence": "",
                }
            ]
        )
    )

    assert ROUTINE_USER_INTERVENTION in decision.reason_codes


def test_classified_serious_escalation_keeps_full_wall_time() -> None:
    decision = evaluate_run(
        valid_run(
            accepted_at_s=50.0,
            observed_until_s=50.0,
            interventions=[
                {
                    "kind": "serious",
                    "duration_s": 15.0,
                    "classification_evidence": "irreversible schema choice",
                }
            ],
        )
    )

    assert decision.outcome == ELIGIBLE
    assert decision.time_to_accepted_s == 40.0


def test_unclassified_serious_escalation_is_malformed() -> None:
    decision = evaluate_run(
        valid_run(
            interventions=[
                {
                    "kind": "serious",
                    "duration_s": 1.0,
                    "classification_evidence": "",
                }
            ]
        )
    )

    assert decision.reason_codes == (MALFORMED_BUNDLE,)
    assert decision.run is None


@pytest.mark.parametrize(
    "value",
    [
        None,
        "not-a-mapping",
        {"schema_version": 1},
        valid_run(schema_version=True),
        valid_run(attempt=True),
        valid_run(contract_frozen_s=math.inf),
        valid_run(observed_until_s=-1.0),
        valid_run(accepted_at_s=5.0),
        valid_run(tokens=True),
        valid_run(cost_usd=-1.0),
        valid_run(task_stratum="unknown"),
        valid_run(terminal_state="running"),
    ],
)
def test_malformed_input_is_total_and_never_raises(value: object) -> None:
    decision = evaluate_run(value)

    assert decision.reason_codes == (MALFORMED_BUNDLE,)
    assert decision.run is None


def test_nonaccepted_run_cannot_claim_an_accepted_timestamp() -> None:
    decision = evaluate_run(valid_run(terminal_state="failed", accepted=False, accepted_at_s=30.0))

    assert decision.reason_codes == (MALFORMED_BUNDLE,)


def observed_run(
    *,
    run_id: str,
    policy_character: str,
    accepted_at_s: float,
    task_stratum: str = "bugfix",
    cost_usd: float | None = None,
    tokens: int | None = None,
):
    return evaluate_run(
        valid_run(
            run_id=run_id,
            policy_digest=policy_character * 64,
            task_stratum=task_stratum,
            accepted_at_s=accepted_at_s,
            observed_until_s=accepted_at_s,
            cost_usd=cost_usd,
            tokens=tokens,
        )
    )


def policy_summary(
    *,
    policy_character: str,
    times: tuple[float, ...],
    task_stratum: str = "bugfix",
    cost_usd: float | None = None,
    tokens: int | None = None,
):
    return summarize_policy(
        tuple(
            observed_run(
                run_id=f"{policy_character}-{index}",
                policy_character=policy_character,
                accepted_at_s=10.0 + elapsed,
                task_stratum=task_stratum,
                cost_usd=cost_usd,
                tokens=tokens,
            )
            for index, elapsed in enumerate(times)
        )
    )


def test_failed_and_stalled_exposure_prevents_candidate_eligibility() -> None:
    good = observed_run(run_id="good", policy_character="a", accepted_at_s=30.0)
    failed = evaluate_run(
        valid_run(
            run_id="failed",
            policy_digest="a" * 64,
            terminal_state="failed",
            accepted=False,
            accepted_at_s=None,
            quality_checks=[],
        )
    )

    summary = summarize_policy((good, failed))

    assert summary.exposure == 2
    assert summary.accepted == 1
    assert summary.eligible is False
    assert summary.p95_time_to_accepted_s is None
    assert SUMMARY_INELIGIBLE in summary.reason_codes


def test_cost_and_tokens_do_not_change_time_ordering() -> None:
    slow = policy_summary(policy_character="a", times=(20.0, 22.0, 24.0), cost_usd=0.0, tokens=0)
    fast = policy_summary(
        policy_character="b",
        times=(10.0, 12.0, 14.0),
        cost_usd=9999.0,
        tokens=999999,
    )

    decision = compare_policy_summaries(slow, fast)

    assert decision.outcome == COMPARISON_VALID
    assert decision.preferred == CANDIDATE


def test_nearest_rank_p95_and_median_are_hand_derived() -> None:
    summary = policy_summary(
        policy_character="a", times=tuple(float(value) for value in range(1, 21))
    )

    assert summary.p95_time_to_accepted_s == 19.0
    assert summary.median_time_to_accepted_s == 10.5


def test_p95_precedes_median_when_ordering_policies() -> None:
    base = policy_summary(policy_character="a", times=(1.0, 1.0, 10.0))
    candidate = policy_summary(policy_character="b", times=(4.0, 4.0, 9.0))

    assert compare_policy_summaries(base, candidate).preferred == CANDIDATE


def test_comparison_refuses_different_task_strata() -> None:
    base = policy_summary(policy_character="a", times=(10.0,), task_stratum="bugfix")
    candidate = policy_summary(policy_character="b", times=(5.0,), task_stratum="feature")

    decision = compare_policy_summaries(base, candidate)

    assert decision.preferred is None
    assert decision.reason_codes == (MIXED_STRATUM,)


def test_summary_refuses_duplicate_runs_and_mixed_policy() -> None:
    first = observed_run(run_id="same", policy_character="a", accepted_at_s=20.0)
    duplicate = observed_run(run_id="same", policy_character="a", accepted_at_s=21.0)
    other_policy = observed_run(run_id="other", policy_character="b", accepted_at_s=22.0)

    assert DUPLICATE_RUN in summarize_policy((first, duplicate)).reason_codes
    assert MIXED_POLICY in summarize_policy((first, other_policy)).reason_codes


@pytest.mark.parametrize(
    ("pairs", "stage"),
    [
        (9, INSUFFICIENT_EVIDENCE),
        (10, SMOKE_EVIDENCE),
        (30, MEDIAN_EVIDENCE),
        (100, PROMOTION_REVIEW_ELIGIBLE),
    ],
)
def test_staged_evidence_thresholds(pairs: int, stage: str) -> None:
    summary = policy_summary(
        policy_character="a", times=tuple(float(index + 1) for index in range(100))
    )

    decision = evidence_stage(pairs, summary)

    assert decision.stage == stage
    assert decision.promotion_review_eligible is (pairs >= 100)


def test_ineligible_summary_blocks_strongest_evidence_stage() -> None:
    failed = evaluate_run(valid_run(terminal_state="failed", accepted=False, accepted_at_s=None))
    summary = summarize_policy((failed,))

    decision = evidence_stage(100, summary)

    assert decision.stage == EVIDENCE_BLOCKED
    assert decision.promotion_review_eligible is False
    assert decision.reason_codes == (SUMMARY_INELIGIBLE,)


@pytest.mark.parametrize("pairs", [-1, True, 1.5, "100"])
def test_invalid_pair_count_is_a_total_decision(pairs: object) -> None:
    summary = policy_summary(policy_character="a", times=(1.0,))

    decision = evidence_stage(pairs, summary)  # type: ignore[arg-type]

    assert decision.reason_codes == (INVALID_EVIDENCE_COUNT,)
    assert decision.promotion_review_eligible is False


def test_unknown_resources_stay_unknown_in_summary() -> None:
    summary = policy_summary(policy_character="a", times=(1.0, 2.0))

    assert summary.known_cost_usd is None
    assert summary.known_tokens is None


@pytest.mark.parametrize(
    "changes",
    [
        {"quality_floor": [f"check-{index}" for index in range(33)]},
        {"quality_checks": valid_run()["quality_checks"] * 257},  # type: ignore[operator]
        {
            "stage_timings": [{"name": "execution", "duration_s": 1.0, "on_accepted_path": True}]
            * 257
        },
        {
            "interventions": [
                {
                    "kind": "routine",
                    "duration_s": 1.0,
                    "classification_evidence": "",
                }
            ]
            * 65
        },
    ],
)
def test_untrusted_collections_have_explicit_bounds(changes: dict[str, object]) -> None:
    assert evaluate_run(valid_run(**changes)).reason_codes == (MALFORMED_BUNDLE,)


def test_summary_refuses_unbounded_exposure() -> None:
    decision = observed_run(run_id="bounded", policy_character="a", accepted_at_s=20.0)

    summary = summarize_policy((decision,) * 10_001)

    assert summary.eligible is False
    assert summary.reason_codes == (SUMMARY_INELIGIBLE,)


def test_evidence_stage_cannot_exceed_observed_candidate_exposure() -> None:
    summary = policy_summary(policy_character="a", times=(1.0,))

    decision = evidence_stage(100, summary)

    assert decision.stage == EVIDENCE_BLOCKED
    assert decision.reason_codes == (INSUFFICIENT_EXPOSURE,)
