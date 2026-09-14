"""
Cross-stage startup chain evaluation.

The per-stage evaluators in this package validate one receipt at a
time, which leaves one deliberate seam: the *join* between stages. A
chair could fingerprint a task as an orchestrated project and then
hand the debate gate a council sized for a chat, simply by omitting
the governance-core minima from the debate payload. The independent
review of this package's first slice flagged exactly that seam.

:func:`evaluate_startup_chain` closes it deterministically: given the
fingerprint, the full debate transcript, and the blueprint for one
startup, it derives the tier itself, feeds the derived governance core
into the debate gate (the chair cannot forget what it never types),
bounds the council size by the core's expansion maxima, and requires
the blueprint to declare the same tier the fingerprint derived.
Chair-supplied minima are ignored here on purpose: the chain trusts
only what it derives.

Like everything in this package it is pure, total, and fail-closed —
one function call, no I/O, equal inputs give equal decisions.

Chain reason codes, in canonical priority order (per-stage detail is
carried in the decision's ``fingerprint_reason_codes`` /
``debate_reason_codes`` / ``blueprint_reason_codes``):

1. ``MALFORMED_CHAIN_INPUT`` — reported alone.
2. ``FINGERPRINT_INVALID`` — reported alone: no later stage can be
   judged against an invalid fingerprint.
3. ``TIER_SOLO_NO_COUNCIL`` — the fingerprint says solo; convening a
   council (or compiling a team blueprint) for it is a protocol error.
4. ``COUNCIL_BELOW_GOVERNANCE_CORE``
5. ``COUNCIL_EXCEEDS_GOVERNANCE_CORE``
6. ``DEBATE_INVALID``
7. ``TIER_MISMATCH``
8. ``BLUEPRINT_INVALID``
9. ``DIVERSITY_UNAVAILABLE`` — the only code that degrades instead of
   invalidating, mirroring the council evaluators: a :data:`DEGRADED`
   chain always carries it, so "empty ``reason_codes``" means
   :data:`VALID` here exactly as everywhere else in this package.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from omnigent.orchestration.council import (
    DEGRADED as _DEBATE_DEGRADED,
)
from omnigent.orchestration.council import (
    DIVERSITY_UNAVAILABLE,
    SEAT_ARCHITECT,
    SEAT_LEAD,
    CouncilComposition,
    CouncilDecisionRecord,
    CouncilProposal,
    CouncilRebuttal,
    evaluate_council_debate,
)
from omnigent.orchestration.council import (
    VALID as _DEBATE_VALID_OUTCOME,
)
from omnigent.orchestration.task_fingerprint import (
    TIER_SOLO,
    TaskFingerprint,
    derive_orchestration_tier,
)
from omnigent.orchestration.team_blueprint import (
    TeamBlueprint,
    validate_team_blueprint,
)

# ── Outcomes ─────────────────────────────────────────────────────

VALID = "VALID"
DEGRADED = "DEGRADED"
INVALID = "INVALID"

# ── Reason codes ─────────────────────────────────────────────────

MALFORMED_CHAIN_INPUT = "MALFORMED_CHAIN_INPUT"
FINGERPRINT_INVALID = "FINGERPRINT_INVALID"
TIER_SOLO_NO_COUNCIL = "TIER_SOLO_NO_COUNCIL"
COUNCIL_BELOW_GOVERNANCE_CORE = "COUNCIL_BELOW_GOVERNANCE_CORE"
COUNCIL_EXCEEDS_GOVERNANCE_CORE = "COUNCIL_EXCEEDS_GOVERNANCE_CORE"
DEBATE_INVALID = "DEBATE_INVALID"
TIER_MISMATCH = "TIER_MISMATCH"
BLUEPRINT_INVALID = "BLUEPRINT_INVALID"

_REASON_CODE_ORDER: tuple[str, ...] = (
    MALFORMED_CHAIN_INPUT,
    FINGERPRINT_INVALID,
    TIER_SOLO_NO_COUNCIL,
    COUNCIL_BELOW_GOVERNANCE_CORE,
    COUNCIL_EXCEEDS_GOVERNANCE_CORE,
    DEBATE_INVALID,
    TIER_MISMATCH,
    BLUEPRINT_INVALID,
    DIVERSITY_UNAVAILABLE,
)


@dataclass(frozen=True, slots=True)
class StartupChainDecision:
    """
    The outcome of one :func:`evaluate_startup_chain` call.

    :param outcome: :data:`VALID`, :data:`DEGRADED` (every stage holds
        but the council could not be cross-family because only one
        strong provider family was available), or :data:`INVALID`.
    :param reason_codes: Chain-level findings in canonical priority
        order. Empty exactly when ``outcome`` is :data:`VALID`; a
        :data:`DEGRADED` decision carries exactly
        ``(DIVERSITY_UNAVAILABLE,)``.
    :param tier: The tier the fingerprint derived, or ``None`` when
        the fingerprint itself was invalid.
    :param fingerprint_reason_codes: The fingerprint evaluator's own
        reason codes, echoed when :data:`FINGERPRINT_INVALID` is
        reported.
    :param debate_reason_codes: The debate gate's own reason codes,
        echoed for diagnosis (including :data:`DIVERSITY_UNAVAILABLE`
        on a degraded council).
    :param blueprint_reason_codes: The blueprint gate's own reason
        codes, echoed when :data:`BLUEPRINT_INVALID` is reported.
    """

    outcome: str
    reason_codes: tuple[str, ...]
    tier: str | None
    fingerprint_reason_codes: tuple[str, ...]
    debate_reason_codes: tuple[str, ...]
    blueprint_reason_codes: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason_codes", tuple(self.reason_codes))
        object.__setattr__(self, "fingerprint_reason_codes", tuple(self.fingerprint_reason_codes))
        object.__setattr__(self, "debate_reason_codes", tuple(self.debate_reason_codes))
        object.__setattr__(self, "blueprint_reason_codes", tuple(self.blueprint_reason_codes))


def _invalid(
    codes: Sequence[str] | set[str],
    tier: str | None = None,
    fingerprint_codes: Sequence[str] = (),
    debate_codes: Sequence[str] = (),
    blueprint_codes: Sequence[str] = (),
) -> StartupChainDecision:
    ordered = tuple(code for code in _REASON_CODE_ORDER if code in set(codes))
    return StartupChainDecision(
        outcome=INVALID,
        reason_codes=ordered,
        tier=tier,
        fingerprint_reason_codes=tuple(fingerprint_codes),
        debate_reason_codes=tuple(debate_codes),
        blueprint_reason_codes=tuple(blueprint_codes),
    )


def _evaluate(
    fingerprint: TaskFingerprint,
    composition: CouncilComposition,
    proposals: Sequence[CouncilProposal],
    rebuttals: Sequence[CouncilRebuttal],
    decision: CouncilDecisionRecord,
    blueprint: TeamBlueprint,
) -> StartupChainDecision:
    tier_decision = derive_orchestration_tier(fingerprint)
    if tier_decision.tier is None or tier_decision.governance_core is None:
        return _invalid((FINGERPRINT_INVALID,), fingerprint_codes=tier_decision.reason_codes)
    tier = tier_decision.tier
    core = tier_decision.governance_core

    if tier == TIER_SOLO:
        # A solo task has no council and no team blueprint; running the
        # startup protocol for it is itself the violation.
        return _invalid((TIER_SOLO_NO_COUNCIL,), tier=tier)

    codes: set[str] = set()

    leads = sum(1 for seat in composition.seats if seat.role == SEAT_LEAD)
    architects = sum(1 for seat in composition.seats if seat.role == SEAT_ARCHITECT)
    # Bounds are chain rules in their own right, independent of how the
    # debate gate happens to classify the same composition.
    if leads < core.leads or architects < core.architects:
        codes.add(COUNCIL_BELOW_GOVERNANCE_CORE)
    if leads > core.max_leads or architects > core.max_architects:
        codes.add(COUNCIL_EXCEEDS_GOVERNANCE_CORE)

    debate = evaluate_council_debate(
        composition,
        proposals,
        rebuttals,
        decision,
        required_leads=core.leads,
        required_architects=core.architects,
    )
    if debate.outcome not in (_DEBATE_VALID_OUTCOME, _DEBATE_DEGRADED):
        # INVALID — or any future outcome this chain does not know —
        # fails closed.
        codes.add(DEBATE_INVALID)

    if blueprint.tier != tier:
        codes.add(TIER_MISMATCH)

    blueprint_decision = validate_team_blueprint(blueprint)
    if blueprint_decision.outcome != "VALID":
        codes.add(BLUEPRINT_INVALID)

    if codes:
        return _invalid(
            codes,
            tier=tier,
            debate_codes=debate.reason_codes,
            blueprint_codes=blueprint_decision.reason_codes,
        )

    if debate.outcome == _DEBATE_DEGRADED:
        return StartupChainDecision(
            outcome=DEGRADED,
            reason_codes=(DIVERSITY_UNAVAILABLE,),
            tier=tier,
            fingerprint_reason_codes=(),
            debate_reason_codes=debate.reason_codes,
            blueprint_reason_codes=(),
        )
    return StartupChainDecision(
        outcome=VALID,
        reason_codes=(),
        tier=tier,
        fingerprint_reason_codes=(),
        debate_reason_codes=(),
        blueprint_reason_codes=(),
    )


def evaluate_startup_chain(
    fingerprint: TaskFingerprint,
    composition: CouncilComposition,
    proposals: Sequence[CouncilProposal],
    rebuttals: Sequence[CouncilRebuttal],
    decision: CouncilDecisionRecord,
    blueprint: TeamBlueprint,
) -> StartupChainDecision:
    """
    Cross-validate one complete startup: fingerprint, debate,
    blueprint — with every inter-stage join enforced by code.

    Pure and total: never raises. A malformed argument fails closed to
    :data:`INVALID` carrying only :data:`MALFORMED_CHAIN_INPUT`.

    :param fingerprint: The task fingerprint the chair recorded.
    :param composition: The council that debated.
    :param proposals: The blind round-1 proposals, transcript order.
    :param rebuttals: The later-round entries, transcript order.
    :param decision: The chair's decision record.
    :param blueprint: The team blueprint compiled from the decision.
    :return: A :class:`StartupChainDecision`. :data:`VALID` only when
        the fingerprint is valid, the tier is not solo, the council
        fits the derived governance core, the debate passes with the
        derived minima, the blueprint is valid, and its tier matches.
    """
    try:
        return _evaluate(fingerprint, composition, proposals, rebuttals, decision, blueprint)
    except (AttributeError, TypeError, ValueError):
        return StartupChainDecision(
            outcome=INVALID,
            reason_codes=(MALFORMED_CHAIN_INPUT,),
            tier=None,
            fingerprint_reason_codes=(),
            debate_reason_codes=(),
            blueprint_reason_codes=(),
        )
