"""
FS-COUNCIL-QUORUM-01 — the pure council round-closing kernel.

The measured failure
--------------------

A project council of three seats opened its blind round and one seat
(``delivery``, a Grok route) never sent ``propose``. The governance
transition advanced the phase on ``len(proposals) == 3`` and nothing
else, so ``phase`` stayed ``blind`` forever: the two seats that had
answered could not debate, the chair could not decide, and the whole
wave stalled behind one silent participant. ``limits`` already carried
``time_budget_seconds``, but it only ever produced a reported
``deadline_at`` — no code path consumed it, so nothing timed out and
nothing escalated. The project was recoverable only by hand.

The rule this kernel states
---------------------------

A deliberation round closes when **every seat has answered, or when a
quorum has answered and the seats that have not have run out of
time**. Both halves are load-bearing:

- Without the quorum floor, a timeout would let a single seat decide
  alone, which is the opposite of a council. Below quorum the round
  waits however long it takes — the answer to "too few voices" is more
  voices, never a faster clock.
- Without the timeout, quorum alone would close rounds the moment two
  seats agreed, discarding a third seat that was merely slower than
  its peers. The timeout is what separates "absent" from "not finished
  typing".

A seat that misses its round is **recorded, not erased**: this kernel
names it in :attr:`QuorumVerdict.absent` so the caller can write the
non-participation into the decision record as a dissent. A council
that silently forgets who failed to speak looks exactly like a council
that was unanimous.

Deliberate non-goals
--------------------

- **Replacing the seat.** Whether to re-seat an absent participant on
  another provider is a roster decision with cost and authority
  implications; this kernel only reports that the seat was absent.
- **Deciding what the round produced.** Content, adoption and dissent
  semantics belong to :mod:`omnigent.orchestration.council`.
- **Knowing the time.** ``now`` and ``opened_at`` are supplied by the
  caller from the server clock, the same source the governance state
  already stamps ``timing`` with. A kernel that read the clock itself
  could not be replayed.

Wiring: :mod:`omnigent.orchestration.project_governance` calls this on
every ``propose``/``discuss`` submission, on the chair's ``advance``
action and at ``decide``.

Reason codes, in canonical priority order:

1. ``MALFORMED_QUORUM_INPUT`` — reported alone.
2. ``ROUND_NOT_OPENED`` — no server timestamp for this round, so no
   elapsed time can be proven and only unanimity may close it.
3. ``QUORUM_NOT_REACHED``
4. ``SEAT_TIMEOUT_PENDING``
5. ``SEAT_ABSENT_AT_QUORUM`` — the only code that accompanies
   ``advance``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

# ── Reason codes (canonical priority order) ──────────────────────

#: The seats, the submissions or the clock were not of the declared
#: shapes. Reported alone: malformed input says nothing about a round.
MALFORMED_QUORUM_INPUT = "MALFORMED_QUORUM_INPUT"
#: The round carries no server-stamped opening time, so no seat can be
#: shown to have run out of time.
ROUND_NOT_OPENED = "ROUND_NOT_OPENED"
#: Fewer seats answered than the minimum that makes a council.
QUORUM_NOT_REACHED = "QUORUM_NOT_REACHED"
#: Quorum is met but the silent seats still have time left.
SEAT_TIMEOUT_PENDING = "SEAT_TIMEOUT_PENDING"
#: The round closes with a quorum and at least one seat recorded
#: absent. Degrading, not blocking: it accompanies ``advance``.
SEAT_ABSENT_AT_QUORUM = "SEAT_ABSENT_AT_QUORUM"

_REASON_CODE_ORDER: tuple[str, ...] = (
    MALFORMED_QUORUM_INPUT,
    ROUND_NOT_OPENED,
    QUORUM_NOT_REACHED,
    SEAT_TIMEOUT_PENDING,
    SEAT_ABSENT_AT_QUORUM,
)

#: Two answering seats is the floor at which a council is still a
#: council. Stated as a default the caller may raise, never lowered
#: silently.
DEFAULT_MIN_QUORUM = 2

#: How long a seat may stay silent before the round may close without
#: it. Fifteen minutes is long enough for a slow provider and short
#: enough that a dead seat does not cost a working day.
DEFAULT_SEAT_TIMEOUT_SECONDS = 900


@dataclass(frozen=True, slots=True)
class QuorumVerdict:
    """
    Whether one deliberation round may close, and what it lost.

    :param advance: The round may close now.
    :param absent: Seat ids that have not submitted, in roster order.
        Populated whenever any seat is missing, whether or not the
        round advances — a caller that waits still wants to name who
        it is waiting for.
    :param reason_codes: Canonically ordered; empty exactly when every
        seat answered.
    :param remaining_s: Seconds still owed to the silent seats before
        the round may close on quorum. ``0.0`` once nothing is owed;
        ``None`` when it cannot be computed (malformed input, or a
        round with no recorded opening time).
    """

    advance: bool
    absent: tuple[str, ...] = ()
    reason_codes: tuple[str, ...] = ()
    remaining_s: float | None = None


def _identities(value: object) -> tuple[str, ...] | None:
    """Return *value* as a tuple of unique non-empty ids, else ``None``.

    A bare ``str`` is rejected rather than exploded into characters:
    ``"product"`` must never be read as seven single-letter seats.
    """
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        return None
    if not all(isinstance(item, str) and item for item in value):
        return None
    items = tuple(value)
    return items if len(set(items)) == len(items) else None


def _finite(value: object) -> bool:
    """Return whether *value* is a real number (never a bool)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def evaluate_quorum(
    seat_ids: Sequence[str],
    submitted_ids: Sequence[str],
    opened_at: float | None,
    now: float,
    *,
    min_quorum: int = DEFAULT_MIN_QUORUM,
    seat_timeout_s: float = DEFAULT_SEAT_TIMEOUT_SECONDS,
) -> QuorumVerdict:
    """
    Decide whether one deliberation round may close.

    Pure and total: never raises. A malformed argument fails closed to
    ``advance=False`` carrying only :data:`MALFORMED_QUORUM_INPUT` —
    the direction that keeps a round open, because closing one on an
    input nobody can read is the failure this kernel exists to stop.

    :param seat_ids: Every seat the round expects, in roster order.
    :param submitted_ids: Seats that have answered. Must name known
        seats; a submission from outside the roster is malformed.
    :param opened_at: Server time the round opened, or ``None`` when
        the round predates the timestamp. Without it only unanimity
        closes the round.
    :param now: Current server time, from the same clock.
    :param min_quorum: Fewest answering seats that may close a round.
    :param seat_timeout_s: How long a silent seat is waited for.
    :returns: A :class:`QuorumVerdict`.
    """
    seats = _identities(seat_ids)
    submitted = _identities(submitted_ids)
    if (
        seats is None
        or not seats
        or submitted is None
        or not set(submitted) <= set(seats)
        or not _finite(now)
        or (opened_at is not None and not _finite(opened_at))
        or not (isinstance(min_quorum, int) and not isinstance(min_quorum, bool))
        or min_quorum < 1
        or not _finite(seat_timeout_s)
        or seat_timeout_s <= 0
    ):
        return QuorumVerdict(advance=False, reason_codes=(MALFORMED_QUORUM_INPUT,))

    answered = set(submitted)
    absent = tuple(seat for seat in seats if seat not in answered)
    if not absent:
        return QuorumVerdict(advance=True, remaining_s=0.0)

    remaining = None if opened_at is None else max(0.0, seat_timeout_s - (now - opened_at))
    codes: list[str] = []
    if len(answered) < min_quorum:
        codes.append(QUORUM_NOT_REACHED)
    if opened_at is None:
        codes.append(ROUND_NOT_OPENED)
    elif not codes and remaining:
        codes.append(SEAT_TIMEOUT_PENDING)

    if codes:
        ordered = tuple(code for code in _REASON_CODE_ORDER if code in codes)
        return QuorumVerdict(
            advance=False, absent=absent, reason_codes=ordered, remaining_s=remaining
        )
    return QuorumVerdict(
        advance=True, absent=absent, reason_codes=(SEAT_ABSENT_AT_QUORUM,), remaining_s=0.0
    )


__all__ = [
    "DEFAULT_MIN_QUORUM",
    "DEFAULT_SEAT_TIMEOUT_SECONDS",
    "MALFORMED_QUORUM_INPUT",
    "QUORUM_NOT_REACHED",
    "ROUND_NOT_OPENED",
    "SEAT_ABSENT_AT_QUORUM",
    "SEAT_TIMEOUT_PENDING",
    "QuorumVerdict",
    "evaluate_quorum",
]
