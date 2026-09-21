"""
Coordinator council composition and debate evaluation.

Implements the governance-core slice of the approved universal
multi-model team orchestration design: a council of at least two
coordinator seats (leads and architects) with a named chair, mandatory
provider-family diversity when diversity is available, one blind
proposal per seat, referenced rebuttals in later rounds, and a chair
decision record that preserves — never erases — minority dissent.

Everything here is pure and I/O-free. The functions evaluate *records*
of what a council did; they do not run sessions, send messages, or
decide anything themselves. A live chair produces these records and
validates them (directly or through ``omnigent.orchestration.checker``)
before advancing the startup protocol.

Composition outcomes: :data:`VALID`, :data:`DEGRADED` (everything holds
except provider diversity, which the environment cannot supply), or
:data:`INVALID`. Debate outcomes: :data:`VALID`, :data:`DEGRADED`
(debate holds, composition was degraded), or :data:`INVALID`.

Composition reason codes, in canonical priority order:

1. ``MALFORMED_COUNCIL_INPUT`` — reported alone.
2. ``COUNCIL_TOO_SMALL``
3. ``DUPLICATE_SEAT_ID``
4. ``UNKNOWN_SEAT_ROLE``
5. ``SEAT_IDENTITY_MISSING``
6. ``SEAT_FAMILY_MISSING``
7. ``CHAIR_NOT_A_SEAT``
8. ``INSUFFICIENT_LEADS``
9. ``INSUFFICIENT_ARCHITECTS``
10. ``SINGLE_FAMILY_MONOPOLY``
11. ``DIVERSITY_UNAVAILABLE`` — the only code that degrades instead of
    invalidating.

Debate reason codes, in canonical priority order:

1. ``MALFORMED_DEBATE_INPUT`` — reported alone.
2. ``COMPOSITION_INVALID``
3. ``DUPLICATE_PROPOSAL_ID``
4. ``PROPOSAL_FROM_UNKNOWN_SEAT``
5. ``BLIND_PROPOSAL_NOT_ROUND_ONE``
6. ``BLIND_PROPOSAL_REFERENCES_PEER``
7. ``BLIND_ROUND_INCOMPLETE``
8. ``MULTIPLE_PROPOSALS_FROM_SEAT``
9. ``DUPLICATE_REBUTTAL_ID``
10. ``REBUTTAL_FROM_UNKNOWN_SEAT``
11. ``REBUTTAL_ROUND_INVALID``
12. ``REBUTTAL_UNKNOWN_REFERENCE``
13. ``REBUTTAL_NO_REFERENCES``
14. ``REBUTTAL_STANCE_UNKNOWN``
15. ``DEBATE_ROUND_INCOMPLETE``
16. ``DECISION_NOT_BY_CHAIR``
17. ``DECISION_ADOPTS_UNKNOWN_PROPOSAL``
18. ``DECISION_ADOPTS_NOTHING``
19. ``DISSENT_FROM_UNKNOWN_SEAT``
20. ``DISSENT_ERASED``
21. ``UNRESOLVED_CROSS_FAMILY_DISSENT``
22. ``SEAT_ABSENT_AT_QUORUM`` — a seat the decision declares absent
    while a quorum still participates; degrades instead of
    invalidating.
23. ``DIVERSITY_UNAVAILABLE`` — carried through from a degraded
    composition; degrades instead of invalidating.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

# ── Outcomes ─────────────────────────────────────────────────────

VALID = "VALID"
DEGRADED = "DEGRADED"
INVALID = "INVALID"

# ── Seat roles and stances ───────────────────────────────────────

SEAT_LEAD = "lead"
SEAT_ARCHITECT = "architect"

_KNOWN_SEAT_ROLES = frozenset({SEAT_LEAD, SEAT_ARCHITECT})

STANCE_AGREE = "agree"
STANCE_OBJECT = "object"
STANCE_AMEND = "amend"

_KNOWN_STANCES = frozenset({STANCE_AGREE, STANCE_OBJECT, STANCE_AMEND})

# ── Composition reason codes ─────────────────────────────────────

MALFORMED_COUNCIL_INPUT = "MALFORMED_COUNCIL_INPUT"
COUNCIL_TOO_SMALL = "COUNCIL_TOO_SMALL"
DUPLICATE_SEAT_ID = "DUPLICATE_SEAT_ID"
UNKNOWN_SEAT_ROLE = "UNKNOWN_SEAT_ROLE"
SEAT_IDENTITY_MISSING = "SEAT_IDENTITY_MISSING"
SEAT_FAMILY_MISSING = "SEAT_FAMILY_MISSING"
CHAIR_NOT_A_SEAT = "CHAIR_NOT_A_SEAT"
INSUFFICIENT_LEADS = "INSUFFICIENT_LEADS"
INSUFFICIENT_ARCHITECTS = "INSUFFICIENT_ARCHITECTS"
SINGLE_FAMILY_MONOPOLY = "SINGLE_FAMILY_MONOPOLY"
DIVERSITY_UNAVAILABLE = "DIVERSITY_UNAVAILABLE"

_COMPOSITION_REASON_CODE_ORDER: tuple[str, ...] = (
    MALFORMED_COUNCIL_INPUT,
    COUNCIL_TOO_SMALL,
    DUPLICATE_SEAT_ID,
    UNKNOWN_SEAT_ROLE,
    SEAT_IDENTITY_MISSING,
    SEAT_FAMILY_MISSING,
    CHAIR_NOT_A_SEAT,
    INSUFFICIENT_LEADS,
    INSUFFICIENT_ARCHITECTS,
    SINGLE_FAMILY_MONOPOLY,
    DIVERSITY_UNAVAILABLE,
)

# ── Debate reason codes ──────────────────────────────────────────

MALFORMED_DEBATE_INPUT = "MALFORMED_DEBATE_INPUT"
COMPOSITION_INVALID = "COMPOSITION_INVALID"
DUPLICATE_PROPOSAL_ID = "DUPLICATE_PROPOSAL_ID"
PROPOSAL_FROM_UNKNOWN_SEAT = "PROPOSAL_FROM_UNKNOWN_SEAT"
BLIND_PROPOSAL_NOT_ROUND_ONE = "BLIND_PROPOSAL_NOT_ROUND_ONE"
BLIND_PROPOSAL_REFERENCES_PEER = "BLIND_PROPOSAL_REFERENCES_PEER"
BLIND_ROUND_INCOMPLETE = "BLIND_ROUND_INCOMPLETE"
MULTIPLE_PROPOSALS_FROM_SEAT = "MULTIPLE_PROPOSALS_FROM_SEAT"
DUPLICATE_REBUTTAL_ID = "DUPLICATE_REBUTTAL_ID"
REBUTTAL_FROM_UNKNOWN_SEAT = "REBUTTAL_FROM_UNKNOWN_SEAT"
REBUTTAL_ROUND_INVALID = "REBUTTAL_ROUND_INVALID"
REBUTTAL_UNKNOWN_REFERENCE = "REBUTTAL_UNKNOWN_REFERENCE"
REBUTTAL_NO_REFERENCES = "REBUTTAL_NO_REFERENCES"
REBUTTAL_STANCE_UNKNOWN = "REBUTTAL_STANCE_UNKNOWN"
DEBATE_ROUND_INCOMPLETE = "DEBATE_ROUND_INCOMPLETE"
DECISION_NOT_BY_CHAIR = "DECISION_NOT_BY_CHAIR"
DECISION_ADOPTS_UNKNOWN_PROPOSAL = "DECISION_ADOPTS_UNKNOWN_PROPOSAL"
DECISION_ADOPTS_NOTHING = "DECISION_ADOPTS_NOTHING"
DISSENT_FROM_UNKNOWN_SEAT = "DISSENT_FROM_UNKNOWN_SEAT"
DISSENT_ERASED = "DISSENT_ERASED"
UNRESOLVED_CROSS_FAMILY_DISSENT = "UNRESOLVED_CROSS_FAMILY_DISSENT"
#: A seat the decision record declares absent, while enough seats
#: remain to keep the council a council. Degrading, never blocking: a
#: silent seat used to hold a round open forever, and refusing the
#: whole debate over it is that same deadlock wearing a reason code.
SEAT_ABSENT_AT_QUORUM = "SEAT_ABSENT_AT_QUORUM"

#: Fewest participating seats that still make a council. An absence
#: that would drop the debate below this is not excused at all.
MIN_COUNCIL_QUORUM = 2

_DEBATE_REASON_CODE_ORDER: tuple[str, ...] = (
    MALFORMED_DEBATE_INPUT,
    COMPOSITION_INVALID,
    DUPLICATE_PROPOSAL_ID,
    PROPOSAL_FROM_UNKNOWN_SEAT,
    BLIND_PROPOSAL_NOT_ROUND_ONE,
    BLIND_PROPOSAL_REFERENCES_PEER,
    BLIND_ROUND_INCOMPLETE,
    MULTIPLE_PROPOSALS_FROM_SEAT,
    DUPLICATE_REBUTTAL_ID,
    REBUTTAL_FROM_UNKNOWN_SEAT,
    REBUTTAL_ROUND_INVALID,
    REBUTTAL_UNKNOWN_REFERENCE,
    REBUTTAL_NO_REFERENCES,
    REBUTTAL_STANCE_UNKNOWN,
    DEBATE_ROUND_INCOMPLETE,
    DECISION_NOT_BY_CHAIR,
    DECISION_ADOPTS_UNKNOWN_PROPOSAL,
    DECISION_ADOPTS_NOTHING,
    DISSENT_FROM_UNKNOWN_SEAT,
    DISSENT_ERASED,
    UNRESOLVED_CROSS_FAMILY_DISSENT,
    SEAT_ABSENT_AT_QUORUM,
    DIVERSITY_UNAVAILABLE,
)

#: Codes describing an environment the council could not control,
#: rather than a defect in how it deliberated. A finding set drawn
#: only from these degrades the outcome instead of invalidating it.
_DEGRADING_CODES = frozenset({DIVERSITY_UNAVAILABLE, SEAT_ABSENT_AT_QUORUM})


# ── Domain types (immutable) ───────────────────────────────────────


@dataclass(frozen=True, slots=True)
class CouncilSeat:
    """
    One durable coordinator seat.

    :param seat_id: Unique seat identifier within the council.
    :param role: :data:`SEAT_LEAD` or :data:`SEAT_ARCHITECT`.
    :param provider_family: The seat's model/vendor family (e.g.
        ``"openai"``, ``"anthropic"``). Diversity checks compare these.
    :param agent_identity: Durable project-agent identity filling the
        seat.
    """

    seat_id: str
    role: str
    provider_family: str
    agent_identity: str


@dataclass(frozen=True, slots=True)
class CouncilComposition:
    """
    One council: its seats, its chair, and the strong provider
    families that were actually available when it was assembled.

    :param seats: The council seats. Normalized to a tuple.
    :param chair_seat_id: The seat accountable for producing the
        decision record. Must reference one of ``seats``.
    :param available_strong_families: Provider families that were
        available for governance seats at assembly time. When two or
        more were available, the council must actually use at least
        two; when fewer, the composition is :data:`DEGRADED` rather
        than :data:`INVALID`.
    """

    seats: tuple[CouncilSeat, ...]
    chair_seat_id: str
    available_strong_families: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "seats", tuple(self.seats))
        object.__setattr__(
            self,
            "available_strong_families",
            tuple(self.available_strong_families),
        )


@dataclass(frozen=True, slots=True)
class CompositionDecision:
    """Outcome of :func:`validate_council_composition`."""

    outcome: str
    reason_codes: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason_codes", tuple(self.reason_codes))


@dataclass(frozen=True, slots=True)
class CouncilProposal:
    """
    One blind round-1 proposal.

    :param proposal_id: Unique id within the debate.
    :param seat_id: The authoring seat.
    :param round_index: Must be ``1`` — proposals are the blind round.
    :param content_digest: Digest of the proposal artifact; the content
        itself never enters this module.
    :param declared_inputs: Peer artifacts the author consulted. Must
        be empty for a blind proposal; anything here proves the round
        was not blind.
    """

    proposal_id: str
    seat_id: str
    round_index: int
    content_digest: str
    declared_inputs: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "declared_inputs", tuple(self.declared_inputs))


@dataclass(frozen=True, slots=True)
class CouncilRebuttal:
    """
    One later-round debate entry.

    :param rebuttal_id: Unique id within the debate.
    :param seat_id: The responding seat.
    :param round_index: Must be ``>= 2`` — rebuttals happen only after
        the blind round is complete.
    :param references: Proposal ids this entry responds to. Every id
        must exist among the debate's proposals.
    :param stance: :data:`STANCE_AGREE`, :data:`STANCE_OBJECT`, or
        :data:`STANCE_AMEND`. A seat's final stance is its last entry
        in the transcript order.
    :param content_digest: Digest of the rebuttal artifact.
    """

    rebuttal_id: str
    seat_id: str
    round_index: int
    references: tuple[str, ...]
    stance: str
    content_digest: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "references", tuple(self.references))


@dataclass(frozen=True, slots=True)
class DissentRecord:
    """One preserved minority position inside a decision record."""

    seat_id: str
    summary_digest: str


@dataclass(frozen=True, slots=True)
class CouncilDecisionRecord:
    """
    The chair's decision for one debate.

    :param decision_id: Unique decision identifier.
    :param chair_seat_id: Must equal the composition's chair.
    :param adopted_proposal_ids: Proposals the decision adopts. May be
        empty only when the decision escalates to the user or requests
        council expansion.
    :param rationale_digest: Digest of the written rationale.
    :param dissents: Every preserved minority position. A seat whose
        final stance was :data:`STANCE_OBJECT` must appear here.
    :param escalate_to_user: The decision defers the disagreement or
        value judgement to the user.
    :param expansion_requested: The decision asks to expand the
        council (e.g. ``2+2 -> 3+3``) instead of forcing consensus.
    :param absent_seat_ids: Seats that never submitted and whose
        non-participation this decision records. Declaring a seat
        absent excuses it from the round-completeness rules and
        degrades the outcome; it never excuses an absence that would
        leave fewer than :data:`MIN_COUNCIL_QUORUM` seats deliberating.
    """

    decision_id: str
    chair_seat_id: str
    adopted_proposal_ids: tuple[str, ...]
    rationale_digest: str
    dissents: tuple[DissentRecord, ...]
    escalate_to_user: bool
    expansion_requested: bool
    absent_seat_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "adopted_proposal_ids", tuple(self.adopted_proposal_ids))
        object.__setattr__(self, "dissents", tuple(self.dissents))
        object.__setattr__(self, "absent_seat_ids", tuple(self.absent_seat_ids))


@dataclass(frozen=True, slots=True)
class DebateDecision:
    """Outcome of :func:`evaluate_council_debate`."""

    outcome: str
    reason_codes: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason_codes", tuple(self.reason_codes))


# ── Composition validation ───────────────────────────────────────


def _collect_composition_codes(
    composition: CouncilComposition,
    required_leads: int,
    required_architects: int,
) -> set[str]:
    codes: set[str] = set()
    seats = composition.seats

    if len(seats) < 2:
        codes.add(COUNCIL_TOO_SMALL)

    seen_ids: set[str] = set()
    leads = 0
    architects = 0
    used_families: set[str] = set()
    for seat in seats:
        if seat.seat_id in seen_ids:
            codes.add(DUPLICATE_SEAT_ID)
        seen_ids.add(seat.seat_id)
        if seat.role not in _KNOWN_SEAT_ROLES:
            codes.add(UNKNOWN_SEAT_ROLE)
        elif seat.role == SEAT_LEAD:
            leads += 1
        else:
            architects += 1
        if not seat.agent_identity:
            codes.add(SEAT_IDENTITY_MISSING)
        if not seat.provider_family:
            codes.add(SEAT_FAMILY_MISSING)
        else:
            used_families.add(seat.provider_family)

    if composition.chair_seat_id not in seen_ids:
        codes.add(CHAIR_NOT_A_SEAT)

    if leads < required_leads:
        codes.add(INSUFFICIENT_LEADS)
    if architects < required_architects:
        codes.add(INSUFFICIENT_ARCHITECTS)

    available = {family for family in composition.available_strong_families if family}
    if len(available) >= 2:
        if len(used_families) < 2:
            codes.add(SINGLE_FAMILY_MONOPOLY)
    elif len(used_families) < 2:
        codes.add(DIVERSITY_UNAVAILABLE)

    return codes


def validate_council_composition(
    composition: CouncilComposition,
    required_leads: int = 1,
    required_architects: int = 1,
) -> CompositionDecision:
    """
    Validate one council composition.

    Pure and total: never raises. A malformed argument fails closed to
    :data:`INVALID` carrying only :data:`MALFORMED_COUNCIL_INPUT`.

    :param composition: The council to validate.
    :param required_leads: Minimum lead seats (from the tier's
        governance core, e.g. ``2`` for an orchestrated project).
    :param required_architects: Minimum architect seats.
    :return: :data:`VALID` with no reason codes; :data:`DEGRADED` when
        the only violation is :data:`DIVERSITY_UNAVAILABLE`; otherwise
        :data:`INVALID`.
    """
    try:
        found = _collect_composition_codes(composition, required_leads, required_architects)
    except (AttributeError, TypeError, ValueError):
        return CompositionDecision(outcome=INVALID, reason_codes=(MALFORMED_COUNCIL_INPUT,))

    ordered = tuple(code for code in _COMPOSITION_REASON_CODE_ORDER if code in found)
    if not ordered:
        return CompositionDecision(outcome=VALID, reason_codes=())
    if ordered == (DIVERSITY_UNAVAILABLE,):
        return CompositionDecision(outcome=DEGRADED, reason_codes=ordered)
    return CompositionDecision(outcome=INVALID, reason_codes=ordered)


# ── Debate evaluation ────────────────────────────────────────────


def _final_stances(
    rebuttals: Sequence[CouncilRebuttal],
) -> dict[str, str]:
    """Each seat's final stance: its last entry in transcript order."""
    stances: dict[str, str] = {}
    for rebuttal in rebuttals:
        stances[rebuttal.seat_id] = rebuttal.stance
    return stances


def _collect_debate_codes(
    composition: CouncilComposition,
    proposals: Sequence[CouncilProposal],
    rebuttals: Sequence[CouncilRebuttal],
    decision: CouncilDecisionRecord,
    required_leads: int,
    required_architects: int,
) -> set[str]:
    codes: set[str] = set()

    composition_decision = validate_council_composition(
        composition, required_leads=required_leads, required_architects=required_architects
    )
    if composition_decision.outcome == INVALID:
        # A debate over a broken council proves nothing; per-entry
        # checks against unknown seats would only add noise.
        return {COMPOSITION_INVALID}

    seat_ids = {seat.seat_id for seat in composition.seats}
    family_by_seat = {seat.seat_id: seat.provider_family for seat in composition.seats}

    proposal_ids: set[str] = set()
    proposed_seats: set[str] = set()
    for proposal in proposals:
        if proposal.proposal_id in proposal_ids:
            codes.add(DUPLICATE_PROPOSAL_ID)
        proposal_ids.add(proposal.proposal_id)
        if proposal.seat_id not in seat_ids:
            codes.add(PROPOSAL_FROM_UNKNOWN_SEAT)
        elif proposal.seat_id in proposed_seats:
            # Blind round means exactly one proposal per seat, not "at
            # least one": extra proposals dilute the other seats' weight.
            codes.add(MULTIPLE_PROPOSALS_FROM_SEAT)
        else:
            proposed_seats.add(proposal.seat_id)
        if proposal.round_index != 1:
            codes.add(BLIND_PROPOSAL_NOT_ROUND_ONE)
        if proposal.declared_inputs:
            codes.add(BLIND_PROPOSAL_REFERENCES_PEER)

    # A seat the chair declares absent is excused from the round, but
    # only while enough seats remain to deliberate: an excuse that
    # shrinks the council below quorum would let one voice pass for a
    # council, which is the opposite of what the absence rule is for.
    absent = set(decision.absent_seat_ids)
    if not absent <= seat_ids:
        codes.add(DISSENT_FROM_UNKNOWN_SEAT)
        absent &= seat_ids
    excused = absent if len(seat_ids) - len(absent) >= MIN_COUNCIL_QUORUM else set()
    if excused:
        codes.add(SEAT_ABSENT_AT_QUORUM)
    expected_seats = seat_ids - excused

    if not expected_seats <= proposed_seats:
        codes.add(BLIND_ROUND_INCOMPLETE)

    rebuttal_ids: set[str] = set()
    for rebuttal in rebuttals:
        if rebuttal.rebuttal_id in rebuttal_ids:
            codes.add(DUPLICATE_REBUTTAL_ID)
        rebuttal_ids.add(rebuttal.rebuttal_id)
        if rebuttal.seat_id not in seat_ids:
            codes.add(REBUTTAL_FROM_UNKNOWN_SEAT)
        if rebuttal.round_index < 2:
            codes.add(REBUTTAL_ROUND_INVALID)
        if not rebuttal.references:
            codes.add(REBUTTAL_NO_REFERENCES)
        elif any(ref not in proposal_ids for ref in rebuttal.references):
            codes.add(REBUTTAL_UNKNOWN_REFERENCE)
        if rebuttal.stance not in _KNOWN_STANCES:
            codes.add(REBUTTAL_STANCE_UNKNOWN)

    # Every non-chair seat must state a stance: a "debate" where nobody
    # responded is two monologues plus a decision, and the dissent-
    # preservation rule below cannot fire on a seat with no final stance.
    responded_seats = {rebuttal.seat_id for rebuttal in rebuttals}
    silent_seats = expected_seats - responded_seats - {composition.chair_seat_id}
    if silent_seats:
        codes.add(DEBATE_ROUND_INCOMPLETE)

    if decision.chair_seat_id != composition.chair_seat_id:
        codes.add(DECISION_NOT_BY_CHAIR)

    if any(pid not in proposal_ids for pid in decision.adopted_proposal_ids):
        codes.add(DECISION_ADOPTS_UNKNOWN_PROPOSAL)

    if (
        not decision.adopted_proposal_ids
        and not decision.escalate_to_user
        and not decision.expansion_requested
    ):
        codes.add(DECISION_ADOPTS_NOTHING)

    dissent_seats: set[str] = set()
    for dissent in decision.dissents:
        if dissent.seat_id not in seat_ids:
            codes.add(DISSENT_FROM_UNKNOWN_SEAT)
        dissent_seats.add(dissent.seat_id)

    chair_family = family_by_seat.get(composition.chair_seat_id, "")
    stances = _final_stances([rebuttal for rebuttal in rebuttals if rebuttal.seat_id in seat_ids])
    for seat_id, stance in stances.items():
        if stance != STANCE_OBJECT:
            continue
        if seat_id not in dissent_seats:
            codes.add(DISSENT_ERASED)
        if (
            family_by_seat.get(seat_id, "") != chair_family
            and not decision.escalate_to_user
            and not decision.expansion_requested
        ):
            codes.add(UNRESOLVED_CROSS_FAMILY_DISSENT)

    if composition_decision.outcome == DEGRADED:
        codes.add(DIVERSITY_UNAVAILABLE)

    return codes


def evaluate_council_debate(
    composition: CouncilComposition,
    proposals: Sequence[CouncilProposal],
    rebuttals: Sequence[CouncilRebuttal],
    decision: CouncilDecisionRecord,
    required_leads: int = 1,
    required_architects: int = 1,
) -> DebateDecision:
    """
    Evaluate one complete council debate transcript.

    Pure and total: never raises. A malformed argument fails closed to
    :data:`INVALID` carrying only :data:`MALFORMED_DEBATE_INPUT`.

    :param composition: The council that debated.
    :param proposals: Every blind round-1 proposal, in transcript
        order.
    :param rebuttals: Every later-round entry, in transcript order —
        the order defines each seat's final stance.
    :param decision: The chair's decision record.
    :param required_leads: Minimum lead seats — pass the fingerprint's
        ``governance_core.leads`` (e.g. ``2`` for an orchestrated
        project) so a too-small council cannot pass the debate gate.
    :param required_architects: Minimum architect seats, same source.
    :return: :data:`VALID` with no reason codes; :data:`DEGRADED` when
        the only finding is the composition's
        :data:`DIVERSITY_UNAVAILABLE`; otherwise :data:`INVALID`.
    """
    try:
        found = _collect_debate_codes(
            composition, proposals, rebuttals, decision, required_leads, required_architects
        )
    except (AttributeError, TypeError, ValueError):
        return DebateDecision(outcome=INVALID, reason_codes=(MALFORMED_DEBATE_INPUT,))

    ordered = tuple(code for code in _DEBATE_REASON_CODE_ORDER if code in found)
    if not found:
        return DebateDecision(outcome=VALID, reason_codes=())
    if found <= _DEGRADING_CODES:
        return DebateDecision(outcome=DEGRADED, reason_codes=ordered)
    return DebateDecision(outcome=INVALID, reason_codes=ordered)
