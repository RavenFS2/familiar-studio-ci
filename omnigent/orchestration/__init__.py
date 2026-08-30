"""
``omnigent.orchestration`` — deterministic, fail-closed orchestration
evaluators.

Pure, side-effect-free evaluation types and functions only. No
persistence, network, subprocess, Git, or runner-wiring code lives
here. Modules:

- ``artifact_bound_delivery_gate`` — FS-OMNI-10: is a reviewed
  candidate ready for human merge?
- ``task_fingerprint`` — task fingerprint → orchestration tier and
  coordinator-team sizing;
- ``council`` — coordinator council composition and debate
  evaluation (blind proposals, preserved dissent, chair decision);
- ``team_blueprint`` — immutable team blueprint versions and their
  compile validation;
- ``startup_protocol`` — the project startup state machine;
- ``startup_chain`` — cross-stage evaluation of one complete startup
  (fingerprint + debate + blueprint) with every inter-stage join
  derived and enforced by code;
- ``checker`` — the ``python -m omnigent.orchestration.checker``
  entry that exposes all of the above to live agents as one
  deterministic gate.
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
from omnigent.orchestration.council import (
    CouncilComposition,
    CouncilDecisionRecord,
    CouncilProposal,
    CouncilRebuttal,
    CouncilSeat,
    DissentRecord,
    evaluate_council_debate,
    validate_council_composition,
)
from omnigent.orchestration.startup_chain import (
    StartupChainDecision,
    evaluate_startup_chain,
)
from omnigent.orchestration.startup_protocol import (
    StartupProtocolRecord,
    TransitionDecision,
    TransitionRecord,
    advance,
    new_protocol,
)
from omnigent.orchestration.task_fingerprint import (
    GovernanceCore,
    TaskFingerprint,
    TierDecision,
    derive_orchestration_tier,
)
from omnigent.orchestration.team_blueprint import (
    ReviewBinding,
    RosterSeat,
    TeamBlueprint,
    validate_team_blueprint,
)

__all__ = [
    "NOT_READY",
    "READY_FOR_HUMAN_MERGE",
    "ArtifactRef",
    "CandidateReceipt",
    "CouncilComposition",
    "CouncilDecisionRecord",
    "CouncilProposal",
    "CouncilRebuttal",
    "CouncilSeat",
    "DeliveryGateDecision",
    "DissentRecord",
    "EvidenceRef",
    "GovernanceCore",
    "ReviewBinding",
    "ReviewReceipt",
    "RosterSeat",
    "StartupChainDecision",
    "StartupProtocolRecord",
    "TargetSnapshot",
    "TaskFingerprint",
    "TeamBlueprint",
    "TierDecision",
    "TransitionDecision",
    "TransitionRecord",
    "advance",
    "compute_artifact_set_digest",
    "derive_orchestration_tier",
    "evaluate_council_debate",
    "evaluate_delivery",
    "evaluate_startup_chain",
    "new_protocol",
    "validate_council_composition",
    "validate_team_blueprint",
]
