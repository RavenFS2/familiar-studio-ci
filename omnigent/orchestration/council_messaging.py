"""
Council peer-send admission kernel.

Slice 2 of the coordinator council (design:
``docs/superpowers/specs/2026-08-30-council-runtime-peer-messaging-design.md``)
will let council seats message each other through a new
``sys_council_send`` tool. The runner-side wiring for that tool lives
in files owned by other active lanes, so it lands separately — but the
*decision* about whether one send is legal does not belong in dispatch
plumbing at all. It lives here, pure and testable, so the future
dispatch branch is a thin adapter: gather typed facts, call
:func:`evaluate_council_send`, obey the decision.

Rules encoded (from the slice-2 design):

- a peer target must live in the caller's own spawn tree (equal,
  non-empty ``root_session_id``) — never across projects;
- a seat cannot message itself, a closed/tombstoned session, or a
  session whose identity facts are incomplete;
- exchanges are bounded by an immutable :class:`CouncilExchangeLedger`
  (per-turn and per-session caps) so two seats cannot wake-loop each
  other forever — the ping-pong failure mode the design calls out;
- message size is bounded; a debate exchanges structured positions,
  not transcript dumps;
- a reply composed against a thread that has since moved on is HELD
  (``STALE_SEND``) until the seat re-reads, and a verbatim duplicate of
  the latest exchange is refused (``DUPLICATE_MESSAGE``) — the
  freshness/duplicate gate adapted from yetone/cumora (MIT,
  docs/COORDINATION.md): seen-cursor preflight, sequence-bound hold
  override, non-bypassable dup check. All freshness facts are optional
  and dispatch-gathered; absent facts keep the legacy behavior
  bit-for-bit, so the existing dispatch adapter opts in with data, not
  with a code change here.

Fail-closed throughout: unknown/malformed facts or a malformed policy
deny the send; nothing here can widen authority, only refuse. Facts
are strictly typed — ids must be ``str`` (whitespace-only counts as
missing), ``closed`` must be a literal ``bool``, counters and sizes
must be non-negative non-bool ints — anything else is a malformed
call, never a value to coerce.

Scope note for the dispatch adapter: :data:`ALLOWED` means "this send
is not forbidden by tree/liveness/bounds rules". It does NOT prove the
target is a council *seat* — roster membership is a council-record
question (see ``council.py``) that the dispatch layer must check
separately before delivering.

Reason codes, in canonical priority order:

1. ``MALFORMED_SEND_INPUT`` — reported alone; when both the request
   and the policy are malformed, this wins (request shape is checked
   first).
2. ``MALFORMED_SEND_POLICY`` — reported alone: caps that are not
   positive integers mean the caller's configuration cannot be
   trusted, so no send is admitted under it.
3. ``SESSION_ID_MISSING``
4. ``ROOT_ID_MISSING``
5. ``TARGET_IS_SELF``
6. ``TARGET_OUT_OF_TREE``
7. ``SENDER_CLOSED``
8. ``TARGET_CLOSED``
9. ``ROUND_INDEX_INVALID``
10. ``STALE_SEND``
11. ``DUPLICATE_MESSAGE``
12. ``MESSAGE_TOO_LARGE``
13. ``TURN_CAP_EXCEEDED``
14. ``SESSION_CAP_EXCEEDED``
"""

from __future__ import annotations

from dataclasses import dataclass

# ── Outcomes ─────────────────────────────────────────────────────

ALLOWED = "ALLOWED"
DENIED = "DENIED"

# ── Reason codes ─────────────────────────────────────────────────

MALFORMED_SEND_INPUT = "MALFORMED_SEND_INPUT"
MALFORMED_SEND_POLICY = "MALFORMED_SEND_POLICY"
SESSION_ID_MISSING = "SESSION_ID_MISSING"
ROOT_ID_MISSING = "ROOT_ID_MISSING"
TARGET_IS_SELF = "TARGET_IS_SELF"
TARGET_OUT_OF_TREE = "TARGET_OUT_OF_TREE"
SENDER_CLOSED = "SENDER_CLOSED"
TARGET_CLOSED = "TARGET_CLOSED"
ROUND_INDEX_INVALID = "ROUND_INDEX_INVALID"
STALE_SEND = "STALE_SEND"
DUPLICATE_MESSAGE = "DUPLICATE_MESSAGE"
MESSAGE_TOO_LARGE = "MESSAGE_TOO_LARGE"
TURN_CAP_EXCEEDED = "TURN_CAP_EXCEEDED"
SESSION_CAP_EXCEEDED = "SESSION_CAP_EXCEEDED"

_REASON_CODE_ORDER: tuple[str, ...] = (
    MALFORMED_SEND_INPUT,
    MALFORMED_SEND_POLICY,
    SESSION_ID_MISSING,
    ROOT_ID_MISSING,
    TARGET_IS_SELF,
    TARGET_OUT_OF_TREE,
    SENDER_CLOSED,
    TARGET_CLOSED,
    ROUND_INDEX_INVALID,
    STALE_SEND,
    DUPLICATE_MESSAGE,
    MESSAGE_TOO_LARGE,
    TURN_CAP_EXCEEDED,
    SESSION_CAP_EXCEEDED,
)


# ── Domain types (immutable) ───────────────────────────────────────


@dataclass(frozen=True, slots=True)
class SessionFacts:
    """
    The identity facts the dispatch layer must gather about one
    session before asking for admission. This module never looks
    sessions up; it only judges the facts it is handed.

    :param session_id: The session's id. Must be nonempty.
    :param root_session_id: The id of the session's spawn-tree root
        (``Conversation.root_conversation_id``). Must be nonempty —
        two unknown roots are never treated as the same tree.
    :param closed: Whether the session is closed/tombstoned.
    """

    session_id: str
    root_session_id: str
    closed: bool


@dataclass(frozen=True, slots=True)
class CouncilSendRequest:
    """
    One proposed peer send.

    The freshness/duplicate facts are optional and dispatch-gathered
    (the cumora seen-cursor gate); when every one is left at its
    default the decision is bit-for-bit the legacy one.

    :param caller: Facts about the sending seat's session.
    :param target: Facts about the receiving seat's session.
    :param round_index: The debate round this message belongs to;
        must be a positive integer (``bool`` is not an integer here).
    :param message_chars: Size of the message body in characters,
        as measured by the dispatch layer.
    :param target_thread_latest_seq: Sequence number of the newest
        message already delivered in this caller↔target exchange, as
        the dispatch layer observes it. ``None`` means dispatch
        gathered no thread state — the freshness rule stays off.
    :param caller_seen_seq: The sequence the caller had read when it
        composed this message (its delivery baseline). ``None`` with
        a non-zero ``target_thread_latest_seq`` reads as "baseline
        unknown on an existing thread" and fails closed to
        :data:`STALE_SEND` — re-read before speaking.
    :param stale_override_seq: Explicit acknowledgment that the caller
        re-read the thread up to this sequence and still wants to
        send. Lifts :data:`STALE_SEND` only when it equals
        ``target_thread_latest_seq`` exactly (sequence-bound, so an
        override minted earlier cannot bypass newer messages). Never
        lifts :data:`DUPLICATE_MESSAGE`.
    :param duplicate_of_recent: Dispatch-computed flag: the message
        body is a verbatim duplicate of the latest exchange message.
        The comparison itself is the dispatch layer's job (it holds
        the thread); the kernel encodes the refusal.
    :param target_thread_latest_item_id: Optional opaque persisted-item
        cursor for stores without sequence numbers. Compared by equality.
    :param caller_seen_item_id: Item actually returned by a history read
        to this caller. An unknown or changed cursor refuses the send;
        numeric sequence overrides cannot bypass this independent check.
    """

    caller: SessionFacts
    target: SessionFacts
    round_index: int
    message_chars: int
    target_thread_latest_seq: int | None = None
    caller_seen_seq: int | None = None
    stale_override_seq: int | None = None
    duplicate_of_recent: bool = False
    # REST conversation items have opaque IDs, not sequence numbers. Never
    # coerce UUIDs or second-resolution timestamps into a sequence cursor.
    target_thread_latest_item_id: str | None = None
    caller_seen_item_id: str | None = None


@dataclass(frozen=True, slots=True)
class CouncilSendPolicy:
    """
    Bounds for one seat's exchanges. All three values must be
    positive integers or the policy itself is rejected.

    :param max_per_turn: Sends one seat may make in one of its turns.
    :param max_per_session: Sends one seat may make over its whole
        session — the hard stop for wake loops.
    :param max_message_chars: Upper bound on one message body.
    """

    max_per_turn: int = 3
    max_per_session: int = 24
    max_message_chars: int = 16_000


@dataclass(frozen=True, slots=True)
class CouncilExchangeLedger:
    """
    Immutable send counters for one seat. The dispatch layer holds the
    current ledger, calls :func:`record_allowed_send` after each
    admitted send, and :func:`reset_turn` when the seat's turn ends
    (the ``spawn_bounds`` ``reset_turn`` pattern).
    """

    turn_sends: int
    session_sends: int


@dataclass(frozen=True, slots=True)
class SendDecision:
    """Outcome of one :func:`evaluate_council_send` call."""

    outcome: str
    reason_codes: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason_codes", tuple(self.reason_codes))


# ── Ledger operations ────────────────────────────────────────────


def new_exchange_ledger() -> CouncilExchangeLedger:
    """A fresh ledger with zero sends."""
    return CouncilExchangeLedger(turn_sends=0, session_sends=0)


def reset_turn(ledger: CouncilExchangeLedger) -> CouncilExchangeLedger:
    """New ledger for the seat's next turn; session count is kept."""
    return CouncilExchangeLedger(turn_sends=0, session_sends=ledger.session_sends)


def record_allowed_send(ledger: CouncilExchangeLedger) -> CouncilExchangeLedger:
    """New ledger after one admitted send. Call only on ALLOWED."""
    return CouncilExchangeLedger(
        turn_sends=ledger.turn_sends + 1,
        session_sends=ledger.session_sends + 1,
    )


# ── Admission ────────────────────────────────────────────────────


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_facts_shape(facts: SessionFacts) -> None:
    """Raise unless the facts are strictly typed (str ids, bool closed)."""
    if not isinstance(facts.session_id, str) or not isinstance(facts.root_session_id, str):
        raise TypeError("session ids must be str")
    if not isinstance(facts.closed, bool):
        raise TypeError("closed must be a literal bool")


def _validate_request_shape(request: CouncilSendRequest, ledger: CouncilExchangeLedger) -> None:
    """Raise on any shape violation so the caller fails closed to
    MALFORMED_SEND_INPUT — before the policy is even looked at."""
    _validate_facts_shape(request.caller)
    _validate_facts_shape(request.target)
    if not _is_strict_int(request.round_index):
        raise TypeError("round_index must be an int")
    if not _is_strict_int(request.message_chars) or request.message_chars < 0:
        raise TypeError("message_chars must be a non-negative int")
    for name, value in (
        ("target_thread_latest_seq", request.target_thread_latest_seq),
        ("caller_seen_seq", request.caller_seen_seq),
        ("stale_override_seq", request.stale_override_seq),
    ):
        if value is not None and (not _is_strict_int(value) or value < 0):
            raise TypeError(f"{name} must be None or a non-negative int")
    if not isinstance(request.duplicate_of_recent, bool):
        raise TypeError("duplicate_of_recent must be a literal bool")
    for value in (request.target_thread_latest_item_id, request.caller_seen_item_id):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise TypeError("item cursors must be None or nonempty strings")
    if (
        not _is_strict_int(ledger.turn_sends)
        or not _is_strict_int(ledger.session_sends)
        or ledger.turn_sends < 0
        or ledger.session_sends < 0
    ):
        raise TypeError("ledger counters must be non-negative ints")


def _present(identifier: str) -> bool:
    """A whitespace-only id is missing, not present."""
    return bool(identifier.strip())


def _is_valid_policy(policy: CouncilSendPolicy) -> bool:
    return all(
        _is_strict_int(cap) and cap >= 1
        for cap in (
            policy.max_per_turn,
            policy.max_per_session,
            policy.max_message_chars,
        )
    )


def _collect_reason_codes(
    request: CouncilSendRequest,
    ledger: CouncilExchangeLedger,
    policy: CouncilSendPolicy,
) -> set[str]:
    codes: set[str] = set()
    caller = request.caller
    target = request.target

    caller_id_present = _present(caller.session_id)
    target_id_present = _present(target.session_id)
    caller_root_present = _present(caller.root_session_id)
    target_root_present = _present(target.root_session_id)

    if not caller_id_present or not target_id_present:
        codes.add(SESSION_ID_MISSING)
    if not caller_root_present or not target_root_present:
        codes.add(ROOT_ID_MISSING)

    if caller_id_present and target_id_present and caller.session_id == target.session_id:
        codes.add(TARGET_IS_SELF)

    if (
        caller_root_present
        and target_root_present
        and caller.root_session_id != target.root_session_id
    ):
        codes.add(TARGET_OUT_OF_TREE)

    if caller.closed:
        codes.add(SENDER_CLOSED)
    if target.closed:
        codes.add(TARGET_CLOSED)

    if request.round_index < 1:
        codes.add(ROUND_INDEX_INVALID)

    # Freshness gate (cumora seen-cursor): active only when dispatch
    # supplied thread state. A missing baseline on an existing thread
    # counts as zero — fail closed, force a read before speaking. The
    # override lifts the hold only at the exact current head.
    latest = request.target_thread_latest_seq
    if latest is not None and latest > 0:
        seen = request.caller_seen_seq if request.caller_seen_seq is not None else 0
        if latest > seen and request.stale_override_seq != latest:
            codes.add(STALE_SEND)
    if (
        request.target_thread_latest_item_id is not None
        and request.caller_seen_item_id != request.target_thread_latest_item_id
    ):
        codes.add(STALE_SEND)

    if request.duplicate_of_recent:
        codes.add(DUPLICATE_MESSAGE)

    if request.message_chars > policy.max_message_chars:
        codes.add(MESSAGE_TOO_LARGE)

    if ledger.turn_sends >= policy.max_per_turn:
        codes.add(TURN_CAP_EXCEEDED)
    if ledger.session_sends >= policy.max_per_session:
        codes.add(SESSION_CAP_EXCEEDED)

    return codes


def evaluate_council_send(
    request: CouncilSendRequest,
    ledger: CouncilExchangeLedger,
    policy: CouncilSendPolicy,
) -> SendDecision:
    """
    Decide whether one peer send is admitted.

    Pure and total: never raises. A malformed request/ledger fails
    closed to :data:`DENIED` carrying only
    :data:`MALFORMED_SEND_INPUT`; a malformed policy fails closed to
    :data:`DENIED` carrying only :data:`MALFORMED_SEND_POLICY`.

    :param request: The proposed send with its session facts.
    :param ledger: The caller seat's current exchange ledger.
    :param policy: The active bounds.
    :return: A :class:`SendDecision`; :data:`ALLOWED` only when every
        rule holds. On :data:`ALLOWED` the caller must advance its
        ledger with :func:`record_allowed_send`.
    """
    try:
        # Request shape first: when both the request and the policy are
        # malformed, MALFORMED_SEND_INPUT (priority 1) must win.
        _validate_request_shape(request, ledger)
        if not _is_valid_policy(policy):
            return SendDecision(outcome=DENIED, reason_codes=(MALFORMED_SEND_POLICY,))
        found = _collect_reason_codes(request, ledger, policy)
    except (AttributeError, TypeError, ValueError):
        return SendDecision(outcome=DENIED, reason_codes=(MALFORMED_SEND_INPUT,))

    ordered = tuple(code for code in _REASON_CODE_ORDER if code in found)
    outcome = DENIED if ordered else ALLOWED
    return SendDecision(outcome=outcome, reason_codes=ordered)
