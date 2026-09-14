"""
Team blueprint versions and their compile validation.

Implements the "Team Blueprint Contract" slice of the approved
universal multi-model team orchestration design: an immutable
blueprint version carries a roster of seats — each with a role key, a
provider family, a mutation class, a scope, an effort ceiling, and a
written reason for existing — plus explicit review bindings. A pure
validator rejects a blueprint before anything is provisioned when it
violates the contract:

- forbidden efforts (``max``, ``ultra``, ``ultracode``) are
  hard-denied; only ``low``/``medium``/``high``/``xhigh`` exist;
- leadership and every evaluative capability (lead, architect,
  reviewer, critic, QA, auditor — or any seat *declared* evaluative,
  regardless of its user-facing role label) is strictly read-only;
- one writer per scope: writer scopes must be canonical (relative,
  ``/``-separated, no empty/``.``/``..`` segments), and two mutating
  seats may not share a scope or nest one scope inside another;
- every seat needs a reason; roster size alone is never a quality
  metric;
- every mutating seat must appear as the producer of at least one
  review binding — no writer accepts its own work;
- review bindings must reference roster agents, must not be
  self-review, must cross provider families, and the reviewer must be
  a non-mutating seat.

Reason codes, in canonical priority order:

1. ``MALFORMED_BLUEPRINT_INPUT`` — reported alone.
2. ``BLUEPRINT_ID_MISSING``
3. ``BLUEPRINT_VERSION_INVALID``
4. ``UNKNOWN_TIER``
5. ``EMPTY_ROSTER``
6. ``DUPLICATE_AGENT_NAME``
7. ``SEAT_NAME_MISSING``
8. ``SEAT_ROLE_MISSING``
9. ``SEAT_FAMILY_MISSING``
10. ``SEAT_REASON_MISSING``
11. ``UNKNOWN_MUTATION_CLASS``
12. ``FORBIDDEN_EFFORT``
13. ``UNKNOWN_EFFORT``
14. ``EVALUATIVE_SEAT_WITH_MUTATION``
15. ``WRITER_SCOPE_MISSING``
16. ``MALFORMED_WRITER_SCOPE``
17. ``OVERLAPPING_WRITER_SCOPES``
18. ``REVIEW_BINDING_UNKNOWN_AGENT``
19. ``SELF_REVIEW_BINDING``
20. ``REVIEW_FAMILY_NOT_INDEPENDENT``
21. ``REVIEW_BINDING_REVIEWER_MUTATES``
22. ``WRITER_WITHOUT_REVIEW_BINDING``
"""

from __future__ import annotations

from dataclasses import dataclass

from omnigent.orchestration.task_fingerprint import (
    TIER_ADVISORY_COUNCIL,
    TIER_ORCHESTRATED_PROJECT,
    TIER_SOLO,
)

# ── Outcomes ─────────────────────────────────────────────────────

VALID = "VALID"
INVALID = "INVALID"

# ── Mutation classes ─────────────────────────────────────────────

MUTATION_NONE = "none"
MUTATION_SOURCE = "source"
MUTATION_ARTIFACT = "artifact"
MUTATION_EXTERNAL = "external"

_KNOWN_MUTATION_CLASSES = frozenset(
    {MUTATION_NONE, MUTATION_SOURCE, MUTATION_ARTIFACT, MUTATION_EXTERNAL}
)

# ── Efforts ──────────────────────────────────────────────────────

EFFORT_LOW = "low"
EFFORT_MEDIUM = "medium"
EFFORT_HIGH = "high"
EFFORT_XHIGH = "xhigh"

_ALLOWED_EFFORTS = frozenset({EFFORT_LOW, EFFORT_MEDIUM, EFFORT_HIGH, EFFORT_XHIGH})
_FORBIDDEN_EFFORTS = frozenset({"max", "ultra", "ultracode"})

# ── Role keys ────────────────────────────────────────────────────

ROLE_LEAD = "lead"
ROLE_ARCHITECT = "architect"

# Canonical evaluative role keys. A seat with one of these role keys is
# evaluative even when its ``evaluative`` flag was (mis)declared False;
# the flag can only add evaluative seats, never exempt them.
_EVALUATIVE_ROLE_KEYS = frozenset(
    {ROLE_LEAD, ROLE_ARCHITECT, "reviewer", "critic", "qa", "auditor"}
)

_KNOWN_TIERS = frozenset({TIER_SOLO, TIER_ADVISORY_COUNCIL, TIER_ORCHESTRATED_PROJECT})

# ── Reason codes ─────────────────────────────────────────────────

MALFORMED_BLUEPRINT_INPUT = "MALFORMED_BLUEPRINT_INPUT"
BLUEPRINT_ID_MISSING = "BLUEPRINT_ID_MISSING"
BLUEPRINT_VERSION_INVALID = "BLUEPRINT_VERSION_INVALID"
UNKNOWN_TIER = "UNKNOWN_TIER"
EMPTY_ROSTER = "EMPTY_ROSTER"
DUPLICATE_AGENT_NAME = "DUPLICATE_AGENT_NAME"
SEAT_NAME_MISSING = "SEAT_NAME_MISSING"
SEAT_ROLE_MISSING = "SEAT_ROLE_MISSING"
SEAT_FAMILY_MISSING = "SEAT_FAMILY_MISSING"
SEAT_REASON_MISSING = "SEAT_REASON_MISSING"
UNKNOWN_MUTATION_CLASS = "UNKNOWN_MUTATION_CLASS"
FORBIDDEN_EFFORT = "FORBIDDEN_EFFORT"
UNKNOWN_EFFORT = "UNKNOWN_EFFORT"
EVALUATIVE_SEAT_WITH_MUTATION = "EVALUATIVE_SEAT_WITH_MUTATION"
WRITER_SCOPE_MISSING = "WRITER_SCOPE_MISSING"
MALFORMED_WRITER_SCOPE = "MALFORMED_WRITER_SCOPE"
OVERLAPPING_WRITER_SCOPES = "OVERLAPPING_WRITER_SCOPES"
REVIEW_BINDING_UNKNOWN_AGENT = "REVIEW_BINDING_UNKNOWN_AGENT"
SELF_REVIEW_BINDING = "SELF_REVIEW_BINDING"
REVIEW_FAMILY_NOT_INDEPENDENT = "REVIEW_FAMILY_NOT_INDEPENDENT"
REVIEW_BINDING_REVIEWER_MUTATES = "REVIEW_BINDING_REVIEWER_MUTATES"
WRITER_WITHOUT_REVIEW_BINDING = "WRITER_WITHOUT_REVIEW_BINDING"

_REASON_CODE_ORDER: tuple[str, ...] = (
    MALFORMED_BLUEPRINT_INPUT,
    BLUEPRINT_ID_MISSING,
    BLUEPRINT_VERSION_INVALID,
    UNKNOWN_TIER,
    EMPTY_ROSTER,
    DUPLICATE_AGENT_NAME,
    SEAT_NAME_MISSING,
    SEAT_ROLE_MISSING,
    SEAT_FAMILY_MISSING,
    SEAT_REASON_MISSING,
    UNKNOWN_MUTATION_CLASS,
    FORBIDDEN_EFFORT,
    UNKNOWN_EFFORT,
    EVALUATIVE_SEAT_WITH_MUTATION,
    WRITER_SCOPE_MISSING,
    MALFORMED_WRITER_SCOPE,
    OVERLAPPING_WRITER_SCOPES,
    REVIEW_BINDING_UNKNOWN_AGENT,
    SELF_REVIEW_BINDING,
    REVIEW_FAMILY_NOT_INDEPENDENT,
    REVIEW_BINDING_REVIEWER_MUTATES,
    WRITER_WITHOUT_REVIEW_BINDING,
)


# ── Domain types (immutable) ───────────────────────────────────────


@dataclass(frozen=True, slots=True)
class RosterSeat:
    """
    One seat in a blueprint roster.

    :param agent_name: Unique agent name within the roster.
    :param role_key: Extensible role key (e.g. ``"lead"``,
        ``"developer"``, ``"reviewer"``, ``"level-designer"``).
    :param provider_family: The seat's model/vendor family.
    :param mutation_class: One of the ``MUTATION_*`` constants.
        :data:`MUTATION_NONE` means strictly read-only.
    :param scope: The exclusive scope a mutating seat owns (a
        ``/``-separated path-like string). Empty for read-only seats.
    :param effort: One of ``low``/``medium``/``high``/``xhigh``.
    :param reason: Why this seat exists — which distinct competence,
        independent opinion, or verifiable node it closes.
    :param evaluative: Declares this seat's capability evaluative
        (critic-like) regardless of its role label. Evaluative seats
        must be read-only. Canonical evaluative role keys are treated
        as evaluative even when this flag is False.
    """

    agent_name: str
    role_key: str
    provider_family: str
    mutation_class: str
    scope: str
    effort: str
    reason: str
    evaluative: bool = False


@dataclass(frozen=True, slots=True)
class ReviewBinding:
    """One producer→independent-reviewer edge inside a blueprint."""

    producer_agent_name: str
    reviewer_agent_name: str


@dataclass(frozen=True, slots=True)
class TeamBlueprint:
    """
    One immutable blueprint version.

    :param blueprint_id: Stable identifier shared by all versions of
        one team's blueprint chain.
    :param version: Monotonic version, starting at ``1``.
    :param parent_version: The version this one was derived from, or
        ``None`` for the first version. Must be a positive integer
        strictly below ``version``.
    :param tier: The orchestration tier this blueprint serves; one of
        the ``TIER_*`` constants from
        :mod:`omnigent.orchestration.task_fingerprint`.
    :param roster: Every seat this version creates or revives.
    :param review_bindings: Explicit independent-review edges.
    """

    blueprint_id: str
    version: int
    parent_version: int | None
    tier: str
    roster: tuple[RosterSeat, ...]
    review_bindings: tuple[ReviewBinding, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "roster", tuple(self.roster))
        object.__setattr__(self, "review_bindings", tuple(self.review_bindings))


@dataclass(frozen=True, slots=True)
class BlueprintDecision:
    """Outcome of :func:`validate_team_blueprint`."""

    outcome: str
    reason_codes: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason_codes", tuple(self.reason_codes))


# ── Validation ───────────────────────────────────────────────────


def _is_evaluative(seat: RosterSeat) -> bool:
    return seat.evaluative or seat.role_key in _EVALUATIVE_ROLE_KEYS


def _is_canonical_scope(scope: str) -> bool:
    """A writer scope must be canonical before the nest check means
    anything: relative, ``/``-separated, no empty/``.``/``..`` segments,
    no backslashes, no surrounding whitespace. ``"src/core/"`` or
    ``"src/../other"`` would otherwise dodge the overlap comparison."""
    if not scope or scope != scope.strip():
        return False
    if "\\" in scope or scope.startswith("/"):
        return False
    return all(segment not in ("", ".", "..") for segment in scope.split("/"))


def _scopes_overlap(left: str, right: str) -> bool:
    """Two canonical scopes overlap when equal or one nests inside the
    other."""
    left_segments = left.split("/")
    right_segments = right.split("/")
    shorter = min(len(left_segments), len(right_segments))
    return left_segments[:shorter] == right_segments[:shorter]


def _collect_reason_codes(blueprint: TeamBlueprint) -> set[str]:
    codes: set[str] = set()

    if not blueprint.blueprint_id:
        codes.add(BLUEPRINT_ID_MISSING)

    version_valid = isinstance(blueprint.version, int) and blueprint.version >= 1
    if not version_valid:
        codes.add(BLUEPRINT_VERSION_INVALID)
    parent = blueprint.parent_version
    if parent is not None and (
        not isinstance(parent, int)
        or parent < 1
        or (version_valid and parent >= blueprint.version)
    ):
        codes.add(BLUEPRINT_VERSION_INVALID)

    if blueprint.tier not in _KNOWN_TIERS:
        codes.add(UNKNOWN_TIER)

    roster = blueprint.roster
    if not roster:
        codes.add(EMPTY_ROSTER)

    seen_names: set[str] = set()
    writer_scopes: list[str] = []
    for seat in roster:
        if not seat.agent_name:
            codes.add(SEAT_NAME_MISSING)
        elif seat.agent_name in seen_names:
            codes.add(DUPLICATE_AGENT_NAME)
        else:
            seen_names.add(seat.agent_name)

        if not seat.role_key:
            codes.add(SEAT_ROLE_MISSING)
        if not seat.provider_family:
            codes.add(SEAT_FAMILY_MISSING)
        if not seat.reason:
            codes.add(SEAT_REASON_MISSING)

        if seat.mutation_class not in _KNOWN_MUTATION_CLASSES:
            codes.add(UNKNOWN_MUTATION_CLASS)

        if seat.effort in _FORBIDDEN_EFFORTS:
            codes.add(FORBIDDEN_EFFORT)
        elif seat.effort not in _ALLOWED_EFFORTS:
            codes.add(UNKNOWN_EFFORT)

        mutates = (
            seat.mutation_class in _KNOWN_MUTATION_CLASSES and seat.mutation_class != MUTATION_NONE
        )
        if mutates and _is_evaluative(seat):
            codes.add(EVALUATIVE_SEAT_WITH_MUTATION)
        if mutates:
            if not seat.scope:
                codes.add(WRITER_SCOPE_MISSING)
            elif not _is_canonical_scope(seat.scope):
                codes.add(MALFORMED_WRITER_SCOPE)
            else:
                if any(_scopes_overlap(seat.scope, owned) for owned in writer_scopes):
                    codes.add(OVERLAPPING_WRITER_SCOPES)
                writer_scopes.append(seat.scope)

    seats_by_name = {seat.agent_name: seat for seat in roster if seat.agent_name}
    reviewed_producers = {binding.producer_agent_name for binding in blueprint.review_bindings}
    for seat in roster:
        if (
            seat.mutation_class in _KNOWN_MUTATION_CLASSES
            and seat.mutation_class != MUTATION_NONE
            and seat.agent_name
            and seat.agent_name not in reviewed_producers
        ):
            # The council law: no writer accepts its own work. A roster
            # that compiles a writer with no independent review edge is
            # a silent self-acceptance path.
            codes.add(WRITER_WITHOUT_REVIEW_BINDING)
    for binding in blueprint.review_bindings:
        producer = seats_by_name.get(binding.producer_agent_name)
        reviewer = seats_by_name.get(binding.reviewer_agent_name)
        if producer is None or reviewer is None:
            codes.add(REVIEW_BINDING_UNKNOWN_AGENT)
            continue
        if binding.producer_agent_name == binding.reviewer_agent_name:
            codes.add(SELF_REVIEW_BINDING)
            continue
        if producer.provider_family and producer.provider_family == reviewer.provider_family:
            codes.add(REVIEW_FAMILY_NOT_INDEPENDENT)
        if reviewer.mutation_class != MUTATION_NONE:
            codes.add(REVIEW_BINDING_REVIEWER_MUTATES)

    return codes


def validate_team_blueprint(blueprint: TeamBlueprint) -> BlueprintDecision:
    """
    Validate one blueprint version against the compile contract.

    Pure and total: never raises. A malformed argument fails closed to
    :data:`INVALID` carrying only :data:`MALFORMED_BLUEPRINT_INPUT`.

    :param blueprint: The blueprint version to validate.
    :return: :data:`VALID` with no reason codes, or :data:`INVALID`
        with every violation in canonical priority order.
    """
    try:
        found = _collect_reason_codes(blueprint)
    except (AttributeError, TypeError, ValueError):
        return BlueprintDecision(outcome=INVALID, reason_codes=(MALFORMED_BLUEPRINT_INPUT,))
    ordered = tuple(code for code in _REASON_CODE_ORDER if code in found)
    outcome = INVALID if ordered else VALID
    return BlueprintDecision(outcome=outcome, reason_codes=ordered)
