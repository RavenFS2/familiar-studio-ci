"""Built-in *turn trail* recorder — the marks a progress kernel reads.

The platform watches what the agent does with its hands
(``safety.detect_loop`` counts identical tool calls and escalates a run
of identical failures) but nothing watches the opposite failure: an agent
that stops calling tools and keeps talking. No policy looks at the
``response`` phase at all, so "talked, never acted" is only ever noticed
afterwards, by reading transcripts.

This policy records one mark per phase into ``session_state`` — the user
spoke, the agent acted, the agent only talked. It renders no verdict of
its own; the judging is done by
:func:`omnigent.orchestration.turn_progress.evaluate_turn_progress`,
attached through the ordinary governance gate. Recording and judging are
separate declarations on purpose: the recorder must run on phases the
gate does not judge, and a recorder that could deny would be a gate
nobody declared.

Declaring both::

    guardrails:
      policies:
        turn_trail:
          type: function
          on: [request, tool_call, response]
          function:
            path: omnigent.policies.builtins.turn_trail.turn_trail_policy

        turn_progress:
          type: function
          on: [response]
          function:
            path: omnigent.policies.builtins.governance_kernels.governance_kernels_policy
            arguments:
              report_only: true
              event_types: [response]
              kernels:
                - name: turn_progress
                  path: omnigent.orchestration.turn_progress.evaluate_turn_progress
                  inputs: {trail: session_state.turn_trail}
                  constants: {monologue_threshold: 3}
                  severity_by_outcome:
                    PROGRESSING: CLEAR
                    MONOLOGUE: ELEVATED
                    MALFORMED_INPUT: CRITICAL
"""

from __future__ import annotations

from typing import Any

from omnigent.orchestration.turn_progress import (
    DEFAULT_TRAIL_LIMIT,
    MARK_ACTION,
    MARK_REQUEST,
    MARK_RESPONSE,
    record_mark,
)
from omnigent.policies.schema import PolicyEvent, PolicyResponse, StateUpdateEntry

# ── Constants ─────────────────────────────────────────────────────────────────

#: Default ``session_state`` key holding the trail. Public: the gate's
#: declaration points at it, and a reader may inspect it.
DEFAULT_TURN_TRAIL_STATE_KEY = "turn_trail"

#: Event type → the mark it records. Phases outside this map are left alone.
_MARK_BY_EVENT: dict[str, str] = {
    "request": MARK_REQUEST,
    "tool_call": MARK_ACTION,
    "response": MARK_RESPONSE,
}

_ALLOW: PolicyResponse = {"result": "ALLOW"}


def turn_trail_policy(
    *,
    state_key: str = DEFAULT_TURN_TRAIL_STATE_KEY,
    trail_limit: int = DEFAULT_TRAIL_LIMIT,
) -> Any:  # type: ignore[explicit-any]
    """
    Build the evaluator that records one mark per phase.

    :param state_key: ``session_state`` key holding the trail.
    :param trail_limit: Maximum marks kept; the oldest are dropped.
    :returns: The policy evaluator callable, which always allows.
    :raises ValueError: On an empty key or a limit below one, so a broken
        declaration is reported when the spec loads.
    """
    if not state_key:
        raise ValueError("turn_trail_policy needs a non-empty state_key")
    if trail_limit < 1:
        raise ValueError(f"turn_trail_policy trail_limit must be at least 1, got {trail_limit}")

    def _evaluate(event: PolicyEvent) -> PolicyResponse:
        event_type = event.get("type")
        mark = _MARK_BY_EVENT.get(event_type) if isinstance(event_type, str) else None
        if mark is None:
            return _ALLOW
        state = event.get("session_state") or {}
        trail = record_mark(state.get(state_key), mark, limit=trail_limit)
        update: StateUpdateEntry = {
            "key": state_key,
            "action": "set",
            "value": list(trail),
        }
        return {"result": "ALLOW", "state_updates": [update]}

    return _evaluate


# ── Registry ──────────────────────────────────────────────────────────────────

POLICY_REGISTRY = [
    {
        "handler": "omnigent.policies.builtins.turn_trail.turn_trail_policy",
        "kind": "factory",
        "name": "Turn Trail Recorder",
        "description": (
            "Records one mark per phase (user spoke / agent acted / agent only talked) "
            "so a progress kernel can tell work from narration. Never denies."
        ),
        "params_schema": {
            "type": "object",
            "properties": {
                "state_key": {
                    "type": "string",
                    "description": "session_state key holding the trail.",
                    "default": DEFAULT_TURN_TRAIL_STATE_KEY,
                },
                "trail_limit": {
                    "type": "integer",
                    "description": "Maximum marks kept; the oldest are dropped.",
                    "default": DEFAULT_TRAIL_LIMIT,
                },
            },
        },
    },
]
