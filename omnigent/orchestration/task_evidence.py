"""Shared trust predicate for task-backed mission and delivery evidence."""

from typing import Any


def verified_task_check(
    task: dict[str, Any],
    checks: list[dict[str, Any]],
    receipt: dict[str, Any],
    *,
    conversation_id: str,
    kind: str,
) -> dict[str, Any]:
    check = checks[-1] if checks else {}
    if (
        task.get("state") != "succeeded"
        or not task.get("id")
        or task.get("id") != receipt.get("task_id")
        or task.get("conversation_id") != conversation_id
        or not check.get("id")
        or check.get("id") != receipt.get("check_id")
        or check.get("task_id") != task["id"]
        or check.get("attempt") != task.get("attempts")
        or check.get("outcome") != "passed"
        or check.get("provenance") != "platform_observed"
        or check.get("kind") != kind
        or task.get("acceptance", {}).get("kind") != kind
    ):
        raise ValueError("task_receipt_not_verified")
    return check
