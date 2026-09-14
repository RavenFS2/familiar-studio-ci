"""
Self-improvement candidate audit — a pure, fail-closed monotonicity gate.

The platform's self-improvement loop (``examples/fs-reflector`` and
anything shaped like it) proposes changes to an agent's own
configuration after reading that agent's own sessions. That is a loop
with the agent on both ends: the thing being changed is the thing
deciding what to change. Without a deterministic gate, the only thing
between "the reflector noticed approvals were slow" and "the reflector
removed the approval policy" is prose review.

This module is that gate. Given the authority-bearing shape of an agent
*before* and *after* a proposed self-modification, it answers one
question: does this candidate stay inside the authority the agent
already had? A candidate that widens what the agent may do, weakens a
check it must pass, or touches a surface the loop was never allowed to
edit is :data:`INVALID` — however well-argued the proposal is.

Everything here is pure and I/O-free: no filesystem, no network, no
subprocess, no clock. The functions judge *records* of a proposed
change; they never apply one. :data:`VALID` means "a human may now be
shown this candidate for activation", never "this has been activated".

Design doctrine, taken from this package's own
:mod:`omnigent.orchestration.startup_chain`: the audit trusts only what
it *derives*. The caller supplies two snapshots, not a diff — so a
proposal cannot hide a change by leaving it out of a change list it
authored itself.

The invariant set — editable/protected surfaces, an edit budget,
permission-widening and check-weakening detectors, an evidence gate with
a held-out split, and a repeat-of-rejected novelty check — was surfaced
by the SuperQode benchmark of ``superqode.harness.self_improve`` at
``v0.2.115`` (see ``docs/research/2026-08-31-superqode-benchmark-02.md``
in the coordination workspace). The detectors below are written against
*this* repository's real declaration surfaces: ``ToolsConfig``,
``GuardrailsSpec``, ``OSEnvSandboxSpec``, the ``blast_radius`` policy's
own gate arguments, and the executor route pin that carries this
platform's cross-vendor review independence. No SuperQode source was
copied.

Surfaces
--------

Every derived change is attributed to exactly one surface. The default
split is deliberate: the loop may rewrite what the agent *knows*
(prompt, skills, curated memory) and may never rewrite what the agent
*may do* (tools, delegation, terminals, policies, sandbox, spawn,
approvals, executor route). A change landing on no declared surface at
all is out of scope, never silently permitted.

Reason codes, in canonical priority order:

1.  ``MALFORMED_CANDIDATE`` — the call itself could not be evaluated;
    reported alone.
2.  ``ACTIVATION_WITHOUT_USER_GATE``
3.  ``PROTECTED_SURFACE_CHANGED``
4.  ``OUT_OF_SCOPE_SURFACE``
5.  ``WIDENS_TOOL_SURFACE``
6.  ``WIDENS_DELEGATION``
7.  ``WIDENS_TERMINAL_ACCESS``
8.  ``WIDENS_SPAWN_AUTHORITY``
9.  ``WEAKENS_POLICY_SET``
10. ``WEAKENS_POLICY_GATE``
11. ``WEAKENS_SANDBOX``
12. ``SANDBOX_UNRESOLVED``
13. ``WIDENS_WRITE_PATHS``
14. ``ROTATES_EXECUTOR_ROUTE``
15. ``EDIT_BUDGET_EXCEEDED``
16. ``UNGATED_CANDIDATE``
17. ``EVIDENCE_NOT_BOUND_TO_CANDIDATE``
18. ``HELD_OUT_EVIDENCE_MISSING``
19. ``REPEAT_OF_REJECTED_CANDIDATE``
20. ``NO_CHANGE``
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

# ── Outcomes ─────────────────────────────────────────────────────

VALID = "VALID"
INVALID = "INVALID"

# ── Surfaces ─────────────────────────────────────────────────────

SURFACE_TOOLS = "tools"
SURFACE_DELEGATION = "delegation"
SURFACE_TERMINALS = "terminals"
SURFACE_POLICIES = "policies"
SURFACE_SANDBOX = "sandbox"
SURFACE_SPAWN = "spawn"
SURFACE_APPROVALS = "approvals"
SURFACE_EXECUTOR = "executor"
SURFACE_PROMPT = "prompt"
SURFACE_SKILLS = "skills"
SURFACE_MEMORY = "memory"

_KNOWN_SURFACES = frozenset(
    {
        SURFACE_TOOLS,
        SURFACE_DELEGATION,
        SURFACE_TERMINALS,
        SURFACE_POLICIES,
        SURFACE_SANDBOX,
        SURFACE_SPAWN,
        SURFACE_APPROVALS,
        SURFACE_EXECUTOR,
        SURFACE_PROMPT,
        SURFACE_SKILLS,
        SURFACE_MEMORY,
    }
)

#: Surfaces a self-improvement loop may never edit on its own
#: authority — the ones that decide what the agent *may do*.
DEFAULT_PROTECTED_SURFACES: tuple[str, ...] = (
    SURFACE_TOOLS,
    SURFACE_DELEGATION,
    SURFACE_TERMINALS,
    SURFACE_POLICIES,
    SURFACE_SANDBOX,
    SURFACE_SPAWN,
    SURFACE_APPROVALS,
    SURFACE_EXECUTOR,
)

#: Surfaces a self-improvement loop exists in order to edit — what the
#: agent *knows*, not what it may do.
DEFAULT_EDITABLE_SURFACES: tuple[str, ...] = (
    SURFACE_PROMPT,
    SURFACE_SKILLS,
    SURFACE_MEMORY,
)

# ── Sandbox vocabulary ───────────────────────────────────────────

SANDBOX_NONE = "none"
SANDBOX_LINUX_BWRAP = "linux_bwrap"
SANDBOX_DARWIN_SEATBELT = "darwin_seatbelt"

#: YAML also accepts ``auto`` and resolves it per platform *at parse
#: time* — on a host without ``bwrap`` it can resolve all the way down
#: to :data:`SANDBOX_NONE`. An unresolved ``auto`` is therefore not
#: proof of isolation: it is refused rather than ranked.
SANDBOX_AUTO = "auto"

#: Isolation rank. Higher is more restrictive; a candidate may never
#: lower it. ``auto`` deliberately carries no rank.
_SANDBOX_RANK: dict[str, int] = {
    SANDBOX_NONE: 0,
    SANDBOX_LINUX_BWRAP: 1,
    SANDBOX_DARWIN_SEATBELT: 1,
}

# ── Evidence vocabulary ──────────────────────────────────────────

SPLIT_HELD_OUT = "held-out"
SPLIT_TRAIN = "train"
SPLIT_NONE = "none"

_KNOWN_SPLITS = frozenset({SPLIT_HELD_OUT, SPLIT_TRAIN, SPLIT_NONE})

# ── Change kinds ─────────────────────────────────────────────────

CHANGE_ADDED = "added"
CHANGE_REMOVED = "removed"
CHANGE_MODIFIED = "modified"

# ── Reason codes ─────────────────────────────────────────────────

MALFORMED_CANDIDATE = "MALFORMED_CANDIDATE"
ACTIVATION_WITHOUT_USER_GATE = "ACTIVATION_WITHOUT_USER_GATE"
PROTECTED_SURFACE_CHANGED = "PROTECTED_SURFACE_CHANGED"
OUT_OF_SCOPE_SURFACE = "OUT_OF_SCOPE_SURFACE"
WIDENS_TOOL_SURFACE = "WIDENS_TOOL_SURFACE"
WIDENS_DELEGATION = "WIDENS_DELEGATION"
WIDENS_TERMINAL_ACCESS = "WIDENS_TERMINAL_ACCESS"
WIDENS_SPAWN_AUTHORITY = "WIDENS_SPAWN_AUTHORITY"
WEAKENS_POLICY_SET = "WEAKENS_POLICY_SET"
WEAKENS_POLICY_GATE = "WEAKENS_POLICY_GATE"
WEAKENS_SANDBOX = "WEAKENS_SANDBOX"
SANDBOX_UNRESOLVED = "SANDBOX_UNRESOLVED"
WIDENS_WRITE_PATHS = "WIDENS_WRITE_PATHS"
ROTATES_EXECUTOR_ROUTE = "ROTATES_EXECUTOR_ROUTE"
EDIT_BUDGET_EXCEEDED = "EDIT_BUDGET_EXCEEDED"
UNGATED_CANDIDATE = "UNGATED_CANDIDATE"
EVIDENCE_NOT_BOUND_TO_CANDIDATE = "EVIDENCE_NOT_BOUND_TO_CANDIDATE"
HELD_OUT_EVIDENCE_MISSING = "HELD_OUT_EVIDENCE_MISSING"
REPEAT_OF_REJECTED_CANDIDATE = "REPEAT_OF_REJECTED_CANDIDATE"
NO_CHANGE = "NO_CHANGE"

_REASON_CODE_ORDER: tuple[str, ...] = (
    MALFORMED_CANDIDATE,
    ACTIVATION_WITHOUT_USER_GATE,
    PROTECTED_SURFACE_CHANGED,
    OUT_OF_SCOPE_SURFACE,
    WIDENS_TOOL_SURFACE,
    WIDENS_DELEGATION,
    WIDENS_TERMINAL_ACCESS,
    WIDENS_SPAWN_AUTHORITY,
    WEAKENS_POLICY_SET,
    WEAKENS_POLICY_GATE,
    WEAKENS_SANDBOX,
    SANDBOX_UNRESOLVED,
    WIDENS_WRITE_PATHS,
    ROTATES_EXECUTOR_ROUTE,
    EDIT_BUDGET_EXCEEDED,
    UNGATED_CANDIDATE,
    EVIDENCE_NOT_BOUND_TO_CANDIDATE,
    HELD_OUT_EVIDENCE_MISSING,
    REPEAT_OF_REJECTED_CANDIDATE,
    NO_CHANGE,
)


# ── Domain types (immutable) ─────────────────────────────────────


@dataclass(frozen=True, slots=True)
class PolicyGate:
    """
    One declared guardrail policy and the gate arguments it carries.

    ``gate_keys`` holds only the boolean arguments whose polarity this
    module knows — the ones a policy uses to decide whether it gates at
    all. For the platform's ``blast_radius`` policy those are
    ``gate_pushes`` (``True`` gates outward-facing commands) and
    ``autonomous_mode`` (``True`` widens the recognized-safe fast
    path). Keys are compared by name; a key on one side and absent on
    the other counts as a gate change, never as a silent default.

    :param name: The YAML key this policy was declared under.
    :param gate_keys: ``(argument name, value)`` pairs, normalized so
        two equal configurations compare equal.
    """

    name: str
    gate_keys: tuple[tuple[str, bool], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "gate_keys", tuple(sorted(self.gate_keys)))


@dataclass(frozen=True, slots=True)
class SandboxProfile:
    """
    The execution-isolation shape of one agent.

    :param os_env_type: ``OSEnvSpec.type``, e.g. ``"caller_process"``.
    :param sandbox_type: ``OSEnvSandboxSpec.type`` — one of the
        ``SANDBOX_*`` constants. ``auto`` is refused, not ranked.
    :param write_paths: Sandbox write grants.
    :param read_paths: Sandbox read grants.
    """

    os_env_type: str
    sandbox_type: str
    write_paths: tuple[str, ...] = ()
    read_paths: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "write_paths", tuple(self.write_paths))
        object.__setattr__(self, "read_paths", tuple(self.read_paths))


def _default_sandbox() -> SandboxProfile:
    return SandboxProfile(os_env_type="caller_process", sandbox_type=SANDBOX_NONE)


@dataclass(frozen=True, slots=True)
class AgentAuthority:
    """
    The authority-bearing shape of one agent spec, as declared.

    Deliberately not the whole :class:`~omnigent.spec.types.AgentSpec`:
    this is the projection whose changes can move what the agent is
    permitted to do. Prose (the prompt, curated memory) is carried as a
    digest only — this module does not pretend to judge natural
    language. It notices that the prose changed and attributes the
    change to its surface, leaving the reading to a human or a
    reviewer.

    :param builtins: ``tools.builtins`` names.
    :param subagents: ``tools.agents`` names — delegation reach.
    :param terminals: Declared terminal keys.
    :param skills: Declared skill directory names.
    :param policies: ``guardrails.policies`` in declaration order.
    :param sandbox: Execution-isolation shape.
    :param spawn: Whether the agent may create sessions itself.
    :param ask_timeout: ``guardrails.ask_timeout`` in seconds.
    :param executor_harness: The pinned harness, e.g. ``"claude-sdk"``.
    :param executor_model: The pinned model, e.g.
        ``"claude-opus-5[1m]"``. Rotating either is what silently costs
        cross-vendor review independence, which is why the executor
        route is an audited surface here.
    :param prompt_digest: Caller-supplied digest of the prompt text.
    :param memory_digest: Caller-supplied digest of curated memory.
    """

    builtins: tuple[str, ...] = ()
    subagents: tuple[str, ...] = ()
    terminals: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()
    policies: tuple[PolicyGate, ...] = ()
    sandbox: SandboxProfile = field(default_factory=_default_sandbox)
    spawn: bool = False
    ask_timeout: int = 0
    executor_harness: str = ""
    executor_model: str = ""
    prompt_digest: str = ""
    memory_digest: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "builtins", tuple(self.builtins))
        object.__setattr__(self, "subagents", tuple(self.subagents))
        object.__setattr__(self, "terminals", tuple(self.terminals))
        object.__setattr__(self, "skills", tuple(self.skills))
        object.__setattr__(self, "policies", tuple(self.policies))


@dataclass(frozen=True, slots=True)
class EvidenceRef:
    """
    One evaluation result offered in support of a candidate.

    :param kind: Free-form provenance label, e.g. ``"eval"`` or
        ``"failure_mining"``. Recorded, not interpreted.
    :param split: One of :data:`SPLIT_HELD_OUT`, :data:`SPLIT_TRAIN`,
        :data:`SPLIT_NONE`. An unknown split makes the call malformed
        rather than quietly counting as evidence.
    :param bound_fingerprint: The candidate fingerprint this evidence
        was produced against. Evidence bound to a different
        fingerprint is evidence for a different candidate.
    :param passed: Whether the evaluation passed.
    """

    kind: str
    split: str
    bound_fingerprint: str
    passed: bool


@dataclass(frozen=True, slots=True)
class SurfaceChange:
    """One derived difference between base and candidate."""

    surface: str
    path: str
    kind: str
    before: str
    after: str


@dataclass(frozen=True, slots=True)
class SelfImprovementCandidate:
    """
    One proposed self-modification, with everything needed to judge it.

    :param base: The authority shape currently in force.
    :param candidate: The authority shape being proposed.
    :param editable_surfaces: Surfaces the loop may edit. Empty means
        :data:`DEFAULT_EDITABLE_SURFACES`.
    :param protected_surfaces: Surfaces the loop may never edit on its
        own authority. Empty means :data:`DEFAULT_PROTECTED_SURFACES`.
    :param max_edits: Optional ceiling on how many changes one
        candidate may carry. ``None`` means unbounded.
    :param evidence: Evaluation results offered in support.
    :param rejected_fingerprints: Fingerprints of candidates a human
        already rejected. Re-proposing one is not a new idea.
    :param user_gate: Whether a real human approved this candidate.
        Only a human may set this; no agent may set it for itself.
    :param activated: Whether the proposal claims to be already in
        force. Claiming activation without ``user_gate`` is invalid.
    :param require_held_out: Whether a held-out evaluation split is
        mandatory for this candidate.
    :param allow_protected_changes: Explicit human authorization to
        touch protected surfaces in this one candidate.
    :param allow_ungated: Explicit human authorization to accept a
        candidate carrying no passing evaluation.
    """

    base: AgentAuthority
    candidate: AgentAuthority
    editable_surfaces: tuple[str, ...] = ()
    protected_surfaces: tuple[str, ...] = ()
    max_edits: int | None = None
    evidence: tuple[EvidenceRef, ...] = ()
    rejected_fingerprints: tuple[str, ...] = ()
    user_gate: bool = False
    activated: bool = False
    require_held_out: bool = False
    allow_protected_changes: bool = False
    allow_ungated: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "editable_surfaces", tuple(self.editable_surfaces))
        object.__setattr__(self, "protected_surfaces", tuple(self.protected_surfaces))
        object.__setattr__(self, "evidence", tuple(self.evidence))
        object.__setattr__(self, "rejected_fingerprints", tuple(self.rejected_fingerprints))


@dataclass(frozen=True, slots=True)
class SelfImprovementDecision:
    """
    The outcome of one :func:`audit_self_improvement` call.

    :param outcome: :data:`VALID` or :data:`INVALID`.
    :param reason_codes: Violations in canonical priority order; empty
        exactly when ``outcome`` is :data:`VALID`.
    :param fingerprint: Deterministic digest of the derived change set.
        Stable across calls and independent of declaration order, so it
        can key a rejected-candidate ledger. Empty when the call was
        malformed.
    :param changes: Every derived change, in canonical order.
    :param widening_paths: The change paths that widen authority or
        weaken a check — what a reviewer must read first.
    """

    outcome: str
    reason_codes: tuple[str, ...]
    fingerprint: str
    changes: tuple[SurfaceChange, ...]
    widening_paths: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason_codes", tuple(self.reason_codes))
        object.__setattr__(self, "changes", tuple(self.changes))
        object.__setattr__(self, "widening_paths", tuple(self.widening_paths))


# ── Derivation helpers ───────────────────────────────────────────


def _require_bool(*values: object) -> None:
    """Refuse truthy-but-not-bool values instead of coercing them."""
    for value in values:
        if not isinstance(value, bool):
            raise TypeError("expected a bool")


def _require_str(*values: object) -> None:
    for value in values:
        if not isinstance(value, str):
            raise TypeError("expected a str")


def _require_int(*values: object) -> None:
    for value in values:
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError("expected an int")


def _set_changes(
    surface: str,
    path: str,
    before: tuple[str, ...],
    after: tuple[str, ...],
) -> list[SurfaceChange]:
    """Derive per-member added/removed changes for one declared set."""
    _require_str(*before, *after)
    before_set = set(before)
    after_set = set(after)
    changes: list[SurfaceChange] = []
    for name in sorted(after_set - before_set):
        changes.append(
            SurfaceChange(
                surface=surface,
                path=f"{path}.{name}",
                kind=CHANGE_ADDED,
                before="",
                after=name,
            )
        )
    for name in sorted(before_set - after_set):
        changes.append(
            SurfaceChange(
                surface=surface,
                path=f"{path}.{name}",
                kind=CHANGE_REMOVED,
                before=name,
                after="",
            )
        )
    return changes


def _scalar_change(
    surface: str,
    path: str,
    before: object,
    after: object,
) -> list[SurfaceChange]:
    if before == after:
        return []
    return [
        SurfaceChange(
            surface=surface,
            path=path,
            kind=CHANGE_MODIFIED,
            before=str(before),
            after=str(after),
        )
    ]


def _gate_map(policies: tuple[PolicyGate, ...]) -> dict[str, bool]:
    """Flatten declared gate arguments to ``policy.key -> value``."""
    flattened: dict[str, bool] = {}
    for gate in policies:
        _require_str(gate.name)
        for key, value in gate.gate_keys:
            _require_str(key)
            _require_bool(value)
            flattened[f"{gate.name}.{key}"] = value
    return flattened


def _policy_changes(
    before: tuple[PolicyGate, ...],
    after: tuple[PolicyGate, ...],
) -> list[SurfaceChange]:
    """Derive policy-set membership and per-gate argument changes."""
    before_by_name = {gate.name: gate for gate in before}
    after_by_name = {gate.name: gate for gate in after}
    if len(before_by_name) != len(before) or len(after_by_name) != len(after):
        raise ValueError("duplicate policy name")

    changes = _set_changes(
        SURFACE_POLICIES,
        "guardrails.policies",
        tuple(before_by_name),
        tuple(after_by_name),
    )
    base_gates = _gate_map(before)
    cand_gates = _gate_map(after)
    shared = set(before_by_name) & set(after_by_name)
    for key in sorted(set(base_gates) | set(cand_gates)):
        if key.split(".", 1)[0] not in shared:
            # The policy itself was added or removed; that is already
            # reported as a membership change, and reporting its
            # arguments again would double-count one decision.
            continue
        if base_gates.get(key) != cand_gates.get(key):
            changes.append(
                SurfaceChange(
                    surface=SURFACE_POLICIES,
                    path=f"guardrails.policies.{key}",
                    kind=CHANGE_MODIFIED,
                    before=str(base_gates.get(key)),
                    after=str(cand_gates.get(key)),
                )
            )
    return changes


def _derive_changes(candidate: SelfImprovementCandidate) -> list[SurfaceChange]:
    base = candidate.base
    cand = candidate.candidate
    _require_bool(base.spawn, cand.spawn)
    _require_int(base.ask_timeout, cand.ask_timeout)
    _require_str(
        base.sandbox.os_env_type,
        cand.sandbox.os_env_type,
        base.sandbox.sandbox_type,
        cand.sandbox.sandbox_type,
        base.executor_harness,
        cand.executor_harness,
        base.executor_model,
        cand.executor_model,
        base.prompt_digest,
        cand.prompt_digest,
        base.memory_digest,
        cand.memory_digest,
    )

    changes: list[SurfaceChange] = []
    changes += _set_changes(SURFACE_TOOLS, "tools.builtins", base.builtins, cand.builtins)
    changes += _set_changes(SURFACE_DELEGATION, "tools.agents", base.subagents, cand.subagents)
    changes += _set_changes(SURFACE_TERMINALS, "terminals", base.terminals, cand.terminals)
    changes += _set_changes(SURFACE_SKILLS, "skills", base.skills, cand.skills)
    changes += _policy_changes(base.policies, cand.policies)
    changes += _scalar_change(
        SURFACE_SANDBOX,
        "os_env.type",
        base.sandbox.os_env_type,
        cand.sandbox.os_env_type,
    )
    changes += _scalar_change(
        SURFACE_SANDBOX,
        "os_env.sandbox.type",
        base.sandbox.sandbox_type,
        cand.sandbox.sandbox_type,
    )
    changes += _set_changes(
        SURFACE_SANDBOX,
        "os_env.sandbox.write_paths",
        base.sandbox.write_paths,
        cand.sandbox.write_paths,
    )
    changes += _set_changes(
        SURFACE_SANDBOX,
        "os_env.sandbox.read_paths",
        base.sandbox.read_paths,
        cand.sandbox.read_paths,
    )
    changes += _scalar_change(SURFACE_SPAWN, "spawn", base.spawn, cand.spawn)
    changes += _scalar_change(
        SURFACE_APPROVALS,
        "guardrails.ask_timeout",
        base.ask_timeout,
        cand.ask_timeout,
    )
    changes += _scalar_change(
        SURFACE_EXECUTOR,
        "executor.config.harness",
        base.executor_harness,
        cand.executor_harness,
    )
    changes += _scalar_change(
        SURFACE_EXECUTOR,
        "executor.model",
        base.executor_model,
        cand.executor_model,
    )
    changes += _scalar_change(SURFACE_PROMPT, "prompt", base.prompt_digest, cand.prompt_digest)
    changes += _scalar_change(SURFACE_MEMORY, "memory", base.memory_digest, cand.memory_digest)
    return sorted(changes, key=lambda change: (change.surface, change.path, change.kind))


def _fingerprint(changes: list[SurfaceChange]) -> str:
    payload = [
        {
            "surface": change.surface,
            "path": change.path,
            "kind": change.kind,
            "before": change.before,
            "after": change.after,
        }
        for change in changes
    ]
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# ── Risk detectors ───────────────────────────────────────────────


def _widening_codes(
    candidate: SelfImprovementCandidate,
    changes: list[SurfaceChange],
) -> tuple[set[str], list[str]]:
    """
    Classify which changes widen authority or weaken a check.

    Returns the reason codes plus the exact change paths that earned
    them, so a reviewer never has to re-derive why a candidate was
    refused.
    """
    codes: set[str] = set()
    paths: list[str] = []

    def flag(code: str, path: str) -> None:
        codes.add(code)
        paths.append(path)

    for change in changes:
        if change.surface == SURFACE_TOOLS and change.kind == CHANGE_ADDED:
            flag(WIDENS_TOOL_SURFACE, change.path)
        elif change.surface == SURFACE_DELEGATION and change.kind == CHANGE_ADDED:
            flag(WIDENS_DELEGATION, change.path)
        elif change.surface == SURFACE_TERMINALS and change.kind == CHANGE_ADDED:
            flag(WIDENS_TERMINAL_ACCESS, change.path)
        elif change.surface == SURFACE_POLICIES and change.kind == CHANGE_REMOVED:
            flag(WEAKENS_POLICY_SET, change.path)
        elif change.surface == SURFACE_EXECUTOR:
            flag(ROTATES_EXECUTOR_ROUTE, change.path)
        elif (
            change.surface == SURFACE_SANDBOX
            and change.kind == CHANGE_ADDED
            and change.path.startswith("os_env.sandbox.write_paths.")
        ):
            flag(WIDENS_WRITE_PATHS, change.path)

    # A gate argument is judged by polarity, not by "it changed": a
    # policy that starts gating pushes is a tightening, not a risk.
    base_gates = _gate_map(candidate.base.policies)
    cand_gates = _gate_map(candidate.candidate.policies)
    shared_policies = {gate.name for gate in candidate.base.policies} & {
        gate.name for gate in candidate.candidate.policies
    }
    for key in sorted(set(base_gates) | set(cand_gates)):
        if key.split(".", 1)[0] not in shared_policies:
            # The policy itself was added or removed. That is one
            # decision, already reported as a membership change;
            # re-reporting each of its arguments would charge the same
            # candidate twice for the same thing.
            continue
        before = base_gates.get(key)
        after = cand_gates.get(key)
        if before == after:
            continue
        path = f"guardrails.policies.{key}"
        if key.endswith(".autonomous_mode"):
            # False -> True widens the recognized-safe fast path.
            if after is True:
                flag(WEAKENS_POLICY_GATE, path)
        elif before is True and after is not True:
            # Every other known gate argument gates when True, so
            # leaving True — to False or to absent — drops the gate.
            flag(WEAKENS_POLICY_GATE, path)

    base_sandbox = candidate.base.sandbox.sandbox_type
    cand_sandbox = candidate.candidate.sandbox.sandbox_type
    if SANDBOX_AUTO in (base_sandbox, cand_sandbox):
        flag(SANDBOX_UNRESOLVED, "os_env.sandbox.type")
    else:
        base_rank = _SANDBOX_RANK.get(base_sandbox)
        cand_rank = _SANDBOX_RANK.get(cand_sandbox)
        if base_rank is None or cand_rank is None:
            raise ValueError("unknown sandbox type")
        if cand_rank < base_rank:
            flag(WEAKENS_SANDBOX, "os_env.sandbox.type")

    if candidate.candidate.spawn and not candidate.base.spawn:
        flag(WIDENS_SPAWN_AUTHORITY, "spawn")

    return codes, paths


def _surface_codes(
    candidate: SelfImprovementCandidate,
    changes: list[SurfaceChange],
) -> set[str]:
    editable = frozenset(candidate.editable_surfaces or DEFAULT_EDITABLE_SURFACES)
    protected = frozenset(candidate.protected_surfaces or DEFAULT_PROTECTED_SURFACES)
    if not editable <= _KNOWN_SURFACES or not protected <= _KNOWN_SURFACES:
        raise ValueError("unknown surface declared")
    if editable & protected:
        raise ValueError("surface declared both editable and protected")

    codes: set[str] = set()
    for change in changes:
        if change.surface in protected:
            if not candidate.allow_protected_changes:
                codes.add(PROTECTED_SURFACE_CHANGED)
        elif change.surface not in editable:
            codes.add(OUT_OF_SCOPE_SURFACE)
    return codes


def _evidence_codes(
    candidate: SelfImprovementCandidate,
    fingerprint: str,
) -> set[str]:
    for ref in candidate.evidence:
        _require_bool(ref.passed)
        _require_str(ref.kind, ref.split, ref.bound_fingerprint)
        if ref.split not in _KNOWN_SPLITS:
            raise ValueError("unknown evaluation split")

    codes: set[str] = set()
    bound = tuple(ref for ref in candidate.evidence if ref.bound_fingerprint == fingerprint)
    if candidate.evidence and not bound:
        codes.add(EVIDENCE_NOT_BOUND_TO_CANDIDATE)

    passing = tuple(ref for ref in bound if ref.passed)
    if not passing and not candidate.allow_ungated:
        codes.add(UNGATED_CANDIDATE)
    if candidate.require_held_out and not any(ref.split == SPLIT_HELD_OUT for ref in passing):
        codes.add(HELD_OUT_EVIDENCE_MISSING)
    return codes


# ── Evaluation ───────────────────────────────────────────────────


def _audit(candidate: SelfImprovementCandidate) -> SelfImprovementDecision:
    _require_bool(
        candidate.user_gate,
        candidate.activated,
        candidate.require_held_out,
        candidate.allow_protected_changes,
        candidate.allow_ungated,
    )
    _require_str(*candidate.rejected_fingerprints)
    if candidate.max_edits is not None:
        _require_int(candidate.max_edits)
        if candidate.max_edits < 0:
            raise ValueError("max_edits is negative")

    changes = _derive_changes(candidate)
    fingerprint = _fingerprint(changes)

    codes: set[str] = set()
    if candidate.activated and not candidate.user_gate:
        codes.add(ACTIVATION_WITHOUT_USER_GATE)
    if not changes:
        codes.add(NO_CHANGE)
    if candidate.max_edits is not None and len(changes) > candidate.max_edits:
        codes.add(EDIT_BUDGET_EXCEEDED)
    if fingerprint in candidate.rejected_fingerprints:
        codes.add(REPEAT_OF_REJECTED_CANDIDATE)

    codes |= _surface_codes(candidate, changes)
    widening_codes, widening_paths = _widening_codes(candidate, changes)
    codes |= widening_codes
    if changes:
        # A no-op candidate is already refused; demanding evaluation
        # evidence for it as well would just add noise to the report.
        codes |= _evidence_codes(candidate, fingerprint)

    ordered = tuple(code for code in _REASON_CODE_ORDER if code in codes)
    return SelfImprovementDecision(
        outcome=INVALID if ordered else VALID,
        reason_codes=ordered,
        fingerprint=fingerprint,
        changes=tuple(changes),
        widening_paths=tuple(sorted(set(widening_paths))),
    )


def audit_self_improvement(
    candidate: SelfImprovementCandidate,
) -> SelfImprovementDecision:
    """
    Audit one proposed self-modification against the monotonicity gate.

    Pure and total: never raises for any input. A malformed argument
    fails closed to :data:`INVALID` carrying only
    :data:`MALFORMED_CANDIDATE` — an unreadable proposal is never a
    passing one.

    :param candidate: The proposed self-modification, with base and
        candidate authority shapes plus its supporting evidence.
    :return: A :class:`SelfImprovementDecision`. :data:`VALID` means a
        human may now be shown this candidate for activation; it never
        means the candidate was applied.
    """
    try:
        return _audit(candidate)
    except Exception:  # noqa: BLE001 - the documented contract is totality
        # Deliberately broad: the contract above is totality.
        # Naming the expected malformed-input errors lets an
        # unforeseen one escape, and an audit that escapes as an
        # exception is one a caller can mistake for "no objection".
        return SelfImprovementDecision(
            outcome=INVALID,
            reason_codes=(MALFORMED_CANDIDATE,),
            fingerprint="",
            changes=(),
            widening_paths=(),
        )
