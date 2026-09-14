"""
FS-WAVE-01 — the pure active-wave admission kernel.

:mod:`omnigent.orchestration.team_blueprint` is the compile-time half of
the orchestration contract: it validates a blueprint version before
anything is provisioned. This module is the runtime half. The
orchestration design separates a roster (all durable seats) from the
active wave (the subset actually running in the current stage) and from
raw concurrency (turns in flight), and this platform's standing rules
make the difference binding: a wide roster is fine, but one launches
only what is independent by scope and within provider limits. That
discipline has lived in prompts and coordination documents so far —
exactly the places a loaded model stops consulting under pressure.
This kernel is the deterministic floor under it.

One question, answered totally and fail-closed: **may this seat start
now, given what is already running?** Three inputs decide:

- **Scope exclusivity** — one mutating scope has one owner. A request
  whose canonical scope equals or nests a scope held by a running seat
  (or vice versa) is refused, naming the blocking seats. Read-only
  seats (empty scopes) neither block nor get blocked. The rule is
  unconditional: it is the runtime twin of the blueprint compiler's
  ``OVERLAPPING_WRITER_SCOPES``, and it holds whether or not the work
  was ever declared through a blueprint.
- **Duplicate dispatch** — the same seat id already running is refused
  rather than silently double-spawned. Retries belong to the runner's
  supervision, not to a second admission of a live seat.
- **Concurrency ceilings** — a global seat cap and a
  per-provider-family cap, both optional. Absence of a declared cap is
  not fail-open: the two rules above are the safety invariants and hold
  without any declaration. A cap is a resource policy the caller must
  state, and the kernel enforces exactly what is stated — inventing a
  default cap would let an undeclared number silently shape the wave.

Deliberate non-goals: token forecasting, provider quota accounting and
effort ceilings need runtime accounting that pure kernels in this
package do not carry. A scheduler composes them on top of the verdicts
this kernel returns. Scope strings use the same canonical form as
blueprint writer scopes (relative, ``/``-separated, no empty/``.``/
``..`` segments); comparison is case-sensitive, as in the blueprint
compiler — normalising case is the caller's job, and refusing to guess
keeps every refusal explainable.

The scope helpers below deliberately mirror
:mod:`omnigent.orchestration.team_blueprint` instead of importing its
private functions; the drift guard in the tests asserts the two stay
behaviourally identical.

Wiring: reachable directly, and through the governance kernel policy
(:mod:`omnigent.policies.builtins.governance_kernels`), which projects
its inputs out of a runtime event and reports ``report_only`` until
promoted. The outcome vocabulary (``ADMITTED`` / ``REFUSED``) is
intentionally two-valued so a declaration maps it onto the severity
ladder without special cases.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

# ── Outcomes ─────────────────────────────────────────────────────

#: The seat may start now.
ADMITTED = "ADMITTED"
#: The seat may not start now; ``reason_codes`` say why.
REFUSED = "REFUSED"

# ── Reason codes (canonical priority order) ──────────────────────

#: The request, the running set or the limits were not of the declared
#: shapes (or a required identity field was empty). Reported alone: a
#: malformed input says nothing about the wave.
MALFORMED_ADMISSION_INPUT = "MALFORMED_ADMISSION_INPUT"
#: A requested scope is not canonical, so overlap comparison would be
#: meaningless for it.
SEAT_SCOPE_NOT_CANONICAL = "SEAT_SCOPE_NOT_CANONICAL"
#: The seat id is already in the running set — a duplicate dispatch.
SEAT_ALREADY_RUNNING = "SEAT_ALREADY_RUNNING"
#: A requested scope equals or nests a scope held by a running seat
#: (or a running scope nests inside the requested one).
SCOPE_HELD_BY_RUNNING_SEAT = "SCOPE_HELD_BY_RUNNING_SEAT"
#: The global concurrency ceiling is already reached.
WAVE_SEAT_LIMIT_REACHED = "WAVE_SEAT_LIMIT_REACHED"
#: The per-family concurrency ceiling is already reached for this
#: seat's provider family.
FAMILY_SEAT_LIMIT_REACHED = "FAMILY_SEAT_LIMIT_REACHED"

_REASON_CODE_ORDER: tuple[str, ...] = (
    MALFORMED_ADMISSION_INPUT,
    SEAT_SCOPE_NOT_CANONICAL,
    SEAT_ALREADY_RUNNING,
    SCOPE_HELD_BY_RUNNING_SEAT,
    WAVE_SEAT_LIMIT_REACHED,
    FAMILY_SEAT_LIMIT_REACHED,
)


# ── Domain types (immutable) ───────────────────────────────────────


@dataclass(frozen=True, slots=True)
class RunningSeat:
    """
    One seat currently admitted and running.

    :param seat_id: The identifier under which the seat was admitted.
        Duplicate dispatch is detected against it.
    :param agent_name: Human-facing agent name; informational.
    :param provider_family: The seat's model/vendor family, e.g.
        ``"anthropic"``. Independent-review reasoning lives in the
        blueprint; here the family drives the per-family ceiling.
    :param scopes: Canonical writer scopes the seat currently holds.
        Empty means strictly read-only.
    """

    seat_id: str
    agent_name: str
    provider_family: str
    scopes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        raw = self.scopes
        if isinstance(raw, (tuple, list)) and all(isinstance(s, str) for s in raw):
            object.__setattr__(self, "scopes", tuple(raw))
        # Anything else is left untouched on purpose: validation then
        # fails the admission closed instead of tuple() laundering
        # malformed input (a bare "src/api" would explode into
        # single-character scopes and dodge scope exclusivity).


@dataclass(frozen=True, slots=True)
class AdmissionRequest:
    """
    One seat asking to start now.

    Field semantics match :class:`RunningSeat`; ``scopes`` empty means
    a read-only seat (a reviewer, an explorer), which is never blocked
    by scope exclusivity and never blocks one.
    """

    seat_id: str
    agent_name: str
    provider_family: str
    scopes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        raw = self.scopes
        if isinstance(raw, (tuple, list)) and all(isinstance(s, str) for s in raw):
            object.__setattr__(self, "scopes", tuple(raw))
        # Anything else is left untouched on purpose: validation then
        # fails the admission closed instead of tuple() laundering
        # malformed input (a bare "src/api" would explode into
        # single-character scopes and dodge scope exclusivity).


@dataclass(frozen=True, slots=True)
class WaveLimits:
    """
    Declared concurrency ceilings for the current wave.

    Both fields are optional. ``None`` means "no ceiling declared" —
    the kernel then enforces none, rather than inventing one.

    :param max_concurrent_seats: Maximum seats allowed to run at once,
        counting the seat being admitted.
    :param max_seats_per_family: Maximum seats allowed per provider
        family, counting the seat being admitted.
    """

    max_concurrent_seats: int | None = None
    max_seats_per_family: int | None = None


@dataclass(frozen=True, slots=True)
class WaveAdmissionDecision:
    """
    Outcome of :func:`admit_seat` (or one element of
    :func:`admit_wave`).

    :param outcome: :data:`ADMITTED` or :data:`REFUSED`.
    :param reason_codes: Every violation in canonical priority order;
        empty exactly when :data:`ADMITTED`.
    :param blocking_seats: ``seat_id``\\ s of running seats that caused
        a :data:`SCOPE_HELD_BY_RUNNING_SEAT` or
        :data:`SEAT_ALREADY_RUNNING` or
        :data:`FAMILY_SEAT_LIMIT_REACHED` refusal, sorted and
        de-duplicated. Ceiling-only refusals
        (:data:`WAVE_SEAT_LIMIT_REACHED`) name no seats: the count is
        the evidence.
    """

    outcome: str
    reason_codes: tuple[str, ...]
    blocking_seats: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason_codes", tuple(self.reason_codes))
        object.__setattr__(self, "blocking_seats", tuple(self.blocking_seats))


# ── Scope helpers (mirror team_blueprint; drift-guarded in tests) ──


def _is_canonical_scope(scope: object) -> bool:
    """Same contract as ``team_blueprint._is_canonical_scope``: relative,
    ``/``-separated, no empty/``.``/``..`` segments, no backslashes, no
    surrounding whitespace."""
    if not isinstance(scope, str) or not scope or scope != scope.strip():
        return False
    if "\\" in scope or scope.startswith("/"):
        return False
    return all(segment not in ("", ".", "..") for segment in scope.split("/"))


def _scopes_overlap(left: str, right: str) -> bool:
    """Same contract as ``team_blueprint._scopes_overlap``: two canonical
    scopes overlap when equal or one nests inside the other."""
    left_segments = left.split("/")
    right_segments = right.split("/")
    shorter = min(len(left_segments), len(right_segments))
    return left_segments[:shorter] == right_segments[:shorter]


# ── Validation ───────────────────────────────────────────────────


def _valid_identity(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _valid_scopes(value: object) -> bool:
    if not isinstance(value, tuple) or not all(isinstance(s, str) for s in value):
        return False
    return True


def _valid_limit(value: object) -> bool:
    if value is None:
        return True
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _collect_reason_codes(
    request: AdmissionRequest,
    running: Sequence[RunningSeat],
    limits: WaveLimits,
) -> tuple[set[str], set[str]]:
    """Return ``(codes, blocking_seat_ids)`` for one admission request."""
    codes: set[str] = set()
    blocking: set[str] = set()

    if (
        not isinstance(request, AdmissionRequest)
        or not _valid_identity(request.seat_id)
        or not _valid_identity(request.agent_name)
        or not _valid_identity(request.provider_family)
        or not _valid_scopes(request.scopes)
        or not all(isinstance(seat, RunningSeat) for seat in running)
        or not all(_valid_identity(seat.seat_id) for seat in running)
        or not all(_valid_scopes(seat.scopes) for seat in running)
        or not isinstance(limits, WaveLimits)
        or not _valid_limit(limits.max_concurrent_seats)
        or not _valid_limit(limits.max_seats_per_family)
    ):
        codes.add(MALFORMED_ADMISSION_INPUT)
        return codes, blocking

    non_canonical = [s for s in request.scopes if not _is_canonical_scope(s)]
    if non_canonical:
        codes.add(SEAT_SCOPE_NOT_CANONICAL)

    for seat in running:
        if seat.seat_id == request.seat_id:
            codes.add(SEAT_ALREADY_RUNNING)
            blocking.add(seat.seat_id)
            continue
        for held in seat.scopes:
            if any(_scopes_overlap(requested, held) for requested in request.scopes):
                codes.add(SCOPE_HELD_BY_RUNNING_SEAT)
                blocking.add(seat.seat_id)
                break

    if limits.max_concurrent_seats is not None and len(running) >= limits.max_concurrent_seats:
        codes.add(WAVE_SEAT_LIMIT_REACHED)

    family_count = sum(1 for seat in running if seat.provider_family == request.provider_family)
    if limits.max_seats_per_family is not None and family_count + 1 > limits.max_seats_per_family:
        codes.add(FAMILY_SEAT_LIMIT_REACHED)
        blocking.update(
            seat.seat_id for seat in running if seat.provider_family == request.provider_family
        )

    return codes, blocking


# ── Public API ───────────────────────────────────────────────────


def admit_seat(
    request: AdmissionRequest,
    running: Sequence[RunningSeat],
    limits: WaveLimits | None = None,
) -> WaveAdmissionDecision:
    """
    Decide whether one seat may start now.

    Pure and total: never raises. A malformed argument fails closed to
    :data:`REFUSED` carrying only :data:`MALFORMED_ADMISSION_INPUT`.

    :param request: The seat asking to start.
    :param running: Seats already admitted and running, in any order.
    :param limits: Declared ceilings; ``None`` means no ceiling was
        declared, so only the unconditional rules apply.
    :returns: :data:`ADMITTED` with no reason codes when the seat may
        start, else :data:`REFUSED` with every violation.
    """
    effective_limits = limits if limits is not None else WaveLimits()
    try:
        found, blocking = _collect_reason_codes(request, running, effective_limits)
    except (AttributeError, TypeError, ValueError):
        return WaveAdmissionDecision(outcome=REFUSED, reason_codes=(MALFORMED_ADMISSION_INPUT,))
    ordered = tuple(code for code in _REASON_CODE_ORDER if code in found)
    outcome = REFUSED if ordered else ADMITTED
    return WaveAdmissionDecision(
        outcome=outcome, reason_codes=ordered, blocking_seats=tuple(sorted(blocking))
    )


def admit_wave(
    requests: Sequence[AdmissionRequest],
    running: Sequence[RunningSeat],
    limits: WaveLimits | None = None,
) -> tuple[WaveAdmissionDecision, ...]:
    """
    Decide a whole proposed wave in one call.

    Requests are admitted sequentially: a seat admitted by an earlier
    decision joins the running set for every later decision, so two
    requests holding the same scope cannot both pass. This is a fold
    of :func:`admit_seat` — per-seat decisions, not all-or-nothing; a
    caller that wants atomicity inspects the returned tuple itself.

    :param requests: Proposed seats in admission order.
    :param running: Seats already admitted and running.
    :param limits: Declared ceilings, shared by every decision.
    :returns: One :class:`WaveAdmissionDecision` per request, in order.
    """
    running_now: list[RunningSeat] = list(running)
    decisions: list[WaveAdmissionDecision] = []
    for request in requests:
        decision = admit_seat(request, running_now, limits)
        decisions.append(decision)
        if decision.outcome == ADMITTED and isinstance(request, AdmissionRequest):
            running_now.append(
                RunningSeat(
                    seat_id=request.seat_id,
                    agent_name=request.agent_name,
                    provider_family=request.provider_family,
                    scopes=request.scopes,
                )
            )
    return tuple(decisions)


__all__ = [
    "ADMITTED",
    "FAMILY_SEAT_LIMIT_REACHED",
    "MALFORMED_ADMISSION_INPUT",
    "REFUSED",
    "SCOPE_HELD_BY_RUNNING_SEAT",
    "SEAT_ALREADY_RUNNING",
    "SEAT_SCOPE_NOT_CANONICAL",
    "WAVE_SEAT_LIMIT_REACHED",
    "AdmissionRequest",
    "RunningSeat",
    "WaveAdmissionDecision",
    "WaveLimits",
    "admit_seat",
    "admit_wave",
]
