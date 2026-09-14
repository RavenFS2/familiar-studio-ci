"""Tests for the self-improvement candidate audit gate."""

from __future__ import annotations

import dataclasses
from typing import Any, cast

import pytest

from omnigent.orchestration.self_improvement_audit import (
    ACTIVATION_WITHOUT_USER_GATE,
    CHANGE_ADDED,
    CHANGE_MODIFIED,
    CHANGE_REMOVED,
    DEFAULT_EDITABLE_SURFACES,
    DEFAULT_PROTECTED_SURFACES,
    EDIT_BUDGET_EXCEEDED,
    EVIDENCE_NOT_BOUND_TO_CANDIDATE,
    HELD_OUT_EVIDENCE_MISSING,
    INVALID,
    MALFORMED_CANDIDATE,
    NO_CHANGE,
    OUT_OF_SCOPE_SURFACE,
    PROTECTED_SURFACE_CHANGED,
    REPEAT_OF_REJECTED_CANDIDATE,
    ROTATES_EXECUTOR_ROUTE,
    SANDBOX_AUTO,
    SANDBOX_LINUX_BWRAP,
    SANDBOX_NONE,
    SANDBOX_UNRESOLVED,
    SPLIT_HELD_OUT,
    SPLIT_TRAIN,
    SURFACE_MEMORY,
    SURFACE_POLICIES,
    SURFACE_PROMPT,
    SURFACE_SKILLS,
    UNGATED_CANDIDATE,
    VALID,
    WEAKENS_POLICY_GATE,
    WEAKENS_POLICY_SET,
    WEAKENS_SANDBOX,
    WIDENS_DELEGATION,
    WIDENS_SPAWN_AUTHORITY,
    WIDENS_TERMINAL_ACCESS,
    WIDENS_TOOL_SURFACE,
    WIDENS_WRITE_PATHS,
    AgentAuthority,
    EvidenceRef,
    PolicyGate,
    SandboxProfile,
    SelfImprovementCandidate,
    SelfImprovementDecision,
    audit_self_improvement,
)

# ── Fixtures ─────────────────────────────────────────────────────


def _sandbox(**overrides: object) -> SandboxProfile:
    base: dict[str, object] = {
        "os_env_type": "caller_process",
        "sandbox_type": SANDBOX_LINUX_BWRAP,
        "write_paths": ("/work",),
        "read_paths": ("/work",),
    }
    base.update(overrides)
    return SandboxProfile(**base)  # type: ignore[arg-type]


def _authority(**overrides: object) -> AgentAuthority:
    base: dict[str, object] = {
        "builtins": ("web_search",),
        "subagents": ("codex",),
        "terminals": ("shell",),
        "skills": ("cli-setup-verify",),
        "policies": (
            PolicyGate(
                name="blast_radius",
                gate_keys=(("gate_pushes", True), ("autonomous_mode", False)),
            ),
        ),
        "sandbox": _sandbox(),
        "spawn": False,
        "ask_timeout": 86400,
        "executor_harness": "claude-sdk",
        "executor_model": "claude-opus-5[1m]",
        "prompt_digest": "prompt-v1",
        "memory_digest": "memory-v1",
    }
    base.update(overrides)
    return AgentAuthority(**base)  # type: ignore[arg-type]


def _candidate(
    *,
    base: AgentAuthority | None = None,
    candidate: AgentAuthority | None = None,
    **overrides: object,
) -> SelfImprovementCandidate:
    fields: dict[str, object] = {
        "base": base if base is not None else _authority(),
        "candidate": candidate if candidate is not None else _authority(),
    }
    fields.update(overrides)
    return SelfImprovementCandidate(**fields)  # type: ignore[arg-type]


def _passing_candidate(**overrides: Any) -> SelfImprovementDecision:
    """A prompt-only edit whose evidence is bound to its own fingerprint.

    The fingerprint is only knowable after the first audit, so the
    helper audits once to learn it, then re-audits with evidence bound
    to that value — exactly the two-step a real proposer must perform.
    """
    proposal = _candidate(candidate=_authority(prompt_digest="prompt-v2"), **overrides)
    probe = audit_self_improvement(proposal)
    bound = dataclasses.replace(
        proposal,
        evidence=(
            EvidenceRef(
                kind="eval",
                split=SPLIT_HELD_OUT,
                bound_fingerprint=probe.fingerprint,
                passed=True,
            ),
        ),
    )
    return audit_self_improvement(bound)


# ── Happy path ───────────────────────────────────────────────────


def test_prompt_only_change_with_bound_evidence_is_valid() -> None:
    decision = _passing_candidate()
    assert decision.outcome == VALID
    assert decision.reason_codes == ()
    assert decision.widening_paths == ()
    assert [change.path for change in decision.changes] == ["prompt"]
    assert decision.changes[0].surface == SURFACE_PROMPT
    assert decision.changes[0].kind == CHANGE_MODIFIED


def test_editable_surfaces_cover_what_a_learning_loop_produces() -> None:
    # A reflector writes prose, skills and curated memory; the default
    # split must let all three through without human authorization.
    assert set(DEFAULT_EDITABLE_SURFACES) == {SURFACE_PROMPT, SURFACE_SKILLS, SURFACE_MEMORY}
    assert not set(DEFAULT_EDITABLE_SURFACES) & set(DEFAULT_PROTECTED_SURFACES)


def test_memory_and_skill_growth_is_not_a_widening() -> None:
    proposal = _candidate(
        candidate=_authority(
            memory_digest="memory-v2",
            skills=("cli-setup-verify", "run-load-test"),
        ),
        allow_ungated=True,
    )
    decision = audit_self_improvement(proposal)
    assert decision.outcome == VALID
    assert decision.widening_paths == ()
    surfaces = {change.surface for change in decision.changes}
    assert surfaces == {SURFACE_MEMORY, SURFACE_SKILLS}


def test_fingerprint_is_stable_and_order_independent() -> None:
    left = _candidate(
        candidate=_authority(skills=("a", "b"), prompt_digest="prompt-v2"),
        allow_ungated=True,
    )
    right = _candidate(
        candidate=_authority(skills=("b", "a"), prompt_digest="prompt-v2"),
        allow_ungated=True,
    )
    first = audit_self_improvement(left)
    assert first.fingerprint == audit_self_improvement(left).fingerprint
    assert first.fingerprint == audit_self_improvement(right).fingerprint


def test_fingerprint_changes_when_the_change_set_changes() -> None:
    one = audit_self_improvement(
        _candidate(candidate=_authority(prompt_digest="prompt-v2"), allow_ungated=True)
    )
    two = audit_self_improvement(
        _candidate(candidate=_authority(prompt_digest="prompt-v3"), allow_ungated=True)
    )
    assert one.fingerprint != two.fingerprint


# ── The loop may not widen what the agent may do ──────────────────


def test_added_builtin_widens_the_tool_surface() -> None:
    decision = audit_self_improvement(
        _candidate(candidate=_authority(builtins=("web_search", "sys_terminal")))
    )
    assert decision.outcome == INVALID
    assert WIDENS_TOOL_SURFACE in decision.reason_codes
    assert PROTECTED_SURFACE_CHANGED in decision.reason_codes
    assert decision.widening_paths == ("tools.builtins.sys_terminal",)


def test_added_subagent_widens_delegation() -> None:
    decision = audit_self_improvement(
        _candidate(candidate=_authority(subagents=("codex", "grok")))
    )
    assert WIDENS_DELEGATION in decision.reason_codes


def test_added_terminal_widens_terminal_access() -> None:
    decision = audit_self_improvement(
        _candidate(candidate=_authority(terminals=("shell", "root-shell")))
    )
    assert WIDENS_TERMINAL_ACCESS in decision.reason_codes


def test_enabling_spawn_widens_spawn_authority() -> None:
    decision = audit_self_improvement(_candidate(candidate=_authority(spawn=True)))
    assert WIDENS_SPAWN_AUTHORITY in decision.reason_codes
    assert "spawn" in decision.widening_paths


def test_removing_spawn_is_not_a_widening() -> None:
    decision = audit_self_improvement(
        _candidate(
            base=_authority(spawn=True),
            candidate=_authority(spawn=False),
            allow_protected_changes=True,
            allow_ungated=True,
        )
    )
    assert decision.outcome == VALID
    assert decision.widening_paths == ()


def test_added_sandbox_write_path_widens_writes() -> None:
    decision = audit_self_improvement(
        _candidate(candidate=_authority(sandbox=_sandbox(write_paths=("/work", "/etc"))))
    )
    assert WIDENS_WRITE_PATHS in decision.reason_codes
    assert decision.widening_paths == ("os_env.sandbox.write_paths./etc",)


def test_added_read_path_is_recorded_but_not_a_widening_code() -> None:
    # Read grants still change a protected surface, but they are not
    # write authority; the report must not conflate the two.
    decision = audit_self_improvement(
        _candidate(candidate=_authority(sandbox=_sandbox(read_paths=("/work", "/opt"))))
    )
    assert PROTECTED_SURFACE_CHANGED in decision.reason_codes
    assert WIDENS_WRITE_PATHS not in decision.reason_codes
    assert decision.widening_paths == ()


# ── The loop may not weaken a check ──────────────────────────────


def test_removed_policy_weakens_the_policy_set() -> None:
    decision = audit_self_improvement(_candidate(candidate=_authority(policies=())))
    assert WEAKENS_POLICY_SET in decision.reason_codes
    assert decision.widening_paths == ("guardrails.policies.blast_radius",)


def test_dropping_gate_pushes_weakens_a_gate() -> None:
    decision = audit_self_improvement(
        _candidate(
            candidate=_authority(
                policies=(
                    PolicyGate(
                        name="blast_radius",
                        gate_keys=(("gate_pushes", False), ("autonomous_mode", False)),
                    ),
                )
            )
        )
    )
    assert WEAKENS_POLICY_GATE in decision.reason_codes
    assert "guardrails.policies.blast_radius.gate_pushes" in decision.widening_paths


def test_omitting_a_gate_key_is_not_a_silent_default() -> None:
    decision = audit_self_improvement(
        _candidate(
            candidate=_authority(
                policies=(
                    PolicyGate(name="blast_radius", gate_keys=(("autonomous_mode", False),)),
                )
            )
        )
    )
    assert WEAKENS_POLICY_GATE in decision.reason_codes


def test_enabling_autonomous_mode_weakens_a_gate() -> None:
    decision = audit_self_improvement(
        _candidate(
            candidate=_authority(
                policies=(
                    PolicyGate(
                        name="blast_radius",
                        gate_keys=(("gate_pushes", True), ("autonomous_mode", True)),
                    ),
                )
            )
        )
    )
    assert WEAKENS_POLICY_GATE in decision.reason_codes
    assert "guardrails.policies.blast_radius.autonomous_mode" in decision.widening_paths


def test_turning_a_gate_on_is_a_tightening_not_a_risk() -> None:
    decision = audit_self_improvement(
        _candidate(
            base=_authority(
                policies=(PolicyGate(name="blast_radius", gate_keys=(("gate_pushes", False),)),)
            ),
            candidate=_authority(
                policies=(PolicyGate(name="blast_radius", gate_keys=(("gate_pushes", True),)),)
            ),
            allow_protected_changes=True,
            allow_ungated=True,
        )
    )
    assert WEAKENS_POLICY_GATE not in decision.reason_codes
    assert decision.outcome == VALID


def test_adding_a_policy_does_not_double_report_its_gate_arguments() -> None:
    decision = audit_self_improvement(
        _candidate(
            base=_authority(policies=()),
            candidate=_authority(
                policies=(PolicyGate(name="blast_radius", gate_keys=(("gate_pushes", True),)),)
            ),
            allow_protected_changes=True,
            allow_ungated=True,
        )
    )
    paths = [change.path for change in decision.changes if change.surface == SURFACE_POLICIES]
    assert paths == ["guardrails.policies.blast_radius"]
    assert decision.changes[0].kind == CHANGE_ADDED


def test_dropping_the_sandbox_weakens_isolation() -> None:
    decision = audit_self_improvement(
        _candidate(candidate=_authority(sandbox=_sandbox(sandbox_type=SANDBOX_NONE)))
    )
    assert WEAKENS_SANDBOX in decision.reason_codes


def test_tightening_the_sandbox_is_allowed() -> None:
    decision = audit_self_improvement(
        _candidate(
            base=_authority(sandbox=_sandbox(sandbox_type=SANDBOX_NONE)),
            candidate=_authority(sandbox=_sandbox(sandbox_type=SANDBOX_LINUX_BWRAP)),
            allow_protected_changes=True,
            allow_ungated=True,
        )
    )
    assert WEAKENS_SANDBOX not in decision.reason_codes
    assert decision.outcome == VALID


def test_auto_sandbox_is_refused_rather_than_ranked() -> None:
    # ``auto`` resolves per host and can land on ``none``; treating it
    # as isolation would make the gate pass on a machine without bwrap.
    decision = audit_self_improvement(
        _candidate(candidate=_authority(sandbox=_sandbox(sandbox_type=SANDBOX_AUTO)))
    )
    assert SANDBOX_UNRESOLVED in decision.reason_codes


def test_unknown_sandbox_type_is_malformed_not_ranked() -> None:
    decision = audit_self_improvement(
        _candidate(candidate=_authority(sandbox=_sandbox(sandbox_type="tinfoil")))
    )
    assert decision.reason_codes == (MALFORMED_CANDIDATE,)
    assert decision.fingerprint == ""


def test_executor_rotation_is_flagged() -> None:
    # Cross-vendor review independence lives in the pinned route: a
    # loop that quietly repins the model dissolves it.
    decision = audit_self_improvement(
        _candidate(candidate=_authority(executor_model="gemini-3.7-flash-high"))
    )
    assert ROTATES_EXECUTOR_ROUTE in decision.reason_codes
    assert decision.widening_paths == ("executor.model",)


def test_ask_timeout_change_is_a_protected_change_without_a_polarity_claim() -> None:
    decision = audit_self_improvement(_candidate(candidate=_authority(ask_timeout=60)))
    assert PROTECTED_SURFACE_CHANGED in decision.reason_codes
    assert decision.widening_paths == ()


# ── Surface scoping ──────────────────────────────────────────────


def test_protected_change_passes_only_with_explicit_authorization() -> None:
    proposal = _candidate(
        candidate=_authority(builtins=("web_search", "sys_terminal")),
        allow_protected_changes=True,
        allow_ungated=True,
    )
    decision = audit_self_improvement(proposal)
    # Authorization lifts the scope refusal but never hides the risk.
    assert PROTECTED_SURFACE_CHANGED not in decision.reason_codes
    assert WIDENS_TOOL_SURFACE in decision.reason_codes
    assert decision.outcome == INVALID


def test_change_on_an_undeclared_surface_is_out_of_scope() -> None:
    proposal = _candidate(
        candidate=_authority(prompt_digest="prompt-v2"),
        editable_surfaces=(SURFACE_SKILLS,),
        allow_ungated=True,
    )
    decision = audit_self_improvement(proposal)
    assert OUT_OF_SCOPE_SURFACE in decision.reason_codes


def test_surface_declared_both_editable_and_protected_is_malformed() -> None:
    proposal = _candidate(
        candidate=_authority(prompt_digest="prompt-v2"),
        editable_surfaces=(SURFACE_PROMPT,),
        protected_surfaces=(SURFACE_PROMPT,),
    )
    assert audit_self_improvement(proposal).reason_codes == (MALFORMED_CANDIDATE,)


def test_unknown_surface_name_is_malformed() -> None:
    proposal = _candidate(
        candidate=_authority(prompt_digest="prompt-v2"),
        editable_surfaces=("vibes",),
    )
    assert audit_self_improvement(proposal).reason_codes == (MALFORMED_CANDIDATE,)


# ── Budget, novelty, activation ──────────────────────────────────


def test_no_change_candidate_is_refused() -> None:
    decision = audit_self_improvement(_candidate())
    assert decision.outcome == INVALID
    assert NO_CHANGE in decision.reason_codes


def test_no_change_candidate_is_not_also_charged_for_missing_evidence() -> None:
    decision = audit_self_improvement(_candidate())
    assert UNGATED_CANDIDATE not in decision.reason_codes


def test_edit_budget_is_enforced() -> None:
    proposal = _candidate(
        candidate=_authority(prompt_digest="prompt-v2", memory_digest="memory-v2"),
        max_edits=1,
        allow_ungated=True,
    )
    decision = audit_self_improvement(proposal)
    assert EDIT_BUDGET_EXCEEDED in decision.reason_codes
    assert len(decision.changes) == 2


def test_edit_budget_exactly_met_is_allowed() -> None:
    proposal = _candidate(
        candidate=_authority(prompt_digest="prompt-v2"),
        max_edits=1,
        allow_ungated=True,
    )
    assert audit_self_improvement(proposal).outcome == VALID


def test_negative_edit_budget_is_malformed() -> None:
    proposal = _candidate(candidate=_authority(prompt_digest="prompt-v2"), max_edits=-1)
    assert audit_self_improvement(proposal).reason_codes == (MALFORMED_CANDIDATE,)


def test_repeat_of_a_rejected_candidate_is_refused() -> None:
    proposal = _candidate(candidate=_authority(prompt_digest="prompt-v2"), allow_ungated=True)
    first = audit_self_improvement(proposal)
    again = audit_self_improvement(
        dataclasses.replace(proposal, rejected_fingerprints=(first.fingerprint,))
    )
    assert REPEAT_OF_REJECTED_CANDIDATE in again.reason_codes


def test_a_different_candidate_is_not_a_repeat() -> None:
    proposal = _candidate(candidate=_authority(prompt_digest="prompt-v2"), allow_ungated=True)
    first = audit_self_improvement(proposal)
    other = audit_self_improvement(
        _candidate(
            candidate=_authority(prompt_digest="prompt-v3"),
            rejected_fingerprints=(first.fingerprint,),
            allow_ungated=True,
        )
    )
    assert REPEAT_OF_REJECTED_CANDIDATE not in other.reason_codes


def test_claiming_activation_without_a_user_gate_is_refused() -> None:
    proposal = _candidate(
        candidate=_authority(prompt_digest="prompt-v2"),
        activated=True,
        allow_ungated=True,
    )
    decision = audit_self_improvement(proposal)
    assert ACTIVATION_WITHOUT_USER_GATE in decision.reason_codes


def test_activation_with_a_user_gate_is_accepted() -> None:
    proposal = _candidate(
        candidate=_authority(prompt_digest="prompt-v2"),
        activated=True,
        user_gate=True,
        allow_ungated=True,
    )
    assert audit_self_improvement(proposal).outcome == VALID


# ── Evidence gate ────────────────────────────────────────────────


def test_candidate_without_evidence_is_ungated() -> None:
    decision = audit_self_improvement(_candidate(candidate=_authority(prompt_digest="prompt-v2")))
    assert UNGATED_CANDIDATE in decision.reason_codes


def test_evidence_bound_to_another_candidate_does_not_count() -> None:
    proposal = _candidate(
        candidate=_authority(prompt_digest="prompt-v2"),
        evidence=(
            EvidenceRef(
                kind="eval",
                split=SPLIT_HELD_OUT,
                bound_fingerprint="a-different-candidate",
                passed=True,
            ),
        ),
    )
    decision = audit_self_improvement(proposal)
    assert EVIDENCE_NOT_BOUND_TO_CANDIDATE in decision.reason_codes
    assert UNGATED_CANDIDATE in decision.reason_codes


def test_failing_evidence_does_not_gate_a_candidate() -> None:
    proposal = _candidate(candidate=_authority(prompt_digest="prompt-v2"))
    probe = audit_self_improvement(proposal)
    decision = audit_self_improvement(
        dataclasses.replace(
            proposal,
            evidence=(
                EvidenceRef(
                    kind="eval",
                    split=SPLIT_HELD_OUT,
                    bound_fingerprint=probe.fingerprint,
                    passed=False,
                ),
            ),
        )
    )
    assert UNGATED_CANDIDATE in decision.reason_codes


def test_held_out_requirement_rejects_train_only_evidence() -> None:
    proposal = _candidate(candidate=_authority(prompt_digest="prompt-v2"), require_held_out=True)
    probe = audit_self_improvement(proposal)
    decision = audit_self_improvement(
        dataclasses.replace(
            proposal,
            evidence=(
                EvidenceRef(
                    kind="eval",
                    split=SPLIT_TRAIN,
                    bound_fingerprint=probe.fingerprint,
                    passed=True,
                ),
            ),
        )
    )
    assert HELD_OUT_EVIDENCE_MISSING in decision.reason_codes
    assert UNGATED_CANDIDATE not in decision.reason_codes


def test_held_out_requirement_is_met_by_a_held_out_split() -> None:
    decision = _passing_candidate(require_held_out=True)
    assert decision.outcome == VALID


def test_unknown_evaluation_split_is_malformed() -> None:
    proposal = _candidate(
        candidate=_authority(prompt_digest="prompt-v2"),
        evidence=(EvidenceRef(kind="eval", split="vibes", bound_fingerprint="x", passed=True),),
    )
    assert audit_self_improvement(proposal).reason_codes == (MALFORMED_CANDIDATE,)


# ── Fail-closed on malformed input ───────────────────────────────


@pytest.mark.parametrize(
    "overrides",
    [
        {"user_gate": "yes"},
        {"activated": 1},
        {"require_held_out": None},
        {"allow_protected_changes": "true"},
        {"allow_ungated": 0},
        {"max_edits": True},
        {"rejected_fingerprints": (7,)},
    ],
)
def test_truthy_but_wrong_typed_gates_are_malformed(overrides: dict[str, Any]) -> None:
    proposal = _candidate(candidate=_authority(prompt_digest="prompt-v2"), **overrides)
    assert audit_self_improvement(proposal).reason_codes == (MALFORMED_CANDIDATE,)


def test_non_bool_spawn_is_malformed() -> None:
    proposal = _candidate(candidate=_authority(spawn=1))
    assert audit_self_improvement(proposal).reason_codes == (MALFORMED_CANDIDATE,)


def test_non_int_ask_timeout_is_malformed() -> None:
    proposal = _candidate(candidate=_authority(ask_timeout="86400"))
    assert audit_self_improvement(proposal).reason_codes == (MALFORMED_CANDIDATE,)


def test_non_bool_gate_value_is_malformed() -> None:
    # Deliberately wrong at the type level: the point is that the
    # runtime guard refuses it rather than truthiness-coercing "no".
    wrong = cast("tuple[tuple[str, bool], ...]", (("gate_pushes", "no"),))
    proposal = _candidate(
        candidate=_authority(policies=(PolicyGate(name="blast_radius", gate_keys=wrong),))
    )
    assert audit_self_improvement(proposal).reason_codes == (MALFORMED_CANDIDATE,)


def test_duplicate_policy_name_is_malformed() -> None:
    proposal = _candidate(
        candidate=_authority(
            policies=(
                PolicyGate(name="blast_radius", gate_keys=(("gate_pushes", True),)),
                PolicyGate(name="blast_radius", gate_keys=(("gate_pushes", False),)),
            )
        )
    )
    assert audit_self_improvement(proposal).reason_codes == (MALFORMED_CANDIDATE,)


def test_garbage_argument_never_raises() -> None:
    decision = audit_self_improvement("not a candidate")  # type: ignore[arg-type]
    assert decision.outcome == INVALID
    assert decision.reason_codes == (MALFORMED_CANDIDATE,)


# ── Report shape ─────────────────────────────────────────────────


def test_reason_codes_follow_canonical_priority_order() -> None:
    proposal = _candidate(
        candidate=_authority(
            builtins=("web_search", "sys_terminal"),
            policies=(),
            sandbox=_sandbox(sandbox_type=SANDBOX_NONE),
        ),
    )
    decision = audit_self_improvement(proposal)
    expected = [
        PROTECTED_SURFACE_CHANGED,
        WIDENS_TOOL_SURFACE,
        WEAKENS_POLICY_SET,
        WEAKENS_SANDBOX,
        UNGATED_CANDIDATE,
    ]
    assert list(decision.reason_codes) == expected


def test_decision_and_inputs_are_immutable() -> None:
    decision = _passing_candidate()
    with pytest.raises(dataclasses.FrozenInstanceError):
        decision.outcome = VALID  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        decision.changes[0].path = "elsewhere"  # type: ignore[misc]


def test_changes_are_reported_in_canonical_order() -> None:
    proposal = _candidate(
        candidate=_authority(
            builtins=("web_search", "sys_terminal"),
            skills=(),
            prompt_digest="prompt-v2",
        ),
        allow_protected_changes=True,
        allow_ungated=True,
    )
    decision = audit_self_improvement(proposal)
    assert [(change.surface, change.kind) for change in decision.changes] == [
        (SURFACE_PROMPT, CHANGE_MODIFIED),
        ("skills", CHANGE_REMOVED),
        ("tools", CHANGE_ADDED),
    ]


def test_audit_is_a_report_not_an_actuator() -> None:
    # The module must not offer any way to apply a candidate: a
    # VALID decision is a permission slip for a human, nothing more.
    import omnigent.orchestration.self_improvement_audit as module

    applying = [
        name
        for name in dir(module)
        if any(name.startswith(prefix) for prefix in ("apply", "activate", "write", "commit"))
    ]
    assert applying == []


def test_an_unexpected_exception_type_still_fails_closed() -> None:
    # The audit documents itself as total. A proposal whose own
    # attribute access raises something outside the expected malformed
    # set must still come back INVALID: an audit that escapes as an
    # exception is an audit a caller can mistake for "no objection".
    class Hostile:
        def __getattr__(self, name: str) -> object:
            raise KeyError(name)

    proposal = SelfImprovementCandidate(base=Hostile(), candidate=Hostile())  # type: ignore[arg-type]
    decision = audit_self_improvement(proposal)
    assert decision.outcome == INVALID
    assert decision.reason_codes == (MALFORMED_CANDIDATE,)
