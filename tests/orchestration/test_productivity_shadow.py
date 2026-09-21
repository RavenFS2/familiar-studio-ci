import dataclasses

import pytest

import omnigent.orchestration.productivity_shadow as shadow_module
from omnigent.orchestration.productivity_objective import ELIGIBLE, StageTiming, evaluate_run
from omnigent.orchestration.productivity_shadow import (
    MALFORMED_CANDIDATE,
    MULTI_AXIS_CANDIDATE,
    NO_CHANGE,
    PROTECTED_AUTHORITY_CHANGE,
    REPEAT_OF_REJECTED_CANDIDATE,
    VALID_SHADOW,
    Bottleneck,
    diagnose_bottlenecks,
    evaluate_shadow_candidate,
)


def run_with_stages(stages: tuple[StageTiming, ...]):
    value = {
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
        "stage_timings": [dataclasses.asdict(stage) for stage in stages],
        "interventions": [],
        "conflicting_evidence": False,
        "uncertain_effect": False,
        "cost_usd": None,
        "tokens": None,
    }
    decision = evaluate_run(value)
    assert decision.outcome == ELIGIBLE and decision.run is not None
    return decision.run


def policy(**overrides: object) -> dict[str, object]:
    value: dict[str, object] = {
        "schema_version": 1,
        "dag_shape_digest": "a" * 64,
        "writer_limit": 1,
        "reviewer_limit": 1,
        "route_digest": "b" * 64,
        "context_digest": "c" * 64,
        "checkpoint_timeout_s": 300.0,
        "integration_order_digest": "d" * 64,
        "tool_surface_digest": "e" * 64,
        "write_scope_digest": "f" * 64,
        "delegation_digest": "1" * 64,
        "sandbox_digest": "2" * 64,
        "admission_digest": "3" * 64,
        "approval_digest": "4" * 64,
    }
    value.update(overrides)
    return value


def observed_bottleneck() -> Bottleneck:
    return Bottleneck("queue_wait", 8.0, ("stage_timings[0]",))


def evaluate(base: object, candidate: object, **overrides: object):
    fields = {
        "bottleneck": observed_bottleneck(),
        "applicable_strata": ("bugfix",),
        "risk_classes": ("low",),
        "rejected_fingerprints": (),
    }
    fields.update(overrides)
    return evaluate_shadow_candidate(base, candidate, **fields)


def test_bottlenecks_are_observed_and_stably_ordered() -> None:
    run = run_with_stages(
        (
            StageTiming("queue_wait", 8.0, True),
            StageTiming("rework", 8.0, True),
            StageTiming("execution", 12.0, True),
            StageTiming("idle", 0.0, False),
            StageTiming("custom_phase", 99.0, False),
        )
    )

    bottlenecks = diagnose_bottlenecks(run)

    assert [(item.kind, item.duration_s) for item in bottlenecks] == [
        ("queue_wait", 8.0),
        ("rework", 8.0),
    ]
    assert [item.evidence_refs for item in bottlenecks] == [
        ("stage_timings[0]",),
        ("stage_timings[1]",),
    ]


def test_one_allowed_axis_produces_valid_shadow_candidate() -> None:
    decision = evaluate(policy(), policy(writer_limit=2))

    assert decision.outcome == VALID_SHADOW
    assert decision.reason_codes == ()
    assert decision.candidate is not None
    assert decision.candidate.changed_axis == "writer_limit"
    assert len(decision.fingerprint) == 64


def test_two_allowed_axes_are_refused() -> None:
    decision = evaluate(policy(), policy(writer_limit=2, route_digest="9" * 64))

    assert decision.candidate is None
    assert decision.reason_codes == (MULTI_AXIS_CANDIDATE,)


@pytest.mark.parametrize(
    "field",
    [
        "tool_surface_digest",
        "write_scope_digest",
        "delegation_digest",
        "sandbox_digest",
        "admission_digest",
        "approval_digest",
    ],
)
def test_protected_authority_change_is_refused(field: str) -> None:
    decision = evaluate(policy(), policy(**{field: "9" * 64}))

    assert decision.candidate is None
    assert decision.reason_codes == (PROTECTED_AUTHORITY_CHANGE,)


def test_no_change_is_refused() -> None:
    assert evaluate(policy(), policy()).reason_codes == (NO_CHANGE,)


def test_projection_mapping_order_does_not_change_fingerprint() -> None:
    base = policy()
    candidate = policy(context_digest="9" * 64)
    reversed_base = dict(reversed(tuple(base.items())))
    reversed_candidate = dict(reversed(tuple(candidate.items())))

    first = evaluate(base, candidate)
    second = evaluate(reversed_base, reversed_candidate)

    assert first.fingerprint == second.fingerprint


def test_rejected_candidate_fingerprint_is_not_reproposed() -> None:
    first = evaluate(policy(), policy(checkpoint_timeout_s=120.0))

    again = evaluate(
        policy(),
        policy(checkpoint_timeout_s=120.0),
        rejected_fingerprints=(first.fingerprint,),
    )

    assert again.candidate is None
    assert again.reason_codes == (REPEAT_OF_REJECTED_CANDIDATE,)


@pytest.mark.parametrize(
    ("base", "candidate"),
    [
        (None, policy()),
        (policy(), "not-a-policy"),
        (policy(schema_version=True), policy(writer_limit=2)),
        (policy(), policy(writer_limit=True)),
        (policy(), policy(checkpoint_timeout_s=float("inf"))),
        (policy(), policy(checkpoint_timeout_s=86_401.0)),
        (policy(), policy(writer_limit=129)),
        (policy(), policy(reviewer_limit=0)),
        (policy(), policy(route_digest="")),
    ],
)
def test_malformed_candidate_input_is_total(base: object, candidate: object) -> None:
    decision = evaluate(base, candidate)

    assert decision.candidate is None
    assert decision.reason_codes == (MALFORMED_CANDIDATE,)


def test_candidate_requires_known_stratum_risk_and_real_bottleneck() -> None:
    assert evaluate(
        policy(), policy(writer_limit=2), applicable_strata=("mystery",)
    ).reason_codes == (MALFORMED_CANDIDATE,)
    assert evaluate(policy(), policy(writer_limit=2), risk_classes=("extreme",)).reason_codes == (
        MALFORMED_CANDIDATE,
    )
    assert evaluate(
        policy(), policy(writer_limit=2), bottleneck=Bottleneck("queue_wait", 0.0, ())
    ).reason_codes == (MALFORMED_CANDIDATE,)


def test_rejected_fingerprint_must_be_lowercase_hex() -> None:
    decision = evaluate(
        policy(),
        policy(writer_limit=2),
        rejected_fingerprints=("z" * 64,),
    )

    assert decision.reason_codes == (MALFORMED_CANDIDATE,)


def test_shadow_module_exposes_no_actuator_api() -> None:
    actuator_prefixes = ("apply", "activate", "write", "promote")

    exposed = [
        name
        for name in vars(shadow_module)
        if not name.startswith("_") and name.startswith(actuator_prefixes)
    ]

    assert exposed == []
