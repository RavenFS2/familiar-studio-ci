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
- ``task_acceptance`` — FS-TASK-ENTITY-01: the task lifecycle state
  machine and the acceptance rules that make ``succeeded`` a fact about
  recorded evidence rather than a state a caller may assert;
- ``council`` — coordinator council composition and debate
  evaluation (blind proposals, preserved dissent, chair decision);
- ``team_blueprint`` — immutable team blueprint versions and their
  compile validation;
- ``startup_protocol`` — the project startup state machine;
- ``council_messaging`` — the peer-send admission kernel for the
  future ``sys_council_send`` (same-tree targeting, exchange caps);
- ``council_roster`` — the roster membership kernel (server-reserved
  seat labels, chair exclusion, debate-stage gate);
- ``startup_chain`` — cross-stage evaluation of one complete startup
  (fingerprint + debate + blueprint) with every inter-stage join
  derived and enforced by code;
- ``checker`` — the ``python -m omnigent.orchestration.checker``
  entry that exposes the stage and chain evaluators to live agents as
  one deterministic gate (``council_messaging`` is consumed by the
  runner dispatch layer, not the CLI).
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
from omnigent.orchestration.council_messaging import (
    CouncilExchangeLedger,
    CouncilSendPolicy,
    CouncilSendRequest,
    SendDecision,
    SessionFacts,
    evaluate_council_send,
    new_exchange_ledger,
    record_allowed_send,
    reset_turn,
)
from omnigent.orchestration.council_roster import (
    RosterDecision,
    evaluate_peer_membership,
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
from omnigent.orchestration.task_acceptance import (
    AcceptanceCheckFact,
    AcceptanceValidation,
    TaskTransitionDecision,
    TaskTransitionRequest,
    evaluate_task_transition,
    validate_acceptance,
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
    "AcceptanceCheckFact",
    "AcceptanceValidation",
    "ArtifactRef",
    "CandidateReceipt",
    "CouncilComposition",
    "CouncilDecisionRecord",
    "CouncilExchangeLedger",
    "CouncilProposal",
    "CouncilRebuttal",
    "CouncilSeat",
    "CouncilSendPolicy",
    "CouncilSendRequest",
    "DeliveryGateDecision",
    "DissentRecord",
    "EvidenceRef",
    "GovernanceCore",
    "ReviewBinding",
    "ReviewReceipt",
    "RosterDecision",
    "RosterSeat",
    "SendDecision",
    "SessionFacts",
    "StartupChainDecision",
    "StartupProtocolRecord",
    "TargetSnapshot",
    "TaskFingerprint",
    "TaskTransitionDecision",
    "TaskTransitionRequest",
    "TeamBlueprint",
    "TierDecision",
    "TransitionDecision",
    "TransitionRecord",
    "advance",
    "compute_artifact_set_digest",
    "derive_orchestration_tier",
    "evaluate_council_debate",
    "evaluate_council_send",
    "evaluate_delivery",
    "evaluate_peer_membership",
    "evaluate_startup_chain",
    "evaluate_task_transition",
    "new_exchange_ledger",
    "new_protocol",
    "record_allowed_send",
    "reset_turn",
    "validate_acceptance",
    "validate_council_composition",
    "validate_team_blueprint",
]
