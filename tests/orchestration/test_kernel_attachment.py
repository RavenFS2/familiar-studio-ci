"""Tests for the governance-kernel attachment layer."""

from __future__ import annotations

import pytest

from omnigent.orchestration.kernel_attachment import (
    ACTION_ALLOW,
    ACTION_ASK,
    ACTION_DENY,
    CLEAR,
    CRITICAL,
    ELEVATED,
    KERNEL_RAISED,
    MALFORMED_DECISION,
    NOTICE,
    STATUS_ASSESSED,
    STATUS_KERNEL_FAILED,
    STATUS_NOT_APPLICABLE,
    STATUS_UNPROJECTABLE,
    UNASSESSED,
    UNKNOWN_OUTCOME,
    UNPROJECTABLE_INPUT,
    FoldedAssessment,
    GateProfile,
    KernelBinding,
    KernelVerdict,
    assess,
    fold,
    is_more_severe,
    project_inputs,
)

# ── Fixtures: a stand-in kernel with the shared decision shape ───────


class _Decision:
    """Minimal stand-in for an ``omnigent.orchestration`` decision."""

    def __init__(self, outcome: str, reason_codes: tuple[str, ...] = ()) -> None:
        self.outcome = outcome
        self.reason_codes = reason_codes


def _kernel(caller_labels: object, target_labels: object) -> _Decision:
    if caller_labels == target_labels:
        return _Decision("ALLOWED")
    return _Decision("DENIED", ("COUNCIL_ID_MISMATCH", "STAGE_NOT_DEBATE"))


def _binding(**overrides: object) -> KernelBinding:
    base: dict[str, object] = {
        "name": "council_roster",
        "kernel": _kernel,
        "inputs": {
            "caller_labels": "context.labels",
            "target_labels": "data.arguments.target_labels",
        },
        "severity_by_outcome": {"ALLOWED": CLEAR, "DENIED": ELEVATED},
    }
    base.update(overrides)
    return KernelBinding(**base)  # type: ignore[arg-type]


def _event(
    labels: dict[str, str] | None = None,
    arguments: dict[str, object] | None = None,
    tool: str = "sys_session_send",
) -> dict[str, object]:
    return {
        "type": "tool_call",
        "target": tool,
        "data": {"name": tool, "arguments": arguments if arguments is not None else {}},
        "context": {"actor": {}, "usage": {}, "labels": labels or {}},
        "session_state": {},
    }


# ── The severity ladder ──────────────────────────────────────────────


def test_severity_ladder_is_ordered() -> None:
    assert is_more_severe(CRITICAL, ELEVATED)
    assert is_more_severe(ELEVATED, NOTICE)
    assert is_more_severe(NOTICE, CLEAR)
    assert not is_more_severe(CLEAR, NOTICE)


def test_severity_comparison_is_reflexive_by_default() -> None:
    for level in (CLEAR, NOTICE, ELEVATED, CRITICAL):
        assert is_more_severe(level, level)
        assert not is_more_severe(level, level, reflexive=False)


def test_unassessed_never_compares() -> None:
    """An assessment that did not happen has no place on the ladder."""
    with pytest.raises(ValueError):
        is_more_severe(UNASSESSED, CLEAR)
    with pytest.raises(ValueError):
        is_more_severe(CRITICAL, UNASSESSED)


def test_unknown_severity_is_rejected() -> None:
    with pytest.raises(ValueError):
        is_more_severe("SOMEWHAT", CLEAR)


# ── Projection of kernel inputs out of a runtime event ───────────────


def test_projection_resolves_dotted_paths() -> None:
    event = _event(labels={"a": "1"}, arguments={"target_labels": {"b": "2"}})
    projection = project_inputs(
        {"caller_labels": "context.labels", "target_labels": "data.arguments.target_labels"},
        event,
    )
    assert projection.ready
    assert projection.kwargs == {"caller_labels": {"a": "1"}, "target_labels": {"b": "2"}}
    assert projection.missing == ()


def test_projection_names_every_missing_input() -> None:
    projection = project_inputs(
        {"caller_labels": "context.labels", "target_labels": "data.arguments.target_labels"},
        {"context": {}, "data": {}},
    )
    assert not projection.ready
    assert projection.missing == ("caller_labels", "target_labels")
    assert projection.kwargs is None


def test_projection_treats_none_as_missing() -> None:
    """A present-but-null value is an absent input, not a null argument."""
    event = _event(arguments={"target_labels": None})
    projection = project_inputs({"target_labels": "data.arguments.target_labels"}, event)
    assert projection.missing == ("target_labels",)


def test_projection_through_a_non_mapping_is_missing_not_an_error() -> None:
    event = {"data": "a plain string"}
    projection = project_inputs({"x": "data.arguments.target_labels"}, event)
    assert projection.missing == ("x",)


def test_projection_keeps_falsy_values() -> None:
    """An empty mapping is a real input; only absence is missing."""
    event = _event(labels={}, arguments={"target_labels": {}})
    projection = project_inputs(
        {"caller_labels": "context.labels", "target_labels": "data.arguments.target_labels"},
        event,
    )
    assert projection.ready
    assert projection.kwargs == {"caller_labels": {}, "target_labels": {}}


# ── Assessment ───────────────────────────────────────────────────────


def test_assess_maps_a_kernel_outcome_to_a_severity() -> None:
    event = _event(labels={"x": "1"}, arguments={"target_labels": {"x": "2"}})
    verdict = assess(_binding(), event)
    assert verdict.kernel == "council_roster"
    assert verdict.status == STATUS_ASSESSED
    assert verdict.severity == ELEVATED
    assert verdict.outcome == "DENIED"
    assert verdict.reason_codes == ("COUNCIL_ID_MISMATCH", "STAGE_NOT_DEBATE")


def test_assess_reports_a_clear_outcome_without_reason_codes() -> None:
    event = _event(labels={"x": "1"}, arguments={"target_labels": {"x": "1"}})
    verdict = assess(_binding(), event)
    assert verdict.severity == CLEAR
    assert verdict.reason_codes == ()


def test_unprojectable_input_is_visible_and_unassessed() -> None:
    """The orphan case: the kernel is attached but cannot be evaluated."""
    verdict = assess(_binding(), _event(labels={"x": "1"}))
    assert verdict.status == STATUS_UNPROJECTABLE
    assert verdict.severity == UNASSESSED
    assert verdict.missing_inputs == ("target_labels",)
    assert verdict.reason_codes == (UNPROJECTABLE_INPUT,)
    assert verdict.outcome is None


def test_a_raising_kernel_is_contained_at_maximum_severity() -> None:
    def _boom(caller_labels: object, target_labels: object) -> _Decision:
        raise RuntimeError("secret-bearing payload")

    verdict = assess(
        _binding(kernel=_boom),
        _event(labels={"x": "1"}, arguments={"target_labels": {"y": "2"}}),
    )
    assert verdict.status == STATUS_KERNEL_FAILED
    assert verdict.severity == CRITICAL
    assert verdict.reason_codes == (KERNEL_RAISED,)
    # The exception type is diagnostic; its message may carry payload, so it
    # must not travel with the verdict.
    assert verdict.detail == "RuntimeError"


def test_an_unmapped_outcome_fails_closed() -> None:
    """A kernel that grew a new outcome must not slip through as clear."""

    def _new_outcome(caller_labels: object, target_labels: object) -> _Decision:
        return _Decision("DEGRADED", ("DIVERSITY_UNAVAILABLE",))

    verdict = assess(
        _binding(kernel=_new_outcome),
        _event(labels={"x": "1"}, arguments={"target_labels": {"y": "2"}}),
    )
    assert verdict.status == STATUS_ASSESSED
    assert verdict.severity == CRITICAL
    assert verdict.outcome == "DEGRADED"
    assert UNKNOWN_OUTCOME in verdict.reason_codes


def test_a_malformed_decision_fails_closed() -> None:
    def _not_a_decision(caller_labels: object, target_labels: object) -> object:
        return {"outcome": "ALLOWED"}

    verdict = assess(
        _binding(kernel=_not_a_decision),
        _event(labels={"x": "1"}, arguments={"target_labels": {"y": "2"}}),
    )
    assert verdict.severity == CRITICAL
    assert verdict.reason_codes == (MALFORMED_DECISION,)


def test_non_string_reason_codes_are_malformed() -> None:
    def _bad_codes(caller_labels: object, target_labels: object) -> _Decision:
        return _Decision("DENIED", (1, 2))  # type: ignore[arg-type]

    verdict = assess(
        _binding(kernel=_bad_codes),
        _event(labels={"x": "1"}, arguments={"target_labels": {"y": "2"}}),
    )
    assert verdict.severity == CRITICAL
    assert verdict.reason_codes == (MALFORMED_DECISION,)


def test_a_binding_scoped_to_other_tools_does_not_apply() -> None:
    binding = _binding(applies_to_tools=("sys_council_send",))
    verdict = assess(binding, _event(tool="bash"))
    assert verdict.status == STATUS_NOT_APPLICABLE
    assert verdict.severity == CLEAR
    assert verdict.reason_codes == ()


def test_tool_scope_matches_a_namespaced_tool_name() -> None:
    binding = _binding(applies_to_tools=("session_send",))
    verdict = assess(
        binding,
        _event(
            labels={"x": "1"},
            arguments={"target_labels": {"x": "1"}},
            tool="mcp__omnigent__session_send",
        ),
    )
    assert verdict.status == STATUS_ASSESSED


def test_binding_rejects_an_unknown_severity_at_construction() -> None:
    with pytest.raises(ValueError):
        _binding(severity_by_outcome={"ALLOWED": "MOSTLY_FINE"})


def test_binding_rejects_unassessed_as_a_mapped_severity() -> None:
    with pytest.raises(ValueError):
        _binding(severity_by_outcome={"ALLOWED": UNASSESSED})


# ── Folding a batch of verdicts ──────────────────────────────────────


def _verdict(kernel: str, severity: str, codes: tuple[str, ...] = ()) -> KernelVerdict:
    return assess(
        KernelBinding(
            name=kernel,
            kernel=lambda: _Decision("X", codes),
            inputs={},
            severity_by_outcome={"X": severity},
        ),
        _event(),
    )


def test_fold_takes_the_most_severe_verdict() -> None:
    folded = fold([_verdict("a", NOTICE), _verdict("b", CRITICAL), _verdict("c", CLEAR)])
    assert isinstance(folded, FoldedAssessment)
    assert folded.severity == CRITICAL


def test_fold_of_nothing_is_clear() -> None:
    folded = fold([])
    assert folded.severity == CLEAR
    assert folded.unassessed == ()
    assert folded.reason_codes == ()


def test_fold_keeps_unassessed_out_of_the_maximum_but_reports_it() -> None:
    unprojectable = assess(_binding(), _event(labels={"x": "1"}))
    folded = fold([_verdict("a", NOTICE), unprojectable])
    assert folded.severity == NOTICE
    assert folded.unassessed == ("council_roster",)


def test_fold_qualifies_reason_codes_by_kernel_in_declaration_order() -> None:
    folded = fold(
        [
            _verdict("second", ELEVATED, ("B_ONE", "B_TWO")),
            _verdict("first", NOTICE, ("A_ONE",)),
        ]
    )
    assert folded.reason_codes == ("second:B_ONE", "second:B_TWO", "first:A_ONE")


def test_fold_deduplicates_repeated_codes_stably() -> None:
    folded = fold([_verdict("a", NOTICE, ("SAME", "SAME"))])
    assert folded.reason_codes == ("a:SAME",)


# ── The gate: assessment is not the decision ─────────────────────────


def test_gate_allows_below_the_ask_threshold() -> None:
    profile = GateProfile()
    assert profile.action_for(fold([_verdict("a", NOTICE)])) == ACTION_ALLOW


def test_gate_asks_at_the_threshold_and_denies_above_it() -> None:
    profile = GateProfile(ask_at=ELEVATED, deny_at=CRITICAL)
    assert profile.action_for(fold([_verdict("a", ELEVATED)])) == ACTION_ASK
    assert profile.action_for(fold([_verdict("a", CRITICAL)])) == ACTION_DENY


def test_gate_thresholds_can_be_disabled() -> None:
    profile = GateProfile(ask_at=None, deny_at=None)
    assert profile.action_for(fold([_verdict("a", CRITICAL)])) == ACTION_ALLOW


def test_gate_decides_the_unassessed_case_explicitly() -> None:
    unprojectable = fold([assess(_binding(), _event(labels={"x": "1"}))])
    assert GateProfile().action_for(unprojectable) == ACTION_ALLOW
    assert GateProfile(unassessed_action=ACTION_ASK).action_for(unprojectable) == ACTION_ASK


def test_gate_takes_the_strictest_of_severity_and_unassessed() -> None:
    verdicts = [assess(_binding(), _event(labels={"x": "1"})), _verdict("a", ELEVATED)]
    profile = GateProfile(ask_at=ELEVATED, deny_at=CRITICAL, unassessed_action=ACTION_DENY)
    assert profile.action_for(fold(verdicts)) == ACTION_DENY


def test_report_only_never_changes_the_verdict_but_keeps_the_assessment() -> None:
    """Dry-run: see what would be blocked before blocking anything."""
    folded = fold([_verdict("a", CRITICAL, ("BAD",))])
    profile = GateProfile(report_only=True)
    assert profile.action_for(folded) == ACTION_ALLOW
    assert folded.severity == CRITICAL
    assert folded.reason_codes == ("a:BAD",)


def test_gate_rejects_a_non_comparable_threshold() -> None:
    with pytest.raises(ValueError):
        GateProfile(ask_at=UNASSESSED)
    with pytest.raises(ValueError):
        GateProfile(deny_at=UNASSESSED)


def test_gate_rejects_an_unknown_unassessed_action() -> None:
    with pytest.raises(ValueError):
        GateProfile(unassessed_action="MAYBE")  # type: ignore[bad-argument-type]


def test_deny_threshold_below_ask_threshold_is_rejected() -> None:
    with pytest.raises(ValueError):
        GateProfile(ask_at=CRITICAL, deny_at=NOTICE)


# ── Constants: inputs a kernel needs that no event carries ───────────


def test_constants_are_passed_alongside_projected_inputs() -> None:
    """A tunable threshold belongs in the declaration, not in a default."""
    seen: dict[str, object] = {}

    def _tunable(caller_labels: object, target_labels: object, threshold: int) -> _Decision:
        seen["threshold"] = threshold
        return _Decision("ALLOWED")

    verdict = assess(
        _binding(kernel=_tunable, constants={"threshold": 5}),
        _event(labels={"x": "1"}, arguments={"target_labels": {"x": "1"}}),
    )
    assert verdict.status == STATUS_ASSESSED
    assert seen == {"threshold": 5}


def test_a_constant_may_not_shadow_a_projected_input() -> None:
    with pytest.raises(ValueError):
        _binding(constants={"caller_labels": {}})


def test_a_kernel_may_be_driven_by_constants_alone() -> None:
    def _fixed(threshold: int) -> _Decision:
        return _Decision("DENIED" if threshold else "ALLOWED", ("LOW_THRESHOLD",))

    verdict = assess(
        KernelBinding(
            name="fixed",
            kernel=_fixed,
            constants={"threshold": 1},
            severity_by_outcome={"ALLOWED": CLEAR, "DENIED": NOTICE},
        ),
        _event(),
    )
    assert verdict.severity == NOTICE
    assert verdict.reason_codes == ("LOW_THRESHOLD",)
