"""
Project startup protocol state machine.

Implements the "Team Creation Protocol" slice of the approved
universal multi-model team orchestration design as a pure, immutable
state machine:

``fingerprint → bootstrap_draft → bootstrap_preview →
bootstrap_provision → assess → debate → blueprint →
blueprint_preview → worker_provision → run → archive``

with three legal loops:

- ``bootstrap_preview → bootstrap_draft`` (the user edits the
  bootstrap blueprint before provisioning);
- ``debate → bootstrap_draft`` (the council requests expansion, e.g.
  ``2+2 → 3+3``, and the bootstrap is re-drafted);
- ``run → blueprint`` (replanning creates ``Blueprint vN+1``);
- ``blueprint_preview → blueprint`` (the user edits the full
  blueprint before workers are provisioned).

Two transitions are user gates and cannot be crossed by any agent on
its own authority: entering ``bootstrap_provision`` and entering
``worker_provision`` both require ``user_gate=True``, which the caller
may set only after a real user approval. Several transitions require
an evidence reference (a digest/receipt id) so a stage cannot be
declared complete without its artifact.

:func:`advance` never mutates its input: it returns a decision with a
*new* record on success, and no record at all on failure, so an
illegal transition cannot leak a half-advanced state.

Reason codes, in canonical priority order:

1. ``MALFORMED_PROTOCOL_INPUT`` — reported alone.
2. ``UNKNOWN_PROTOCOL_STATE``
3. ``PROTOCOL_ARCHIVED``
4. ``TRANSITION_NOT_ALLOWED``
5. ``USER_GATE_REQUIRED``
6. ``TRANSITION_EVIDENCE_REQUIRED``
"""

from __future__ import annotations

from dataclasses import dataclass

# ── Outcomes ─────────────────────────────────────────────────────

ADVANCED = "ADVANCED"
INVALID = "INVALID"

# ── States ───────────────────────────────────────────────────────

STATE_FINGERPRINT = "fingerprint"
STATE_BOOTSTRAP_DRAFT = "bootstrap_draft"
STATE_BOOTSTRAP_PREVIEW = "bootstrap_preview"
STATE_BOOTSTRAP_PROVISION = "bootstrap_provision"
STATE_ASSESS = "assess"
STATE_DEBATE = "debate"
STATE_BLUEPRINT = "blueprint"
STATE_BLUEPRINT_PREVIEW = "blueprint_preview"
STATE_WORKER_PROVISION = "worker_provision"
STATE_RUN = "run"
STATE_ARCHIVE = "archive"

_KNOWN_STATES = frozenset(
    {
        STATE_FINGERPRINT,
        STATE_BOOTSTRAP_DRAFT,
        STATE_BOOTSTRAP_PREVIEW,
        STATE_BOOTSTRAP_PROVISION,
        STATE_ASSESS,
        STATE_DEBATE,
        STATE_BLUEPRINT,
        STATE_BLUEPRINT_PREVIEW,
        STATE_WORKER_PROVISION,
        STATE_RUN,
        STATE_ARCHIVE,
    }
)

_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    STATE_FINGERPRINT: frozenset({STATE_BOOTSTRAP_DRAFT}),
    STATE_BOOTSTRAP_DRAFT: frozenset({STATE_BOOTSTRAP_PREVIEW}),
    STATE_BOOTSTRAP_PREVIEW: frozenset({STATE_BOOTSTRAP_PROVISION, STATE_BOOTSTRAP_DRAFT}),
    STATE_BOOTSTRAP_PROVISION: frozenset({STATE_ASSESS}),
    STATE_ASSESS: frozenset({STATE_DEBATE}),
    STATE_DEBATE: frozenset({STATE_BLUEPRINT, STATE_BOOTSTRAP_DRAFT}),
    STATE_BLUEPRINT: frozenset({STATE_BLUEPRINT_PREVIEW}),
    STATE_BLUEPRINT_PREVIEW: frozenset({STATE_WORKER_PROVISION, STATE_BLUEPRINT}),
    STATE_WORKER_PROVISION: frozenset({STATE_RUN}),
    STATE_RUN: frozenset({STATE_BLUEPRINT, STATE_ARCHIVE}),
    STATE_ARCHIVE: frozenset(),
}

# Transitions only a real user approval may cross.
_USER_GATED_TRANSITIONS = frozenset(
    {
        (STATE_BOOTSTRAP_PREVIEW, STATE_BOOTSTRAP_PROVISION),
        (STATE_BLUEPRINT_PREVIEW, STATE_WORKER_PROVISION),
    }
)

# Transitions that must carry an evidence reference (the stage's
# artifact digest or receipt id).
_EVIDENCE_REQUIRED_TRANSITIONS = frozenset(
    {
        (STATE_BOOTSTRAP_DRAFT, STATE_BOOTSTRAP_PREVIEW),
        (STATE_ASSESS, STATE_DEBATE),
        (STATE_DEBATE, STATE_BLUEPRINT),
        (STATE_BLUEPRINT, STATE_BLUEPRINT_PREVIEW),
        (STATE_RUN, STATE_BLUEPRINT),
    }
)

# ── Reason codes ─────────────────────────────────────────────────

MALFORMED_PROTOCOL_INPUT = "MALFORMED_PROTOCOL_INPUT"
UNKNOWN_PROTOCOL_STATE = "UNKNOWN_PROTOCOL_STATE"
PROTOCOL_ARCHIVED = "PROTOCOL_ARCHIVED"
TRANSITION_NOT_ALLOWED = "TRANSITION_NOT_ALLOWED"
USER_GATE_REQUIRED = "USER_GATE_REQUIRED"
TRANSITION_EVIDENCE_REQUIRED = "TRANSITION_EVIDENCE_REQUIRED"

_REASON_CODE_ORDER: tuple[str, ...] = (
    MALFORMED_PROTOCOL_INPUT,
    UNKNOWN_PROTOCOL_STATE,
    PROTOCOL_ARCHIVED,
    TRANSITION_NOT_ALLOWED,
    USER_GATE_REQUIRED,
    TRANSITION_EVIDENCE_REQUIRED,
)


# ── Domain types (immutable) ───────────────────────────────────────


@dataclass(frozen=True, slots=True)
class TransitionRecord:
    """One accepted transition in a protocol's history."""

    from_state: str
    to_state: str
    user_gate: bool
    evidence: str


@dataclass(frozen=True, slots=True)
class StartupProtocolRecord:
    """
    One project's startup protocol: its current state plus the full
    ordered history of accepted transitions.
    """

    protocol_id: str
    state: str
    history: tuple[TransitionRecord, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "history", tuple(self.history))


@dataclass(frozen=True, slots=True)
class TransitionDecision:
    """
    Outcome of one :func:`advance` call.

    :param outcome: :data:`ADVANCED` or :data:`INVALID`.
    :param reason_codes: Violations in canonical priority order; empty
        exactly when ``outcome`` is :data:`ADVANCED`.
    :param record: The new protocol record after the transition, or
        ``None`` when the transition was rejected.
    """

    outcome: str
    reason_codes: tuple[str, ...]
    record: StartupProtocolRecord | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason_codes", tuple(self.reason_codes))


# ── Operations ───────────────────────────────────────────────────


def new_protocol(protocol_id: str) -> StartupProtocolRecord:
    """Create a fresh protocol record in :data:`STATE_FINGERPRINT`."""
    return StartupProtocolRecord(protocol_id=protocol_id, state=STATE_FINGERPRINT, history=())


def _collect_reason_codes(
    record: StartupProtocolRecord,
    to_state: str,
    user_gate: bool,
    evidence: str,
) -> set[str]:
    # A user gate is a real approval, not a truthy value: anything but
    # a literal bool (and a literal str for evidence) is malformed.
    if not isinstance(user_gate, bool) or not isinstance(evidence, str):
        raise TypeError("user_gate must be bool and evidence must be str")

    codes: set[str] = set()

    from_state = record.state
    if from_state not in _KNOWN_STATES or to_state not in _KNOWN_STATES:
        codes.add(UNKNOWN_PROTOCOL_STATE)
        return codes

    if from_state == STATE_ARCHIVE:
        codes.add(PROTOCOL_ARCHIVED)
        return codes

    if to_state not in _ALLOWED_TRANSITIONS[from_state]:
        codes.add(TRANSITION_NOT_ALLOWED)
        return codes

    transition = (from_state, to_state)
    if transition in _USER_GATED_TRANSITIONS and not user_gate:
        codes.add(USER_GATE_REQUIRED)
    if transition in _EVIDENCE_REQUIRED_TRANSITIONS and not evidence:
        codes.add(TRANSITION_EVIDENCE_REQUIRED)

    return codes


def advance(
    record: StartupProtocolRecord,
    to_state: str,
    *,
    user_gate: bool = False,
    evidence: str = "",
) -> TransitionDecision:
    """
    Attempt one protocol transition.

    Pure and total: never raises and never mutates ``record``. A
    malformed argument fails closed to :data:`INVALID` carrying only
    :data:`MALFORMED_PROTOCOL_INPUT`.

    :param record: The current protocol record.
    :param to_state: The requested next state.
    :param user_gate: Set ``True`` only after a real user approval;
        required for entering :data:`STATE_BOOTSTRAP_PROVISION` and
        :data:`STATE_WORKER_PROVISION`.
    :param evidence: The stage artifact reference (digest/receipt id);
        required for evidence-gated transitions.
    :return: A :class:`TransitionDecision`; ``record`` is populated
        only when ``outcome`` is :data:`ADVANCED`.
    """
    try:
        found = _collect_reason_codes(record, to_state, user_gate, evidence)
        from_state = record.state
        protocol_id = record.protocol_id
        history = record.history
    except (AttributeError, TypeError, ValueError):
        return TransitionDecision(
            outcome=INVALID,
            reason_codes=(MALFORMED_PROTOCOL_INPUT,),
            record=None,
        )

    if found:
        ordered = tuple(code for code in _REASON_CODE_ORDER if code in found)
        return TransitionDecision(outcome=INVALID, reason_codes=ordered, record=None)

    entry = TransitionRecord(
        from_state=from_state,
        to_state=to_state,
        user_gate=user_gate,
        evidence=evidence,
    )
    advanced = StartupProtocolRecord(
        protocol_id=protocol_id,
        state=to_state,
        history=(*history, entry),
    )
    return TransitionDecision(outcome=ADVANCED, reason_codes=(), record=advanced)
