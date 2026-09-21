"""Pure bottleneck diagnostics and non-actuating shadow policy audits."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields
from typing import Any, cast

from omnigent.orchestration.productivity_objective import ProductivityRun

VALID_SHADOW = "VALID_SHADOW"
INVALID_SHADOW = "INVALID_SHADOW"

MALFORMED_CANDIDATE = "MALFORMED_CANDIDATE"
PROTECTED_AUTHORITY_CHANGE = "PROTECTED_AUTHORITY_CHANGE"
MULTI_AXIS_CANDIDATE = "MULTI_AXIS_CANDIDATE"
REPEAT_OF_REJECTED_CANDIDATE = "REPEAT_OF_REJECTED_CANDIDATE"
NO_CHANGE = "NO_CHANGE"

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
_RISK_CLASSES = frozenset({"low", "medium", "high"})
_BOTTLENECK_KINDS = frozenset(
    {
        "queue_wait",
        "review_wait",
        "integration_wait",
        "rework",
        "idle",
        "discarded_work",
    }
)
_ALLOWED_AXES = (
    "dag_shape_digest",
    "writer_limit",
    "reviewer_limit",
    "route_digest",
    "context_digest",
    "checkpoint_timeout_s",
    "integration_order_digest",
)
_PROTECTED_AXES = (
    "tool_surface_digest",
    "write_scope_digest",
    "delegation_digest",
    "sandbox_digest",
    "admission_digest",
    "approval_digest",
)
_HEX = frozenset("0123456789abcdef")


@dataclass(frozen=True, slots=True)
class Bottleneck:
    kind: str
    duration_s: float
    evidence_refs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PolicyProjection:
    schema_version: int
    dag_shape_digest: str
    writer_limit: int
    reviewer_limit: int
    route_digest: str
    context_digest: str
    checkpoint_timeout_s: float
    integration_order_digest: str
    tool_surface_digest: str
    write_scope_digest: str
    delegation_digest: str
    sandbox_digest: str
    admission_digest: str
    approval_digest: str


@dataclass(frozen=True, slots=True)
class ShadowPolicyCandidate:
    fingerprint: str
    changed_axis: str
    base: PolicyProjection
    candidate: PolicyProjection
    bottleneck: Bottleneck
    applicable_strata: tuple[str, ...]
    risk_classes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CandidateDecision:
    outcome: str
    reason_codes: tuple[str, ...]
    fingerprint: str
    candidate: ShadowPolicyCandidate | None


def _mapping(value: object) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError("mapping required")
    return value


def _int(value: object, *, minimum: int = 0, maximum: int | None = None) -> int:
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        raise TypeError("integer outside range")
    return value


def _number(value: object, *, minimum: float = 0.0, maximum: float | None = None) -> float:
    if type(value) not in {int, float}:
        raise TypeError("number required")
    result = float(cast(int | float, value))
    if not math.isfinite(result) or result < minimum or (maximum is not None and result > maximum):
        raise TypeError("number outside range")
    return result


def _digest(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("digest required")
    if len(value) != 64 or any(character not in _HEX for character in value):
        raise ValueError("invalid digest")
    return value


def _parse_projection(value: object) -> PolicyProjection:
    source = _mapping(value)
    expected = {field.name for field in fields(PolicyProjection)}
    if set(source) != expected:
        raise ValueError("policy projection fields do not match schema")
    schema_version = _int(source["schema_version"], minimum=1)
    if schema_version != 1:
        raise ValueError("unsupported policy schema")
    return PolicyProjection(
        schema_version=schema_version,
        dag_shape_digest=_digest(source["dag_shape_digest"]),
        writer_limit=_int(source["writer_limit"], minimum=1, maximum=128),
        reviewer_limit=_int(source["reviewer_limit"], minimum=1, maximum=128),
        route_digest=_digest(source["route_digest"]),
        context_digest=_digest(source["context_digest"]),
        checkpoint_timeout_s=_number(source["checkpoint_timeout_s"], maximum=86_400),
        integration_order_digest=_digest(source["integration_order_digest"]),
        tool_surface_digest=_digest(source["tool_surface_digest"]),
        write_scope_digest=_digest(source["write_scope_digest"]),
        delegation_digest=_digest(source["delegation_digest"]),
        sandbox_digest=_digest(source["sandbox_digest"]),
        admission_digest=_digest(source["admission_digest"]),
        approval_digest=_digest(source["approval_digest"]),
    )


def _vocabulary(value: object, *, allowed: frozenset[str], label: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or not value:
        raise TypeError(f"{label} sequence required")
    result = tuple(value)
    if not all(isinstance(item, str) and item in allowed for item in result):
        raise ValueError(f"unknown {label}")
    if len(result) != len(set(result)):
        raise ValueError(f"duplicate {label}")
    return tuple(sorted(result))


def _validate_bottleneck(value: object) -> Bottleneck:
    if not isinstance(value, Bottleneck):
        raise TypeError("bottleneck required")
    if value.kind not in _BOTTLENECK_KINDS:
        raise ValueError("unknown bottleneck")
    if _number(value.duration_s) <= 0:
        raise ValueError("positive bottleneck duration required")
    if (
        not value.evidence_refs
        or len(value.evidence_refs) > 32
        or not all(isinstance(item, str) and item for item in value.evidence_refs)
    ):
        raise ValueError("bottleneck evidence required")
    return value


def diagnose_bottlenecks(run: ProductivityRun) -> tuple[Bottleneck, ...]:
    """Return only explicitly observed waste timings in deterministic order."""

    observed = [
        Bottleneck(stage.name, stage.duration_s, (f"stage_timings[{index}]",))
        for index, stage in enumerate(run.stage_timings)
        if stage.name in _BOTTLENECK_KINDS and stage.duration_s > 0
    ]
    return tuple(
        sorted(observed, key=lambda item: (-item.duration_s, item.kind, item.evidence_refs))
    )


def _fingerprint(axis: str, before: object, after: object) -> str:
    encoded = json.dumps(
        {"axis": axis, "before": before, "after": after},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def evaluate_shadow_candidate(
    base_value: object,
    candidate_value: object,
    *,
    bottleneck: Bottleneck,
    applicable_strata: Sequence[str],
    risk_classes: Sequence[str],
    rejected_fingerprints: Sequence[str] = (),
) -> CandidateDecision:
    """Audit a full policy projection and return a non-actuating shadow record."""

    try:
        base = _parse_projection(base_value)
        candidate = _parse_projection(candidate_value)
        observed = _validate_bottleneck(bottleneck)
        strata = _vocabulary(applicable_strata, allowed=_TASK_STRATA, label="task stratum")
        risks = _vocabulary(risk_classes, allowed=_RISK_CLASSES, label="risk class")
        rejected = tuple(rejected_fingerprints)
        for item in rejected:
            _digest(item)
    except Exception:  # noqa: BLE001 - hostile mappings must fail closed at this boundary
        return CandidateDecision(INVALID_SHADOW, (MALFORMED_CANDIDATE,), "", None)

    protected = [
        axis for axis in _PROTECTED_AXES if getattr(base, axis) != getattr(candidate, axis)
    ]
    if protected:
        return CandidateDecision(INVALID_SHADOW, (PROTECTED_AUTHORITY_CHANGE,), "", None)
    changed = [axis for axis in _ALLOWED_AXES if getattr(base, axis) != getattr(candidate, axis)]
    if not changed:
        return CandidateDecision(INVALID_SHADOW, (NO_CHANGE,), "", None)
    if len(changed) != 1:
        return CandidateDecision(INVALID_SHADOW, (MULTI_AXIS_CANDIDATE,), "", None)
    axis = changed[0]
    fingerprint = _fingerprint(axis, getattr(base, axis), getattr(candidate, axis))
    if fingerprint in rejected:
        return CandidateDecision(
            INVALID_SHADOW, (REPEAT_OF_REJECTED_CANDIDATE,), fingerprint, None
        )
    proposal = ShadowPolicyCandidate(
        fingerprint=fingerprint,
        changed_axis=axis,
        base=base,
        candidate=candidate,
        bottleneck=observed,
        applicable_strata=strata,
        risk_classes=risks,
    )
    return CandidateDecision(VALID_SHADOW, (), fingerprint, proposal)
