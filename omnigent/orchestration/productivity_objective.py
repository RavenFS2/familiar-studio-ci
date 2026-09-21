"""Pure, fail-closed productivity evidence contracts and objective gates."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from statistics import median
from typing import Any, cast

ELIGIBLE = "ELIGIBLE"
INELIGIBLE = "INELIGIBLE"

MALFORMED_BUNDLE = "MALFORMED_BUNDLE"
INELIGIBLE_EVIDENCE = "INELIGIBLE_EVIDENCE"
PROVENANCE_MISMATCH = "PROVENANCE_MISMATCH"
MODEL_SELECTION_UNVERIFIED = "MODEL_SELECTION_UNVERIFIED"
MODEL_SELECTION_MISMATCH = "MODEL_SELECTION_MISMATCH"
QUALITY_FLOOR_FAILED = "QUALITY_FLOOR_FAILED"
ROUTINE_USER_INTERVENTION = "ROUTINE_USER_INTERVENTION"
CONFLICTING_EVIDENCE = "CONFLICTING_EVIDENCE"
UNCERTAIN_EFFECT = "UNCERTAIN_EFFECT"
RUN_NOT_ACCEPTED = "RUN_NOT_ACCEPTED"

COMPARISON_VALID = "COMPARISON_VALID"
COMPARISON_INVALID = "COMPARISON_INVALID"
BASE = "base"
CANDIDATE = "candidate"
TIE = "tie"

DUPLICATE_RUN = "DUPLICATE_RUN"
MIXED_POLICY = "MIXED_POLICY"
MIXED_STRATUM = "MIXED_STRATUM"
SUMMARY_INELIGIBLE = "SUMMARY_INELIGIBLE"
INVALID_EVIDENCE_COUNT = "INVALID_EVIDENCE_COUNT"
INSUFFICIENT_EXPOSURE = "INSUFFICIENT_EXPOSURE"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
SMOKE_EVIDENCE = "SMOKE_EVIDENCE"
MEDIAN_EVIDENCE = "MEDIAN_EVIDENCE"
PROMOTION_REVIEW_ELIGIBLE = "PROMOTION_REVIEW_ELIGIBLE"
EVIDENCE_BLOCKED = "EVIDENCE_BLOCKED"

_REASON_ORDER = (
    MALFORMED_BUNDLE,
    PROVENANCE_MISMATCH,
    MODEL_SELECTION_UNVERIFIED,
    MODEL_SELECTION_MISMATCH,
    INELIGIBLE_EVIDENCE,
    QUALITY_FLOOR_FAILED,
    ROUTINE_USER_INTERVENTION,
    CONFLICTING_EVIDENCE,
    UNCERTAIN_EFFECT,
    RUN_NOT_ACCEPTED,
)
_TASK_STRATA = frozenset(
    {
        "bugfix",
        "feature",
        "refactor",
        "ui",
        "research_integration",
        "long_horizon_project",
        "other",
    }
)
_TERMINAL_STATES = frozenset({"accepted", "failed", "rejected", "stalled", "uncertain"})
_INTERVENTION_KINDS = frozenset({"routine", "serious"})
_HEX = frozenset("0123456789abcdef")


@dataclass(frozen=True, slots=True)
class QualityCheck:
    check_id: str
    predicate_id: str
    task_id: str
    attempt: int
    artifact_digest: str
    passed: bool
    evidence_scope: str


@dataclass(frozen=True, slots=True)
class StageTiming:
    name: str
    duration_s: float
    on_accepted_path: bool


@dataclass(frozen=True, slots=True)
class Intervention:
    kind: str
    duration_s: float
    classification_evidence: str


@dataclass(frozen=True, slots=True)
class ProductivityRun:
    schema_version: int
    run_id: str
    task_stratum: str
    task_id: str
    attempt: int
    contract_digest: str
    graph_digest: str
    policy_digest: str
    starting_revision: str
    source_revision: str
    package_revision: str | None
    live_revision: str | None
    artifact_digest: str
    requested_model: str
    observed_provider: str | None
    observed_model: str | None
    terminal_state: str
    accepted: bool
    evidence_scope: str
    quality_floor: tuple[str, ...]
    quality_checks: tuple[QualityCheck, ...]
    contract_frozen_s: float
    observed_until_s: float
    accepted_at_s: float | None
    stage_timings: tuple[StageTiming, ...]
    interventions: tuple[Intervention, ...]
    conflicting_evidence: bool
    uncertain_effect: bool
    cost_usd: float | None
    tokens: int | None


@dataclass(frozen=True, slots=True)
class RunDecision:
    outcome: str
    reason_codes: tuple[str, ...]
    run: ProductivityRun | None
    time_to_accepted_s: float | None


@dataclass(frozen=True, slots=True)
class PolicySummary:
    policy_digest: str
    task_stratum: str
    exposure: int
    accepted: int
    eligible: bool
    p95_time_to_accepted_s: float | None
    median_time_to_accepted_s: float | None
    reason_codes: tuple[str, ...]
    known_cost_usd: float | None
    known_tokens: int | None


@dataclass(frozen=True, slots=True)
class ComparisonDecision:
    outcome: str
    preferred: str | None
    reason_codes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class EvidenceDecision:
    stage: str
    promotion_review_eligible: bool
    reason_codes: tuple[str, ...]


def _mapping(value: object) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError("mapping required")
    return value


def _str(value: object, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value):
        raise TypeError("string required")
    return value


def _optional_str(value: object) -> str | None:
    if value is None:
        return None
    return _str(value)


def _bool(value: object) -> bool:
    if type(value) is not bool:
        raise TypeError("bool required")
    return value


def _int(value: object, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise TypeError("integer outside range")
    return value


def _number(value: object, *, minimum: float = 0.0) -> float:
    if type(value) not in {int, float}:
        raise TypeError("number required")
    result = float(cast(int | float, value))
    if not math.isfinite(result) or result < minimum:
        raise TypeError("number outside range")
    return result


def _optional_number(value: object) -> float | None:
    return None if value is None else _number(value)


def _optional_int(value: object) -> int | None:
    return None if value is None else _int(value)


def _sequence(value: object, *, maximum: int) -> tuple[Any, ...]:
    if not isinstance(value, (list, tuple)):
        raise TypeError("sequence required")
    if len(value) > maximum:
        raise ValueError("sequence exceeds bound")
    return tuple(value)


def _parse_quality_check(value: object) -> QualityCheck:
    source = _mapping(value)
    return QualityCheck(
        check_id=_str(source["check_id"]),
        predicate_id=_str(source["predicate_id"]),
        task_id=_str(source["task_id"]),
        attempt=_int(source["attempt"], minimum=1),
        artifact_digest=_str(source["artifact_digest"], allow_empty=True),
        passed=_bool(source["passed"]),
        evidence_scope=_str(source["evidence_scope"]),
    )


def _parse_stage(value: object) -> StageTiming:
    source = _mapping(value)
    return StageTiming(
        name=_str(source["name"]),
        duration_s=_number(source["duration_s"]),
        on_accepted_path=_bool(source["on_accepted_path"]),
    )


def _parse_intervention(value: object) -> Intervention:
    source = _mapping(value)
    kind = _str(source["kind"])
    if kind not in _INTERVENTION_KINDS:
        raise ValueError("unknown intervention kind")
    evidence = _str(source["classification_evidence"], allow_empty=True)
    if kind == "serious" and not evidence:
        raise ValueError("serious intervention requires classification evidence")
    return Intervention(
        kind=kind,
        duration_s=_number(source["duration_s"]),
        classification_evidence=evidence,
    )


def _parse_run(value: object) -> ProductivityRun:
    source = _mapping(value)
    schema_version = _int(source["schema_version"], minimum=1)
    if schema_version != 1:
        raise ValueError("unsupported schema")
    task_stratum = _str(source["task_stratum"])
    terminal_state = _str(source["terminal_state"])
    if task_stratum not in _TASK_STRATA or terminal_state not in _TERMINAL_STATES:
        raise ValueError("unsupported vocabulary")
    quality_floor = tuple(_str(item) for item in _sequence(source["quality_floor"], maximum=32))
    if not quality_floor or len(set(quality_floor)) != len(quality_floor):
        raise ValueError("quality floor must be unique and non-empty")
    quality_checks = tuple(
        _parse_quality_check(item) for item in _sequence(source["quality_checks"], maximum=256)
    )
    if len({check.check_id for check in quality_checks}) != len(quality_checks):
        raise ValueError("duplicate quality check")
    accepted = _bool(source["accepted"])
    accepted_at = None if source["accepted_at_s"] is None else _number(source["accepted_at_s"])
    frozen = _number(source["contract_frozen_s"])
    observed_until = _number(source["observed_until_s"])
    if observed_until < frozen:
        raise ValueError("invalid timeline")
    if accepted:
        if terminal_state != "accepted" or accepted_at is None:
            raise ValueError("accepted run lacks accepted terminal")
        if not frozen <= accepted_at <= observed_until:
            raise ValueError("accepted time outside observation")
    elif terminal_state == "accepted" or accepted_at is not None:
        raise ValueError("nonaccepted run claims acceptance")
    return ProductivityRun(
        schema_version=schema_version,
        run_id=_str(source["run_id"]),
        task_stratum=task_stratum,
        task_id=_str(source["task_id"]),
        attempt=_int(source["attempt"], minimum=1),
        contract_digest=_str(source["contract_digest"], allow_empty=True),
        graph_digest=_str(source["graph_digest"], allow_empty=True),
        policy_digest=_str(source["policy_digest"], allow_empty=True),
        starting_revision=_str(source["starting_revision"], allow_empty=True),
        source_revision=_str(source["source_revision"], allow_empty=True),
        package_revision=_optional_str(source["package_revision"]),
        live_revision=_optional_str(source["live_revision"]),
        artifact_digest=_str(source["artifact_digest"], allow_empty=True),
        requested_model=_str(source["requested_model"], allow_empty=True),
        observed_provider=_optional_str(source["observed_provider"]),
        observed_model=_optional_str(source["observed_model"]),
        terminal_state=terminal_state,
        accepted=accepted,
        evidence_scope=_str(source["evidence_scope"]),
        quality_floor=quality_floor,
        quality_checks=quality_checks,
        contract_frozen_s=frozen,
        observed_until_s=observed_until,
        accepted_at_s=accepted_at,
        stage_timings=tuple(
            _parse_stage(item) for item in _sequence(source["stage_timings"], maximum=256)
        ),
        interventions=tuple(
            _parse_intervention(item) for item in _sequence(source["interventions"], maximum=64)
        ),
        conflicting_evidence=_bool(source["conflicting_evidence"]),
        uncertain_effect=_bool(source["uncertain_effect"]),
        cost_usd=_optional_number(source["cost_usd"]),
        tokens=_optional_int(source["tokens"]),
    )


def _is_digest(value: str) -> bool:
    return len(value) == 64 and all(character in _HEX for character in value)


def _ordered(reasons: set[str]) -> tuple[str, ...]:
    return tuple(reason for reason in _REASON_ORDER if reason in reasons)


def _quality_passes(run: ProductivityRun) -> bool:
    for predicate in run.quality_floor:
        matching = [check for check in run.quality_checks if check.predicate_id == predicate]
        if not matching:
            return False
        if not all(
            check.passed
            and check.task_id == run.task_id
            and check.attempt == run.attempt
            and check.artifact_digest == run.artifact_digest
            and check.evidence_scope == "platform_observed"
            for check in matching
        ):
            return False
    return True


def evaluate_run(value: object) -> RunDecision:
    """Normalize a run and apply provenance, quality, and autonomy gates."""

    try:
        run = _parse_run(value)
    except Exception:  # noqa: BLE001 - hostile mappings must fail closed at this boundary
        return RunDecision(INELIGIBLE, (MALFORMED_BUNDLE,), None, None)

    reasons: set[str] = set()
    provenance = (
        run.contract_digest,
        run.graph_digest,
        run.policy_digest,
        run.artifact_digest,
    )
    if not all(_is_digest(item) for item in provenance):
        reasons.add(PROVENANCE_MISMATCH)
    if not run.starting_revision or not run.source_revision:
        reasons.add(PROVENANCE_MISMATCH)
    if run.requested_model and (not run.observed_provider or not run.observed_model):
        reasons.add(MODEL_SELECTION_UNVERIFIED)
    elif run.requested_model and run.observed_model != run.requested_model:
        reasons.add(MODEL_SELECTION_MISMATCH)
    if run.evidence_scope != "platform_observed":
        reasons.add(INELIGIBLE_EVIDENCE)
    if not _quality_passes(run):
        reasons.add(QUALITY_FLOOR_FAILED)
    if any(item.kind == "routine" for item in run.interventions):
        reasons.add(ROUTINE_USER_INTERVENTION)
    if run.conflicting_evidence:
        reasons.add(CONFLICTING_EVIDENCE)
    if run.uncertain_effect:
        reasons.add(UNCERTAIN_EFFECT)
    if not run.accepted:
        reasons.add(RUN_NOT_ACCEPTED)
    ordered = _ordered(reasons)
    elapsed = run.accepted_at_s - run.contract_frozen_s if run.accepted_at_s is not None else None
    return RunDecision(ELIGIBLE if not ordered else INELIGIBLE, ordered, run, elapsed)


def _nearest_rank_p95(values: tuple[float, ...]) -> float:
    ordered = sorted(values)
    return ordered[math.ceil(0.95 * len(ordered)) - 1]


def summarize_policy(decisions: object) -> PolicySummary:
    """Retain all exposure and summarize only an all-eligible policy cohort."""

    try:
        if not isinstance(decisions, (list, tuple)) or not decisions or len(decisions) > 10_000:
            raise TypeError("non-empty decision sequence required")
        typed = tuple(decisions)
        if not all(isinstance(item, RunDecision) for item in typed):
            raise TypeError("run decisions required")
        runs = tuple(item.run for item in typed if item.run is not None)
        policy_digests = {run.policy_digest for run in runs}
        strata = {run.task_stratum for run in runs}
        run_ids = [run.run_id for run in runs]
        reasons: list[str] = []
        if len(run_ids) != len(set(run_ids)):
            reasons.append(DUPLICATE_RUN)
        if len(policy_digests) != 1:
            reasons.append(MIXED_POLICY)
        if len(strata) != 1:
            reasons.append(MIXED_STRATUM)
        all_eligible = len(runs) == len(typed) and all(
            item.outcome == ELIGIBLE and item.run is not None and item.run.accepted
            for item in typed
        )
        eligible = all_eligible and not reasons
        if not eligible:
            reasons.append(SUMMARY_INELIGIBLE)
        times = tuple(
            item.time_to_accepted_s for item in typed if item.time_to_accepted_s is not None
        )
        complete_times = tuple(float(value) for value in times) if eligible else ()
        costs = tuple(run.cost_usd for run in runs)
        tokens = tuple(run.tokens for run in runs)
        return PolicySummary(
            policy_digest=next(iter(policy_digests)) if len(policy_digests) == 1 else "",
            task_stratum=next(iter(strata)) if len(strata) == 1 else "",
            exposure=len(typed),
            accepted=sum(bool(run.accepted) for run in runs),
            eligible=eligible,
            p95_time_to_accepted_s=(_nearest_rank_p95(complete_times) if complete_times else None),
            median_time_to_accepted_s=(median(complete_times) if complete_times else None),
            reason_codes=tuple(dict.fromkeys(reasons)),
            known_cost_usd=(
                sum(float(value) for value in costs)
                if len(costs) == len(typed) and all(value is not None for value in costs)
                else None
            ),
            known_tokens=(
                sum(int(value) for value in tokens)
                if len(tokens) == len(typed) and all(value is not None for value in tokens)
                else None
            ),
        )
    except Exception:  # noqa: BLE001 - total boundary for hostile sequences
        return PolicySummary("", "", 0, 0, False, None, None, (SUMMARY_INELIGIBLE,), None, None)


def compare_policy_summaries(base: PolicySummary, candidate: PolicySummary) -> ComparisonDecision:
    """Order eligible policies by p95, then median; ignore resource diagnostics."""

    if base.task_stratum != candidate.task_stratum:
        return ComparisonDecision(COMPARISON_INVALID, None, (MIXED_STRATUM,))
    if (
        not base.eligible
        or not candidate.eligible
        or base.p95_time_to_accepted_s is None
        or candidate.p95_time_to_accepted_s is None
        or base.median_time_to_accepted_s is None
        or candidate.median_time_to_accepted_s is None
    ):
        return ComparisonDecision(COMPARISON_INVALID, None, (SUMMARY_INELIGIBLE,))
    base_order = (base.p95_time_to_accepted_s, base.median_time_to_accepted_s)
    candidate_order = (
        candidate.p95_time_to_accepted_s,
        candidate.median_time_to_accepted_s,
    )
    preferred = CANDIDATE if candidate_order < base_order else BASE
    if candidate_order == base_order:
        preferred = TIE
    return ComparisonDecision(COMPARISON_VALID, preferred, ())


def evidence_stage(complete_pairs: object, candidate: PolicySummary) -> EvidenceDecision:
    """Return the predeclared evidence stage without activating a policy."""

    if type(complete_pairs) is not int or complete_pairs < 0:
        return EvidenceDecision(INSUFFICIENT_EVIDENCE, False, (INVALID_EVIDENCE_COUNT,))
    if not isinstance(candidate, PolicySummary) or not candidate.eligible:
        return EvidenceDecision(EVIDENCE_BLOCKED, False, (SUMMARY_INELIGIBLE,))
    if candidate.exposure < complete_pairs:
        return EvidenceDecision(EVIDENCE_BLOCKED, False, (INSUFFICIENT_EXPOSURE,))
    if complete_pairs >= 100:
        return EvidenceDecision(PROMOTION_REVIEW_ELIGIBLE, True, ())
    if complete_pairs >= 30:
        return EvidenceDecision(MEDIAN_EVIDENCE, False, ())
    if complete_pairs >= 10:
        return EvidenceDecision(SMOKE_EVIDENCE, False, ())
    return EvidenceDecision(INSUFFICIENT_EVIDENCE, False, ())
