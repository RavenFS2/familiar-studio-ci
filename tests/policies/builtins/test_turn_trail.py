"""Tests for the turn-trail recorder and its evaluation through the gate."""

from __future__ import annotations

from typing import Any, cast

import pytest

from omnigent.orchestration.turn_progress import (
    MARK_ACTION,
    MARK_REQUEST,
    MARK_RESPONSE,
)
from omnigent.policies.builtins.governance_kernels import governance_kernels_policy
from omnigent.policies.builtins.turn_trail import (
    DEFAULT_TURN_TRAIL_STATE_KEY,
    turn_trail_policy,
)
from omnigent.policies.schema import PolicyEvent

_PROGRESS = "omnigent.orchestration.turn_progress.evaluate_turn_progress"


def _event(kind: str, session_state: dict[str, Any] | None = None) -> PolicyEvent:  # type: ignore[explicit-any]
    """
    Build a policy event of the given type with the given session state.

    :param kind: Event type, e.g. ``"response"``.
    :param session_state: Persisted state to expose, e.g. a recorded trail.
    :returns: The event dict.
    """
    data: dict[str, Any] | str  # type: ignore[explicit-any]
    if kind == "tool_call":
        data = {"name": "bash", "arguments": {}}
    elif kind == "request":
        data = {"user_content": "do the thing"}
    else:
        data = "I will now consider the approach."
    return cast(
        PolicyEvent,
        {
            "type": kind,
            "target": "bash" if kind == "tool_call" else None,
            "data": data,
            "context": {"actor": {}, "usage": {}, "labels": {}},
            "session_state": session_state or {},
        },
    )


def _trail(response: dict[str, Any]) -> list[str]:  # type: ignore[explicit-any]
    updates = response.get("state_updates") or []
    assert len(updates) == 1, response
    assert updates[0]["key"] == DEFAULT_TURN_TRAIL_STATE_KEY
    return cast("list[str]", updates[0]["value"])


# ── Recording ────────────────────────────────────────────────────────


def test_each_phase_records_its_own_mark() -> None:
    policy = turn_trail_policy()
    assert _trail(policy(_event("request"))) == [MARK_REQUEST]
    assert _trail(policy(_event("tool_call"))) == [MARK_ACTION]
    assert _trail(policy(_event("response"))) == [MARK_RESPONSE]


def test_the_trail_grows_across_calls() -> None:
    policy = turn_trail_policy()
    state: dict[str, Any] = {}  # type: ignore[explicit-any]
    for kind in ("request", "response", "tool_call"):
        state[DEFAULT_TURN_TRAIL_STATE_KEY] = _trail(policy(_event(kind, state)))
    assert state[DEFAULT_TURN_TRAIL_STATE_KEY] == [MARK_REQUEST, MARK_RESPONSE, MARK_ACTION]


def test_the_trail_stays_bounded() -> None:
    policy = turn_trail_policy(trail_limit=2)
    state: dict[str, Any] = {}  # type: ignore[explicit-any]
    for _ in range(4):
        state[DEFAULT_TURN_TRAIL_STATE_KEY] = _trail(policy(_event("response", state)))
    assert state[DEFAULT_TURN_TRAIL_STATE_KEY] == [MARK_RESPONSE, MARK_RESPONSE]


def test_an_unwatched_phase_is_untouched() -> None:
    policy = turn_trail_policy()
    assert policy(_event("llm_request")) == {"result": "ALLOW"}


def test_recording_survives_a_corrupt_trail() -> None:
    """State can hold anything; the recorder must never take the turn down."""
    policy = turn_trail_policy()
    response = policy(_event("response", {DEFAULT_TURN_TRAIL_STATE_KEY: "garbage"}))
    assert response["result"] == "ALLOW"
    assert _trail(response) == [MARK_RESPONSE]


def test_the_recorder_never_denies() -> None:
    policy = turn_trail_policy()
    for kind in ("request", "tool_call", "response", "tool_result"):
        assert policy(_event(kind))["result"] == "ALLOW"


# ── Factory validation ───────────────────────────────────────────────


def test_factory_rejects_a_limit_below_one() -> None:
    with pytest.raises(ValueError):
        turn_trail_policy(trail_limit=0)


def test_factory_rejects_an_empty_state_key() -> None:
    with pytest.raises(ValueError):
        turn_trail_policy(state_key="")


# ── The recorded trail drives the shared gate ────────────────────────


def _gate(threshold: int = 3) -> Any:  # type: ignore[explicit-any]
    """
    Build the governance gate bound to the turn-progress kernel.

    :param threshold: Messages without an action that make a monologue.
    :returns: The policy evaluator.
    """
    return governance_kernels_policy(
        kernels=[
            {
                "name": "turn_progress",
                "path": _PROGRESS,
                "inputs": {"trail": f"session_state.{DEFAULT_TURN_TRAIL_STATE_KEY}"},
                "constants": {"monologue_threshold": threshold},
                "severity_by_outcome": {
                    "PROGRESSING": "CLEAR",
                    "MONOLOGUE": "ELEVATED",
                    "MALFORMED_INPUT": "CRITICAL",
                },
            }
        ],
        event_types=["response"],
        report_only=False,
    )


def _record(kinds: list[str]) -> dict[str, Any]:  # type: ignore[explicit-any]
    """
    Run the recorder over a sequence of phases and return the state.

    :param kinds: Event types in order, e.g. ``["request", "response"]``.
    :returns: The session state after the last recording.
    """
    recorder = turn_trail_policy()
    state: dict[str, Any] = {}  # type: ignore[explicit-any]
    for kind in kinds:
        state[DEFAULT_TURN_TRAIL_STATE_KEY] = _trail(recorder(_event(kind, state)))
    return state


def test_three_messages_without_an_action_are_gated() -> None:
    state = _record(["request", "response", "response", "response"])
    response = _gate()(_event("response", state))
    assert response["result"] == "ASK"
    assert "turn_progress:MONOLOGUE_STREAK" in str(response["reason"])


def test_an_agent_that_acts_is_not_gated() -> None:
    state = _record(["request", "response", "response", "tool_call", "response"])
    assert _gate()(_event("response", state))["result"] == "ALLOW"


def test_a_new_user_message_clears_the_gate() -> None:
    state = _record(["response", "response", "response", "request", "response"])
    assert _gate()(_event("response", state))["result"] == "ALLOW"


def test_the_threshold_is_declared_not_hardcoded() -> None:
    state = _record(["request", "response", "response"])
    assert _gate(threshold=3)(_event("response", state))["result"] == "ALLOW"
    assert _gate(threshold=2)(_event("response", state))["result"] == "ASK"


def test_a_corrupt_trail_reaches_the_gate_as_critical() -> None:
    state = {DEFAULT_TURN_TRAIL_STATE_KEY: ["request", "pondering"]}
    response = _gate()(_event("response", state))
    assert response["result"] == "DENY"
    assert "turn_progress:MALFORMED_TRAIL" in str(response["reason"])


def test_no_recorded_trail_is_unassessed_not_clear() -> None:
    response = _gate()(_event("response"))
    assert response["result"] == "ALLOW"
    updates = response.get("state_updates") or []
    assert updates[0]["value"]["unassessed"] == ["turn_progress"]
    assert updates[0]["value"]["missing_inputs"] == {"turn_progress": ["trail"]}


def test_the_recorder_is_in_the_builtin_registry() -> None:
    from omnigent.policies.registry import get_params_schema, load_registry

    load_registry()
    schema = get_params_schema("omnigent.policies.builtins.turn_trail.turn_trail_policy")
    assert schema is not None
    assert "trail_limit" in cast("dict[str, Any]", schema["properties"])
