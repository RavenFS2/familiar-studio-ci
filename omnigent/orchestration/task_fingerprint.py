"""
Deterministic task fingerprint → orchestration tier mapping.

Implements the "Universal Task and Team Composer" slice of the approved
universal multi-model team orchestration design: a typed
:class:`TaskFingerprint` over independent axes, and a pure
:func:`derive_orchestration_tier` that selects one of three
orchestration tiers plus the governance-core sizing for that tier. No
model turn is involved anywhere: a coordinator LLM may *propose* axis
values, but the tier and council size are always derived by this code.

Fail-closed rules:

- an unknown axis value never guesses a tier — the decision is
  :data:`INVALID` with the offending reason codes and no tier;
- ambiguity never shrinks a tier: external effects or elevated risk
  can only move work *up* the ladder, so a hidden swarm is impossible
  but so is a silent solo path for risky work.

Reason codes, in canonical priority order:

1. ``MALFORMED_FINGERPRINT``  — the call itself could not be evaluated;
   reported alone.
2. ``UNKNOWN_INTENT``
3. ``UNKNOWN_COMPLEXITY``
4. ``UNKNOWN_RISK``
5. ``UNKNOWN_NOVELTY``
"""

from __future__ import annotations

from dataclasses import dataclass

# ── Outcomes ─────────────────────────────────────────────────────

VALID = "VALID"
INVALID = "INVALID"

# ── Axis vocabularies ────────────────────────────────────────────

INTENT_TALK = "talk"
INTENT_ADVISE = "advise"
INTENT_EXPLORE = "explore"
INTENT_CREATE = "create"
INTENT_RESEARCH = "research"
INTENT_PLAN = "plan"
INTENT_EXECUTE = "execute"
INTENT_MONITOR = "monitor"

_KNOWN_INTENTS = frozenset(
    {
        INTENT_TALK,
        INTENT_ADVISE,
        INTENT_EXPLORE,
        INTENT_CREATE,
        INTENT_RESEARCH,
        INTENT_PLAN,
        INTENT_EXECUTE,
        INTENT_MONITOR,
    }
)

# Conversational intents that may stay solo when everything else about
# the task is small and safe.
_CONVERSATIONAL_INTENTS = frozenset({INTENT_TALK, INTENT_ADVISE, INTENT_EXPLORE})

LEVEL_LOW = "low"
LEVEL_MEDIUM = "medium"
LEVEL_HIGH = "high"

_KNOWN_LEVELS = frozenset({LEVEL_LOW, LEVEL_MEDIUM, LEVEL_HIGH})

RISK_LOW = "low"
RISK_MEDIUM = "medium"
RISK_HIGH = "high"
RISK_CRITICAL = "critical"

_KNOWN_RISKS = frozenset({RISK_LOW, RISK_MEDIUM, RISK_HIGH, RISK_CRITICAL})

# ── Tiers ────────────────────────────────────────────────────────

TIER_SOLO = "solo"
TIER_ADVISORY_COUNCIL = "advisory_council"
TIER_ORCHESTRATED_PROJECT = "orchestrated_project"

# ── Reason codes ─────────────────────────────────────────────────

MALFORMED_FINGERPRINT = "MALFORMED_FINGERPRINT"
UNKNOWN_INTENT = "UNKNOWN_INTENT"
UNKNOWN_COMPLEXITY = "UNKNOWN_COMPLEXITY"
UNKNOWN_RISK = "UNKNOWN_RISK"
UNKNOWN_NOVELTY = "UNKNOWN_NOVELTY"

_REASON_CODE_ORDER: tuple[str, ...] = (
    MALFORMED_FINGERPRINT,
    UNKNOWN_INTENT,
    UNKNOWN_COMPLEXITY,
    UNKNOWN_RISK,
    UNKNOWN_NOVELTY,
)


# ── Domain types (immutable) ───────────────────────────────────────


@dataclass(frozen=True, slots=True)
class TaskFingerprint:
    """
    Typed fingerprint of one user task over independent axes.

    :param intent: One of the ``INTENT_*`` constants.
    :param complexity: One of ``LEVEL_LOW``/``LEVEL_MEDIUM``/``LEVEL_HIGH``.
    :param risk: One of the ``RISK_*`` constants — the cost of an
        incorrect result, not the probability of one.
    :param novelty: How unlike previously proven work this task is;
        same vocabulary as ``complexity``.
    :param requires_mutation: Whether completing the task requires
        writing to sources, artifacts, or any workspace.
    :param external_effects: Whether the task may touch the world
        outside the workspace (publishing, sending, purchasing,
        deploying).
    :param parallelizable: Whether the work naturally splits into
        independent cells.
    :param expected_artifacts: Declared deliverables; normalized to a
        tuple so the fingerprint stays hashable and immutable.
    """

    intent: str
    complexity: str
    risk: str
    novelty: str
    requires_mutation: bool
    external_effects: bool
    parallelizable: bool
    expected_artifacts: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "expected_artifacts", tuple(self.expected_artifacts))


@dataclass(frozen=True, slots=True)
class GovernanceCore:
    """
    Coordinator-team sizing for one tier.

    ``leads``/``architects`` are the seats the bootstrap council starts
    with; ``max_leads``/``max_architects`` bound how far a debate may
    expand the council (e.g. ``2+2 -> 3+3``) before it must instead
    escalate to the user.
    """

    leads: int
    architects: int
    max_leads: int
    max_architects: int


@dataclass(frozen=True, slots=True)
class TierDecision:
    """
    The outcome of one :func:`derive_orchestration_tier` call.

    :param outcome: :data:`VALID` or :data:`INVALID`.
    :param reason_codes: Violations in canonical priority order; empty
        exactly when ``outcome`` is :data:`VALID`.
    :param tier: The selected ``TIER_*`` constant, or ``None`` when the
        fingerprint was invalid.
    :param governance_core: Coordinator-team sizing for ``tier``, or
        ``None`` when the fingerprint was invalid.
    """

    outcome: str
    reason_codes: tuple[str, ...]
    tier: str | None
    governance_core: GovernanceCore | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason_codes", tuple(self.reason_codes))


_SOLO_CORE = GovernanceCore(leads=1, architects=0, max_leads=1, max_architects=0)
_ADVISORY_CORE = GovernanceCore(leads=1, architects=1, max_leads=2, max_architects=2)
_ORCHESTRATED_CORE = GovernanceCore(leads=2, architects=2, max_leads=3, max_architects=3)

_CORE_BY_TIER: dict[str, GovernanceCore] = {
    TIER_SOLO: _SOLO_CORE,
    TIER_ADVISORY_COUNCIL: _ADVISORY_CORE,
    TIER_ORCHESTRATED_PROJECT: _ORCHESTRATED_CORE,
}


# ── Evaluation ───────────────────────────────────────────────────


def _collect_reason_codes(fingerprint: TaskFingerprint) -> set[str]:
    # The boolean axes gate the solo path, so a truthy-but-not-bool
    # value (None, 0, "yes") must not be silently coerced: it makes the
    # whole call malformed rather than quietly shrinking the tier.
    for flag in (
        fingerprint.requires_mutation,
        fingerprint.external_effects,
        fingerprint.parallelizable,
    ):
        if not isinstance(flag, bool):
            raise TypeError("fingerprint boolean axis is not a bool")
    codes: set[str] = set()
    if fingerprint.intent not in _KNOWN_INTENTS:
        codes.add(UNKNOWN_INTENT)
    if fingerprint.complexity not in _KNOWN_LEVELS:
        codes.add(UNKNOWN_COMPLEXITY)
    if fingerprint.risk not in _KNOWN_RISKS:
        codes.add(UNKNOWN_RISK)
    if fingerprint.novelty not in _KNOWN_LEVELS:
        codes.add(UNKNOWN_NOVELTY)
    return codes


def _select_tier(fingerprint: TaskFingerprint) -> str:
    """Map a fully validated fingerprint to a tier.

    The ladder only ever moves work up: high stakes or real mutation
    reach :data:`TIER_ORCHESTRATED_PROJECT`; anything that is not
    provably small, safe, read-only, and conversational leaves
    :data:`TIER_SOLO`.
    """
    if fingerprint.risk in (RISK_HIGH, RISK_CRITICAL):
        return TIER_ORCHESTRATED_PROJECT
    if fingerprint.complexity == LEVEL_HIGH:
        return TIER_ORCHESTRATED_PROJECT
    if fingerprint.requires_mutation and fingerprint.complexity != LEVEL_LOW:
        return TIER_ORCHESTRATED_PROJECT

    if (
        fingerprint.intent in _CONVERSATIONAL_INTENTS
        and fingerprint.complexity == LEVEL_LOW
        and fingerprint.risk == RISK_LOW
        and not fingerprint.requires_mutation
        and not fingerprint.external_effects
    ):
        return TIER_SOLO

    return TIER_ADVISORY_COUNCIL


def _derive(fingerprint: TaskFingerprint) -> TierDecision:
    found = _collect_reason_codes(fingerprint)
    if found:
        ordered = tuple(code for code in _REASON_CODE_ORDER if code in found)
        return TierDecision(outcome=INVALID, reason_codes=ordered, tier=None, governance_core=None)
    tier = _select_tier(fingerprint)
    return TierDecision(
        outcome=VALID,
        reason_codes=(),
        tier=tier,
        governance_core=_CORE_BY_TIER[tier],
    )


def derive_orchestration_tier(fingerprint: TaskFingerprint) -> TierDecision:
    """
    Derive the orchestration tier and coordinator-team sizing for one
    validated task fingerprint.

    Pure and total: never raises for any input. A malformed top-level
    argument fails closed to :data:`INVALID` carrying only
    :data:`MALFORMED_FINGERPRINT`.

    :param fingerprint: The typed task fingerprint.
    :return: A :class:`TierDecision`; ``tier`` and ``governance_core``
        are populated only when ``outcome`` is :data:`VALID`.
    """
    try:
        return _derive(fingerprint)
    except (AttributeError, TypeError, ValueError):
        return TierDecision(
            outcome=INVALID,
            reason_codes=(MALFORMED_FINGERPRINT,),
            tier=None,
            governance_core=None,
        )
