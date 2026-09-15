"""Evidence independence tiers and honest attribution confidence.

This platform's readiness doctrine already says a milestone needs an
exact command, an exit status and an artifact — and that an author never
approves its own work. Both rules live in prose, so every gate re-argues
them and some skip them (the recorded "gate that passes without working"
lesson). This kernel encodes the ladder once, mechanically:

    claim  <  self-reported run  <  framework-performed run  <
    check performed by a different actor

Grading taxonomy adapted from mikehasa/agentacct (MIT), whose framing is
"evidence tiers, not vibes: every check is graded by how independent it
is of the agent that did the work", together with its second honest
idea — labelling how confidently a record was *attributed* rather than
pretending every join is exact.

Deliberately complementary to
:mod:`omnigent.orchestration.artifact_bound_delivery_gate`, which asks
whether the required receipts are PRESENT; this module asks how much any
one piece of evidence is WORTH. Nothing here is modified by or modifies
that gate.

Pure and total: no I/O, no clock, no persistence. Fail-closed
throughout — an unreadable item grades as the weakest tier, an unknown
required tier is never satisfied, and no path can promote evidence.
"""

from __future__ import annotations

from dataclasses import dataclass

# ── Tiers, weakest first ─────────────────────────────────────────

CLAIM = "CLAIM"
SELF_REPORTED = "SELF_REPORTED"
FRAMEWORK_RUN = "FRAMEWORK_RUN"
INDEPENDENT_REVIEW = "INDEPENDENT_REVIEW"

_TIER_RANK: dict[str, int] = {
    CLAIM: 0,
    SELF_REPORTED: 1,
    FRAMEWORK_RUN: 2,
    INDEPENDENT_REVIEW: 3,
}

# Tiers whose whole meaning is that something ran and produced output;
# without an artifact they are indistinguishable from a claim.
_ARTIFACT_REQUIRED = frozenset({SELF_REPORTED, FRAMEWORK_RUN, INDEPENDENT_REVIEW})

# ── Outcomes ─────────────────────────────────────────────────────

ACCEPTED = "ACCEPTED"
INSUFFICIENT = "INSUFFICIENT"

# ── Reason codes ─────────────────────────────────────────────────

MALFORMED_EVIDENCE = "MALFORMED_EVIDENCE"
UNKNOWN_EVIDENCE_KIND = "UNKNOWN_EVIDENCE_KIND"
NO_ARTIFACT = "NO_ARTIFACT"
ACTOR_IS_PRODUCER = "ACTOR_IS_PRODUCER"
SAME_MODEL_FAMILY = "SAME_MODEL_FAMILY"
NO_EVIDENCE = "NO_EVIDENCE"
BELOW_REQUIRED_TIER = "BELOW_REQUIRED_TIER"

# ── Attribution confidence, strongest first ──────────────────────

EXACT = "EXACT"
HIGH = "HIGH"
MEDIUM = "MEDIUM"
LOW = "LOW"
NONE = "NONE"


def tier_rank(kind: str) -> int:
    """
    Rank one evidence kind; anything unrecognized ranks as a claim.

    :param kind: An evidence kind, e.g. :data:`FRAMEWORK_RUN`.
    :returns: ``0..3``, higher meaning more independent.
    """
    return _TIER_RANK.get(kind, _TIER_RANK[CLAIM])


@dataclass(frozen=True, slots=True)
class EvidenceItem:
    """
    One piece of evidence offered for a completion claim.

    :param kind: The claimed tier, e.g. :data:`INDEPENDENT_REVIEW`.
    :param actor: Who produced this evidence — an agent name, ``"human"``,
        or ``"framework"`` when the platform itself ran the command.
    :param artifact: The receipt text or a reference to it (command
        output, review verdict, handoff path). Required for every tier
        above :data:`CLAIM`.
    :param actor_family: Optional model/vendor family of ``actor``, e.g.
        ``"anthropic"``. Compared with the producer's family to flag a
        same-family review.
    """

    kind: str
    actor: str
    artifact: str = ""
    actor_family: str = ""


@dataclass(frozen=True, slots=True)
class GradedEvidence:
    """
    One item after grading.

    :param tier: The EFFECTIVE tier — never higher than ``item.kind``.
    :param rank: :func:`tier_rank` of ``tier``.
    :param reason_codes: Why the tier was reduced or flagged; empty when
        the claimed tier stood unqualified.
    """

    tier: str
    rank: int
    reason_codes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TierDecision:
    """
    Whether the offered evidence meets a required tier.

    :param outcome: :data:`ACCEPTED` or :data:`INSUFFICIENT`.
    :param best_tier: Highest effective tier among the items, or
        :data:`CLAIM` when there were none.
    :param reason_codes: Codes from the decision plus those attached to
        the best item, in canonical order.
    """

    outcome: str
    best_tier: str
    reason_codes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AttributionFacts:
    """
    Which identifiers matched when a record was attributed to work.

    :param session_id_match: The record carries the same session id —
        the only exact join.
    :param actor_match: The same agent/actor.
    :param window_match: The record falls inside the work's time window.
    :param day_match: Only the calendar day agrees.
    """

    session_id_match: bool = False
    actor_match: bool = False
    window_match: bool = False
    day_match: bool = False


def _is_nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def grade_evidence(
    item: EvidenceItem,
    *,
    producer: str,
    producer_family: str = "",
) -> GradedEvidence:
    """
    Grade one item by how independent it is of the work's producer.

    Reductions applied, in order:

    - unreadable item (non-string or blank ``kind``/``actor``) →
      :data:`CLAIM` with :data:`MALFORMED_EVIDENCE`;
    - unrecognized ``kind`` → :data:`CLAIM` with
      :data:`UNKNOWN_EVIDENCE_KIND`;
    - a run/review tier with no artifact → :data:`CLAIM` with
      :data:`NO_ARTIFACT`;
    - :data:`INDEPENDENT_REVIEW` whose actor IS the producer →
      :data:`SELF_REPORTED` with :data:`ACTOR_IS_PRODUCER` (an author
      approving itself is a self-report, not independence).

    A same-family review is flagged with :data:`SAME_MODEL_FAMILY` but
    keeps its tier: a different agent of the same vendor family is
    genuinely independent work, just weaker independence than a
    cross-family check.

    :param item: The evidence.
    :param producer: The actor whose work is being judged.
    :param producer_family: The producer's model/vendor family, when known.
    :returns: The :class:`GradedEvidence`.
    """
    if not _is_nonempty_str(item.kind) or not _is_nonempty_str(item.actor):
        return GradedEvidence(tier=CLAIM, rank=0, reason_codes=(MALFORMED_EVIDENCE,))
    if item.kind not in _TIER_RANK:
        return GradedEvidence(tier=CLAIM, rank=0, reason_codes=(UNKNOWN_EVIDENCE_KIND,))
    if item.kind in _ARTIFACT_REQUIRED and not _is_nonempty_str(item.artifact):
        return GradedEvidence(tier=CLAIM, rank=0, reason_codes=(NO_ARTIFACT,))

    tier = item.kind
    codes: list[str] = []
    if tier == INDEPENDENT_REVIEW:
        if item.actor.strip() == (producer or "").strip():
            tier = SELF_REPORTED
            codes.append(ACTOR_IS_PRODUCER)
        elif (
            _is_nonempty_str(item.actor_family)
            and _is_nonempty_str(producer_family)
            and item.actor_family.strip() == producer_family.strip()
        ):
            codes.append(SAME_MODEL_FAMILY)
    return GradedEvidence(tier=tier, rank=tier_rank(tier), reason_codes=tuple(codes))


def best_evidence(
    items: list[EvidenceItem] | tuple[EvidenceItem, ...],
    *,
    producer: str,
    producer_family: str = "",
) -> GradedEvidence | None:
    """
    Grade every item and return the strongest one.

    :param items: The offered evidence.
    :param producer: The actor whose work is being judged.
    :param producer_family: The producer's family, when known.
    :returns: The highest-ranked :class:`GradedEvidence`, or ``None``
        when no items were offered. Ties keep the first item, so the
        result is deterministic.
    """
    graded = [
        grade_evidence(item, producer=producer, producer_family=producer_family)
        for item in items or ()
    ]
    if not graded:
        return None
    return max(graded, key=lambda candidate: candidate.rank)


def meets_required_tier(
    items: list[EvidenceItem] | tuple[EvidenceItem, ...],
    *,
    required: str,
    producer: str,
    producer_family: str = "",
) -> TierDecision:
    """
    Decide whether the evidence reaches a required independence tier.

    :param items: The offered evidence.
    :param required: The tier the caller demands, e.g.
        :data:`INDEPENDENT_REVIEW`.
    :param producer: The actor whose work is being judged.
    :param producer_family: The producer's family, when known.
    :returns: The :class:`TierDecision`. Empty evidence, an unknown
        required tier, or a best tier below the requirement are all
        :data:`INSUFFICIENT` — nothing here can accept by default.
    """
    if required not in _TIER_RANK:
        return TierDecision(
            outcome=INSUFFICIENT,
            best_tier=CLAIM,
            reason_codes=(MALFORMED_EVIDENCE,),
        )
    best = best_evidence(items, producer=producer, producer_family=producer_family)
    if best is None:
        return TierDecision(outcome=INSUFFICIENT, best_tier=CLAIM, reason_codes=(NO_EVIDENCE,))
    if best.rank >= _TIER_RANK[required]:
        return TierDecision(
            outcome=ACCEPTED,
            best_tier=best.tier,
            reason_codes=best.reason_codes,
        )
    return TierDecision(
        outcome=INSUFFICIENT,
        best_tier=best.tier,
        reason_codes=(*best.reason_codes, BELOW_REQUIRED_TIER),
    )


def attribution_confidence(facts: AttributionFacts) -> str:
    """
    Label how confidently a record was attributed to a piece of work.

    The point is to publish the label instead of implying exactness:

    - session id matched → :data:`EXACT`;
    - same actor inside the work's time window → :data:`HIGH`;
    - time window only → :data:`MEDIUM`;
    - same actor or same day only → :data:`LOW` (an actor match alone
      cannot separate two runs of the same agent);
    - nothing matched → :data:`NONE`, which callers must render as
      "unattributed" rather than guessing.

    :param facts: Which identifiers matched.
    :returns: One of :data:`EXACT`, :data:`HIGH`, :data:`MEDIUM`,
        :data:`LOW`, :data:`NONE`.
    """
    if facts.session_id_match:
        return EXACT
    if facts.actor_match and facts.window_match:
        return HIGH
    if facts.window_match:
        return MEDIUM
    if facts.actor_match or facts.day_match:
        return LOW
    return NONE
