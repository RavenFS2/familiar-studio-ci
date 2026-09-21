"""
Council roster membership kernel.

The dogfood council's chair decision v2 ruled that a council seat at
send time is a session carrying **server-reserved labels** — never a
spec flag, never same-tree topology alone. This module is the pure
decision layer for that ruling (the ``CouncilRoster`` follow-up the
council's arch-grok seat asked for): given the two sessions' reserved
label sets, decide whether a peer send is between two live seats of
the same council during the debate stage.

The dispatch adapter's job order (slice 03) becomes: gather snapshots
→ this roster kernel → the admission kernel
(:mod:`omnigent.orchestration.council_messaging`) → post. Both kernels
must allow; either denial is final. This module never talks to the
server — it judges label mappings it is handed, so the trust boundary
(labels are server-reserved, clients cannot seed or PATCH them) is the
wiring slice's obligation, stated here as the contract.

Rules encoded (chair decision v2 §1–2):

- both ends must be seats (``omnigent.council.seat`` exactly
  ``"true"``) of the SAME council (equal, non-empty
  ``omnigent.council.id``);
- the chair is not a legal peer endpoint in either direction — the
  chair drives children through ``sys_session_send``;
- peer sends exist only in the ``debate`` stage; both ends must carry
  ``omnigent.council.stage=debate``. Caller-supplied round numbers are
  irrelevant here by design;
- label values are strictly vocabularied: an unknown value for a
  reserved key is a malformed input, never coerced open or closed.

Reason codes, in canonical priority order:

1. ``MALFORMED_ROSTER_INPUT`` — reported alone.
2. ``CALLER_NOT_SEAT``
3. ``TARGET_NOT_SEAT``
4. ``CHAIR_PEER_FORBIDDEN``
5. ``COUNCIL_ID_MISSING``
6. ``COUNCIL_ID_MISMATCH``
7. ``STAGE_NOT_DEBATE``
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

# ── Outcomes ─────────────────────────────────────────────────────

ALLOWED = "ALLOWED"
DENIED = "DENIED"

# ── Reserved label keys and value vocabularies ───────────────────

# Reserved server-side label namespace: every council label lives
# under this prefix, and the server treats the whole namespace as
# runner-owned (clients cannot seed or PATCH it) so seat identity,
# stage, and the durable send counter cannot be forged.
LABEL_NAMESPACE = "omnigent.council."
LABEL_SEAT = "omnigent.council.seat"
LABEL_COUNCIL_ID = "omnigent.council.id"
LABEL_STAGE = "omnigent.council.stage"
LABEL_CHAIR = "omnigent.council.chair"

STAGE_BLIND = "blind"
STAGE_DEBATE = "debate"
STAGE_DECISION = "decision"

_KNOWN_STAGES = frozenset({STAGE_BLIND, STAGE_DEBATE, STAGE_DECISION})
_KNOWN_FLAGS = frozenset({"true", "false"})

# ── Reason codes ─────────────────────────────────────────────────

MALFORMED_ROSTER_INPUT = "MALFORMED_ROSTER_INPUT"
CALLER_NOT_SEAT = "CALLER_NOT_SEAT"
TARGET_NOT_SEAT = "TARGET_NOT_SEAT"
CHAIR_PEER_FORBIDDEN = "CHAIR_PEER_FORBIDDEN"
COUNCIL_ID_MISSING = "COUNCIL_ID_MISSING"
COUNCIL_ID_MISMATCH = "COUNCIL_ID_MISMATCH"
STAGE_NOT_DEBATE = "STAGE_NOT_DEBATE"

_REASON_CODE_ORDER: tuple[str, ...] = (
    MALFORMED_ROSTER_INPUT,
    CALLER_NOT_SEAT,
    TARGET_NOT_SEAT,
    CHAIR_PEER_FORBIDDEN,
    COUNCIL_ID_MISSING,
    COUNCIL_ID_MISMATCH,
    STAGE_NOT_DEBATE,
)


@dataclass(frozen=True, slots=True)
class RosterDecision:
    """Outcome of one :func:`evaluate_peer_membership` call."""

    outcome: str
    reason_codes: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason_codes", tuple(self.reason_codes))


# ── Label reading (strict) ───────────────────────────────────────


def _flag(labels: Mapping[str, str], key: str) -> bool:
    """Read a reserved boolean label. Absent means False; ``"true"`` /
    ``"false"`` mean themselves; any other value or a non-str raises —
    unknown reserved values are malformed, never coerced."""
    if key not in labels:
        return False
    value = labels[key]
    if not isinstance(value, str) or value not in _KNOWN_FLAGS:
        raise ValueError(f"malformed reserved flag: {key}")
    return value == "true"


def _council_id(labels: Mapping[str, str]) -> str:
    """Read the council id raw. Empty/whitespace-only reads as missing
    (handled by the caller); a REAL id carrying surrounding whitespace
    is malformed — stripping before compare would let ``"council-1"``
    match ``" council-1 "``, coercing a mismatch open."""
    value = labels.get(LABEL_COUNCIL_ID, "")
    if not isinstance(value, str):
        raise ValueError("malformed council id")
    if value.strip() and value != value.strip():
        raise ValueError("non-canonical council id")
    return value


def _stage(labels: Mapping[str, str]) -> str:
    """Absent stage reads as empty (not yet staged); a present value
    must be from the known vocabulary or the input is malformed."""
    if LABEL_STAGE not in labels:
        return ""
    value = labels[LABEL_STAGE]
    if not isinstance(value, str) or value not in _KNOWN_STAGES:
        raise ValueError("malformed stage label")
    return value


# ── Evaluation ───────────────────────────────────────────────────


def _collect_reason_codes(
    caller_labels: Mapping[str, str],
    target_labels: Mapping[str, str],
) -> set[str]:
    codes: set[str] = set()

    if not _flag(caller_labels, LABEL_SEAT):
        codes.add(CALLER_NOT_SEAT)
    if not _flag(target_labels, LABEL_SEAT):
        codes.add(TARGET_NOT_SEAT)

    if _flag(caller_labels, LABEL_CHAIR) or _flag(target_labels, LABEL_CHAIR):
        codes.add(CHAIR_PEER_FORBIDDEN)

    caller_council = _council_id(caller_labels)
    target_council = _council_id(target_labels)
    if not caller_council.strip() or not target_council.strip():
        codes.add(COUNCIL_ID_MISSING)
    elif caller_council != target_council:
        codes.add(COUNCIL_ID_MISMATCH)

    if _stage(caller_labels) != STAGE_DEBATE or _stage(target_labels) != STAGE_DEBATE:
        codes.add(STAGE_NOT_DEBATE)

    return codes


def evaluate_peer_membership(
    caller_labels: Mapping[str, str],
    target_labels: Mapping[str, str],
) -> RosterDecision:
    """
    Decide whether a peer send is between two seats of the same
    council in the debate stage.

    Pure and total: never raises. Malformed inputs — a non-mapping, a
    non-str reserved value, or an unknown value for a reserved key —
    fail closed to :data:`DENIED` carrying only
    :data:`MALFORMED_ROSTER_INPUT`. Unrelated (non-reserved) labels are
    ignored.

    :param caller_labels: The sending session's label mapping, as
        loaded from the server snapshot by the dispatch layer.
    :param target_labels: The receiving session's label mapping.
    :return: A :class:`RosterDecision`; :data:`ALLOWED` only when both
        ends are non-chair seats of the same council and both carry
        the ``debate`` stage.
    """
    try:
        found = _collect_reason_codes(caller_labels, target_labels)
    except (AttributeError, KeyError, TypeError, ValueError):
        return RosterDecision(outcome=DENIED, reason_codes=(MALFORMED_ROSTER_INPUT,))

    ordered = tuple(code for code in _REASON_CODE_ORDER if code in found)
    outcome = DENIED if ordered else ALLOWED
    return RosterDecision(outcome=outcome, reason_codes=ordered)


# ── Stage advance ────────────────────────────────────────────────

MALFORMED_ADVANCE_INPUT = "MALFORMED_ADVANCE_INPUT"
UNKNOWN_STAGE = "UNKNOWN_STAGE"
STAGE_SKIPPED = "STAGE_SKIPPED"
STAGE_REOPENED = "STAGE_REOPENED"
COUNCIL_STILL_BLIND = "COUNCIL_STILL_BLIND"
#: A seat the chair declared absent is still in the blind round, while
#: a quorum of seats reached the debate without it. Degrading, not
#: blocking: one seat that never answered used to hold every other
#: seat of the council in the round forever.
SEAT_ABSENT_AT_QUORUM = "SEAT_ABSENT_AT_QUORUM"

_ADVANCE_REASON_CODE_ORDER: tuple[str, ...] = (
    MALFORMED_ADVANCE_INPUT,
    UNKNOWN_STAGE,
    STAGE_SKIPPED,
    STAGE_REOPENED,
    COUNCIL_STILL_BLIND,
    SEAT_ABSENT_AT_QUORUM,
)

#: Fewest seats that must have left the blind round for a decision to
#: stand. An excuse that would drop the council below this excuses
#: nothing at all.
MIN_COUNCIL_QUORUM = 2

#: Stages a seat may move to, keyed by the stage it is in. A seat may
#: re-enter the stage it already holds: staging is idempotent, and a
#: second debate round restages the same seats. ``debate -> blind`` is
#: legal because an expanded council re-runs the blind round; every
#: other backward move is not.
_LEGAL_TRANSITIONS: dict[str, frozenset[str]] = {
    STAGE_BLIND: frozenset({STAGE_BLIND, STAGE_DEBATE}),
    STAGE_DEBATE: frozenset({STAGE_BLIND, STAGE_DEBATE, STAGE_DECISION}),
    STAGE_DECISION: frozenset({STAGE_DECISION}),
}


def _advance_reason_codes(
    requested_stage: str,
    target_labels: Sequence[Mapping[str, str]],
    council_labels: Sequence[Mapping[str, str]],
    absent_labels: Sequence[Mapping[str, str]],
) -> set[str]:
    codes: set[str] = set()
    if requested_stage not in _KNOWN_STAGES:
        # Nothing else can be judged against a stage that does not exist.
        return {UNKNOWN_STAGE}
    if not target_labels:
        raise ValueError("no targets to stage")

    for labels in target_labels:
        current = _stage(labels)
        allowed = _LEGAL_TRANSITIONS.get(current)
        if allowed is None:
            codes.add(UNKNOWN_STAGE)
        elif requested_stage not in allowed:
            codes.add(STAGE_REOPENED if current == STAGE_DECISION else STAGE_SKIPPED)

    if requested_stage == STAGE_DECISION:
        if not council_labels:
            # The roster is what proves the blind round finished. Without
            # it the caller cannot show that, so it has not.
            raise ValueError("a decision transition needs the council roster")
        blind = sum(1 for labels in council_labels if _stage(labels) == STAGE_BLIND)
        # An excuse must describe a seat that is actually still blind,
        # and it may not shrink the deliberating council below quorum.
        # Either way it counts for nothing rather than for less: a
        # partially honoured excuse would close a round on a count
        # nobody declared.
        excused = sum(1 for labels in absent_labels if _stage(labels) == STAGE_BLIND)
        if excused != len(absent_labels) or len(council_labels) - excused < MIN_COUNCIL_QUORUM:
            excused = 0
        if blind > excused:
            codes.add(COUNCIL_STILL_BLIND)
        elif excused:
            codes.add(SEAT_ABSENT_AT_QUORUM)

    return codes


def evaluate_stage_advance(
    requested_stage: str,
    target_labels: Sequence[Mapping[str, str]],
    council_labels: Sequence[Mapping[str, str]] = (),
    *,
    absent_labels: Sequence[Mapping[str, str]] = (),
) -> RosterDecision:
    """
    Decide whether a chair may move seats to *requested_stage*.

    The stage label is the council's memory of how far it has actually
    got, and it is written only by the dispatch, never by an agent. So
    the labels are what this reads: a chair cannot reach the decision
    stage by asserting it, only by having passed through the rounds.

    Two rules, both fail-closed. Per seat, the move must be legal from
    the stage that seat is in -- ``blind -> decision`` skips the debate
    and is refused. Council-wide, no seat may be moved to ``decision``
    while any seat is still in ``blind``: a decision recorded over a
    seat that never left the blind round is a decision taken without
    it, which is the failure the dissent rules exist to prevent.

    Pure and total: never raises. Malformed inputs -- a non-mapping, an
    unknown reserved value, no targets, or a decision requested without
    the roster that would prove the blind round finished -- fail closed
    to :data:`DENIED` carrying only :data:`MALFORMED_ADVANCE_INPUT`.

    :param requested_stage: The stage the chair is moving seats to.
    :param target_labels: Label mappings of the seats being moved, as
        loaded from the server snapshots by the dispatch layer.
    :param council_labels: Label mappings of every seat of this
        council, including the ones not being moved. Required when
        *requested_stage* is ``decision``; ignored otherwise.
    :param absent_labels: Label mappings of seats the chair declares
        absent — seats that never answered their round. Each must
        itself still be in ``blind``, and a quorum must remain without
        them; then the decision proceeds carrying
        :data:`SEAT_ABSENT_AT_QUORUM` instead of being blocked.
    :return: A :class:`RosterDecision`; :data:`ALLOWED` when every seat
        may legally make the move, possibly with
        :data:`SEAT_ABSENT_AT_QUORUM` recorded.
    """
    try:
        found = _advance_reason_codes(
            requested_stage, target_labels, council_labels, absent_labels
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return RosterDecision(outcome=DENIED, reason_codes=(MALFORMED_ADVANCE_INPUT,))

    ordered = tuple(code for code in _ADVANCE_REASON_CODE_ORDER if code in found)
    blocking = found - {SEAT_ABSENT_AT_QUORUM}
    return RosterDecision(outcome=DENIED if blocking else ALLOWED, reason_codes=ordered)
