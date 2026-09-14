"""Tests for the governance-kernel attachment policy."""

from __future__ import annotations

from typing import Any, cast

import pytest

from omnigent.policies.builtins.governance_kernels import (
    DEFAULT_GOVERNANCE_STATE_KEY,
    governance_kernels_policy,
)
from omnigent.policies.function import FunctionPolicy, resolve_function_policy
from omnigent.policies.registry import load_registry, validate_factory_params
from omnigent.policies.schema import PolicyEvent
from omnigent.policies.types import EvaluationContext
from omnigent.spec.types import FunctionPolicySpec, FunctionRef, Phase, PolicyAction

# The real kernel this slice attaches, used verbatim: the point of the
# tests below is that the runtime reaches *it*, not a stand-in.
_ROSTER = "omnigent.orchestration.council_roster.evaluate_peer_membership"

_SEAT = {
    "omnigent.council.seat": "true",
    "omnigent.council.id": "council-1",
    "omnigent.council.stage": "debate",
}
_CHAIR = {**_SEAT, "omnigent.council.chair": "true"}


def _roster_kernel(**overrides: Any) -> dict[str, Any]:  # type: ignore[explicit-any]
    entry: dict[str, Any] = {  # type: ignore[explicit-any]
        "name": "council_roster",
        "path": _ROSTER,
        "inputs": {
            "caller_labels": "context.labels",
            "target_labels": "data.arguments.target_labels",
        },
        "severity_by_outcome": {"ALLOWED": "CLEAR", "DENIED": "ELEVATED"},
        "applies_to_tools": ["sys_session_send"],
    }
    entry.update(overrides)
    return entry


def _send_event(
    caller_labels: dict[str, str] | None = None,
    target_labels: dict[str, str] | None = None,
    tool: str = "sys_session_send",
) -> PolicyEvent:
    arguments: dict[str, Any] = {"session_id": "s-2"}  # type: ignore[explicit-any]
    if target_labels is not None:
        arguments["target_labels"] = target_labels
    return cast(
        PolicyEvent,
        {
            "type": "tool_call",
            "target": tool,
            "data": {"name": tool, "arguments": arguments},
            "context": {"actor": {}, "usage": {}, "labels": caller_labels or {}},
            "session_state": {},
        },
    )


def _recorded(response: dict[str, Any]) -> dict[str, Any]:  # type: ignore[explicit-any]
    updates = response.get("state_updates") or []
    assert len(updates) == 1, response
    update = updates[0]
    assert update["key"] == DEFAULT_GOVERNANCE_STATE_KEY
    assert update["action"] == "set"
    return cast("dict[str, Any]", update["value"])


# ── Factory validation: a bad declaration fails loud at build ────────


def test_factory_requires_at_least_one_kernel() -> None:
    with pytest.raises(ValueError):
        governance_kernels_policy(kernels=[])


def test_factory_rejects_an_unresolvable_path() -> None:
    with pytest.raises(ValueError):
        governance_kernels_policy(kernels=[_roster_kernel(path="omnigent.orchestration.nope")])


def test_factory_rejects_a_duplicate_kernel_name() -> None:
    with pytest.raises(ValueError):
        governance_kernels_policy(kernels=[_roster_kernel(), _roster_kernel()])


def test_factory_rejects_an_unknown_key() -> None:
    """A typo in a declaration must not silently disable a gate."""
    with pytest.raises(ValueError):
        governance_kernels_policy(kernels=[_roster_kernel(sevrity_by_outcome={})])


def test_factory_rejects_an_unknown_severity() -> None:
    with pytest.raises(ValueError):
        governance_kernels_policy(
            kernels=[_roster_kernel(severity_by_outcome={"ALLOWED": "FINE"})]
        )


def test_factory_rejects_a_non_callable_target() -> None:
    with pytest.raises(ValueError):
        governance_kernels_policy(
            kernels=[_roster_kernel(path="omnigent.orchestration.council_roster.ALLOWED")]
        )


# ── The kernel is actually reached ───────────────────────────────────


def test_a_legal_peer_send_is_clear() -> None:
    policy = governance_kernels_policy(kernels=[_roster_kernel()], report_only=False)
    response = policy(_send_event(caller_labels=_SEAT, target_labels=_SEAT))
    assert response["result"] == "ALLOW"
    assert _recorded(response)["severity"] == "CLEAR"


def test_the_real_kernel_reason_codes_reach_the_verdict() -> None:
    """The chair is not a legal peer endpoint — a rule only the kernel knows."""
    policy = governance_kernels_policy(kernels=[_roster_kernel()], report_only=False)
    response = policy(_send_event(caller_labels=_CHAIR, target_labels=_SEAT))
    assert response["result"] == "ASK"
    recorded = _recorded(response)
    assert recorded["severity"] == "ELEVATED"
    assert "council_roster:CHAIR_PEER_FORBIDDEN" in recorded["reason_codes"]
    assert "CHAIR_PEER_FORBIDDEN" in str(response.get("reason", ""))


def test_a_cross_council_send_is_gated() -> None:
    policy = governance_kernels_policy(kernels=[_roster_kernel()], report_only=False)
    other = {**_SEAT, "omnigent.council.id": "council-2"}
    response = policy(_send_event(caller_labels=_SEAT, target_labels=other))
    assert response["result"] == "ASK"
    assert "council_roster:COUNCIL_ID_MISMATCH" in _recorded(response)["reason_codes"]


def test_deny_threshold_escalates_the_same_finding() -> None:
    policy = governance_kernels_policy(
        kernels=[_roster_kernel(severity_by_outcome={"ALLOWED": "CLEAR", "DENIED": "CRITICAL"})],
        report_only=False,
    )
    response = policy(_send_event(caller_labels=_CHAIR, target_labels=_SEAT))
    assert response["result"] == "DENY"


# ── The orphan case is visible instead of absent ─────────────────────


def test_a_missing_input_is_recorded_and_allowed_by_default() -> None:
    policy = governance_kernels_policy(kernels=[_roster_kernel()], report_only=False)
    response = policy(_send_event(caller_labels=_SEAT))
    assert response["result"] == "ALLOW"
    recorded = _recorded(response)
    assert recorded["unassessed"] == ["council_roster"]
    assert recorded["missing_inputs"] == {"council_roster": ["target_labels"]}


def test_a_missing_input_can_be_made_to_ask() -> None:
    policy = governance_kernels_policy(
        kernels=[_roster_kernel()], unassessed_action="ASK", report_only=False
    )
    response = policy(_send_event(caller_labels=_SEAT))
    assert response["result"] == "ASK"


# ── Scope and dry-run ────────────────────────────────────────────────


def test_an_out_of_scope_tool_is_untouched() -> None:
    policy = governance_kernels_policy(kernels=[_roster_kernel()], report_only=False)
    response = policy(_send_event(caller_labels=_CHAIR, target_labels=_SEAT, tool="bash"))
    assert response["result"] == "ALLOW"
    assert _recorded(response)["severity"] == "CLEAR"


def test_a_non_tool_call_event_abstains_without_recording() -> None:
    policy = governance_kernels_policy(kernels=[_roster_kernel()], report_only=False)
    response = policy(
        cast(
            PolicyEvent,
            {
                "type": "request",
                "target": None,
                "data": {"user_content": "hello"},
                "context": {"actor": {}, "usage": {}},
                "session_state": {},
            },
        )
    )
    assert response == {"result": "ALLOW"}


def test_report_only_is_the_default_and_records_what_it_would_have_done() -> None:
    policy = governance_kernels_policy(kernels=[_roster_kernel()])
    response = policy(_send_event(caller_labels=_CHAIR, target_labels=_SEAT))
    assert response["result"] == "ALLOW"
    recorded = _recorded(response)
    assert recorded["report_only"] is True
    assert recorded["action"] == "ALLOW"
    assert recorded["assessed_action"] == "ASK"
    assert "council_roster:CHAIR_PEER_FORBIDDEN" in recorded["reason_codes"]


# ── The policy is discoverable ───────────────────────────────────────


def test_the_policy_is_in_the_builtin_registry() -> None:
    from omnigent.policies.registry import get_params_schema, load_registry

    load_registry()
    handler = "omnigent.policies.builtins.governance_kernels.governance_kernels_policy"
    schema = get_params_schema(handler)
    assert schema is not None
    assert "kernels" in cast("dict[str, Any]", schema["properties"])


# ── The declaration resolves through the platform's own spec path ────

_HANDLER = "omnigent.policies.builtins.governance_kernels.governance_kernels_policy"


def _tool_ctx(
    caller_labels: dict[str, str],
    target_labels: dict[str, str] | None,
    tool: str = "sys_session_send",
) -> EvaluationContext:
    """
    Build a TOOL_CALL context the way the engine fills one in.

    :param caller_labels: The sending session's reserved labels, which the
        engine injects as ``ctx.labels``.
    :param target_labels: The peer's labels, carried in the tool arguments;
        ``None`` omits them (the unwired case).
    :param tool: Tool name for both ``content.name`` and ``tool_name``.
    :returns: A ready-to-evaluate TOOL_CALL context.
    """
    arguments: dict[str, Any] = {"session_id": "s-2"}  # type: ignore[explicit-any]
    if target_labels is not None:
        arguments["target_labels"] = target_labels
    return EvaluationContext(
        phase=Phase.TOOL_CALL,
        content={"name": tool, "arguments": arguments},
        tool_name=tool,
        labels=dict(caller_labels),
    )


@pytest.mark.asyncio
async def test_the_declaration_gates_through_the_spec_path() -> None:
    """The engine boundary, not just the callable: spec -> resolve -> verdict."""
    spec = FunctionPolicySpec(
        name="council_membership",
        on=[Phase.TOOL_CALL],
        function=FunctionRef(
            path=_HANDLER,
            arguments={"kernels": [_roster_kernel()], "report_only": False},
        ),
    )
    policy: FunctionPolicy = resolve_function_policy(spec)
    result = await policy.evaluate(_tool_ctx(_CHAIR, _SEAT), {})
    assert result.action == PolicyAction.ASK
    assert "CHAIR_PEER_FORBIDDEN" in (result.reason or "")


@pytest.mark.asyncio
async def test_the_unwired_case_allows_through_the_spec_path() -> None:
    """Attaching the kernel changes no verdict until its inputs arrive."""
    spec = FunctionPolicySpec(
        name="council_membership",
        on=[Phase.TOOL_CALL],
        function=FunctionRef(
            path=_HANDLER,
            arguments={"kernels": [_roster_kernel()], "report_only": False},
        ),
    )
    policy: FunctionPolicy = resolve_function_policy(spec)
    result = await policy.evaluate(_tool_ctx(_CHAIR, None), {})
    assert result.action == PolicyAction.ALLOW


def test_the_declaration_passes_registry_parameter_validation() -> None:
    load_registry()
    error = validate_factory_params(
        _HANDLER, {"kernels": [_roster_kernel()], "report_only": False}
    )
    assert error is None


def test_registry_validation_rejects_a_declaration_without_kernels() -> None:
    load_registry()
    assert validate_factory_params(_HANDLER, {"report_only": False}) is not None
