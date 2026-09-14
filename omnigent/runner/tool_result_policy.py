"""Exactly-once TOOL_RESULT policy evaluation at runner delivery boundaries."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping

import httpx

from omnigent.runner.policy import RunnerToolPolicyGate
from omnigent.spec import AgentSpec

_logger = logging.getLogger(__name__)
_ALLOW = {"POLICY_ACTION_ALLOW", "POLICY_ACTION_UNSPECIFIED"}
_BLOCK = {"POLICY_ACTION_DENY", "POLICY_ACTION_ASK"}


def _arguments_object(arguments: Mapping[str, object] | str) -> dict[str, object]:
    if isinstance(arguments, Mapping):
        return dict(arguments)
    try:
        decoded = json.loads(arguments)
    except (TypeError, ValueError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _suppressed(reason: object = None) -> str:
    detail = reason if isinstance(reason, str) and reason else "TOOL_RESULT evaluation unavailable"
    return f"[Result suppressed by policy: {detail}]"


async def _server_result_policy(
    output: str,
    *,
    tool_name: str,
    arguments: Mapping[str, object] | str,
    call_id: str | None,
    conversation_id: str,
    server_client: httpx.AsyncClient,
) -> str:
    request_data: dict[str, object] = {
        "name": tool_name,
        "arguments": _arguments_object(arguments),
    }
    if call_id:
        request_data["call_id"] = call_id
    try:
        response = await server_client.post(
            f"/v1/sessions/{conversation_id}/policies/evaluate",
            json={
                "event": {
                    "type": "PHASE_TOOL_RESULT",
                    "data": {"result": output},
                    "request_data": request_data,
                }
            },
            timeout=30.0,
        )
        response.raise_for_status()
        verdict = response.json()
    except Exception as exc:  # noqa: BLE001 - every uncertain verdict fails closed
        _logger.warning(
            "TOOL_RESULT policy evaluation unavailable for tool=%s session=%s (%s)",
            tool_name,
            conversation_id,
            type(exc).__name__,
        )
        return _suppressed()
    if not isinstance(verdict, dict):
        return _suppressed()
    action = verdict.get("result")
    if action in _BLOCK:
        return _suppressed(verdict.get("reason"))
    if action not in _ALLOW:
        return _suppressed()
    transformed = verdict.get("data")
    if transformed is None:
        return output
    if isinstance(transformed, str):
        return transformed
    _logger.warning(
        "TOOL_RESULT policy returned non-string data for tool=%s session=%s",
        tool_name,
        conversation_id,
    )
    return _suppressed("invalid TOOL_RESULT replacement")


async def apply_tool_result_policy(
    output: str,
    tool_name: str,
    arguments: Mapping[str, object] | str,
    call_id: str | None,
    agent_spec: AgentSpec | None,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
    policy_owner: object | None = None,
) -> str:
    """Return the sole policy-approved result that may reach a harness or inbox."""
    if getattr(policy_owner, "tool_result_policy_enforced", False):
        return output
    if server_client is not None:
        if not conversation_id:
            return _suppressed("missing session identity for TOOL_RESULT evaluation")
        return await _server_result_policy(
            output,
            tool_name=tool_name,
            arguments=arguments,
            call_id=call_id,
            conversation_id=conversation_id,
            server_client=server_client,
        )
    if agent_spec is None:
        return output
    try:
        gate = RunnerToolPolicyGate.from_spec(agent_spec)
        return await gate.evaluate_tool_result(tool_name, output)
    except Exception as exc:  # noqa: BLE001 - never leak raw output on a broken gate
        _logger.warning(
            "direct TOOL_RESULT policy failed closed for tool=%s (%s)",
            tool_name,
            type(exc).__name__,
        )
        return _suppressed()


__all__ = ["apply_tool_result_policy"]
