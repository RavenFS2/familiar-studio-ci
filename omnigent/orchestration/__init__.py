"""
``omnigent.orchestration`` — deterministic, fail-closed orchestration
evaluators.

FS-OMNI-10 scope only: pure, side-effect-free evaluation types and
functions. No persistence, network, subprocess, Git, or runner-wiring
code lives here; see ``artifact_bound_delivery_gate`` for the scope
this package's first evaluator does and does not cover.
"""

from __future__ import annotations

from omnigent.orchestration.artifact_bound_delivery_gate import (
    NOT_READY,
    READY_FOR_HUMAN_MERGE,
    ArtifactRef,
    CandidateReceipt,
    DeliveryGateDecision,
    EvidenceRef,
    ReviewReceipt,
    TargetSnapshot,
    compute_artifact_set_digest,
    evaluate_delivery,
)

__all__ = [
    "NOT_READY",
    "READY_FOR_HUMAN_MERGE",
    "ArtifactRef",
    "CandidateReceipt",
    "DeliveryGateDecision",
    "EvidenceRef",
    "ReviewReceipt",
    "TargetSnapshot",
    "compute_artifact_set_digest",
    "evaluate_delivery",
]
