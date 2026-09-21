"""Consume recovery candidates by observing artifacts, never replaying work."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
from filelock import FileLock, Timeout

from omnigent.runner.acceptance_execution import run_task_check


async def recover_task(
    args: dict[str, Any],
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    workspace: Path | None,
) -> str:
    """Serialize recovery; server transitions and runner binding fence writes.

    A lost response leaves work for attention, not blind replay. Repeated calls
    on closed tasks return their state without rerunning checks.
    """

    def attention(reason: str) -> str:
        return json.dumps({"status": "attention_required", "reason": reason})

    task_id = args.get("task_id")
    if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", task_id):
        return attention("invalid_task_id")
    if workspace is None:
        return attention("workspace_required")
    lock_dir = workspace / ".omnigent" / "recovery"
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
        with FileLock(lock_dir / f"{task_id}.lock", timeout=0):
            loaded = await server_client.get(f"/v1/tasks/{task_id}", timeout=15)
            loaded.raise_for_status()
            task = loaded.json()
            if task.get("conversation_id") != conversation_id:
                return attention("resume_in_original_session")
            if task.get("state") in {"succeeded", "failed", "abandoned"}:
                return json.dumps({"status": "already_closed", "task": task})
            parent_id = task.get("parent_task_id")
            if parent_id:
                parent = await server_client.get(f"/v1/tasks/{parent_id}", timeout=15)
                parent.raise_for_status()
                if parent.json().get("state") != "running":
                    return attention("parent_task_recovery_required")
            queue = await server_client.get(
                "/v1/tasks/recovery",
                params={"task_id": task_id},
                timeout=15,
            )
            queue.raise_for_status()
            candidates = queue.json().get("data", [])
            candidate = next(
                (c for c in candidates if c.get("task", {}).get("id") == task_id),
                None,
            )
            if candidate is None or candidate.get("action") != "resume_check":
                reason = (
                    candidate.get("reason")
                    if candidate is not None
                    and candidate.get("action") == "attention_required"
                    and isinstance(candidate.get("reason"), str)
                    else "recovery_not_admitted"
                )
                return attention(reason)
            if task.get("acceptance", {}).get("kind") != "artifact":
                return attention("command_replay_requires_attention")
            result = await run_task_check(
                {"task_id": task_id},
                server_client=server_client,
                conversation_id=conversation_id,
                workspace=workspace,
                os_env_factory=lambda: None,
                recovery_only=True,
            )
            checked = json.loads(result)
            if (
                checked.get("outcome") != "passed"
                or checked.get("provenance") != "platform_observed"
            ):
                return attention("artifact_not_verified")
            closed = await server_client.post(
                f"/v1/tasks/{task_id}/transitions",
                json={
                    "target_state": "succeeded",
                    "terminal_reason": "recovered_by_artifact_observation",
                    "recovery": {
                        "expected_attempt": checked["attempt"],
                        "check_id": checked["id"],
                    },
                },
                timeout=15,
            )
            closed.raise_for_status()
            return json.dumps({"status": "recovered", "task": closed.json(), "check": checked})
    except Timeout:
        return attention("recovery_in_progress")
    except (httpx.HTTPError, OSError, ValueError, TypeError, AttributeError):
        return attention("recovery_unavailable_inspect_before_retry")
