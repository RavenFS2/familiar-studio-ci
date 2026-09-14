"""Resolve authoritative task checks, then bind mission closure to current bytes."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx

from omnigent.orchestration.task_evidence import verified_task_check
from omnigent.runner.acceptance_execution import observe_artifact

_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")


async def load_receipt_facts(
    receipts: object, client: httpx.AsyncClient
) -> dict[str, tuple[dict[str, Any], list[dict[str, Any]]]]:
    """Read facts from the server, never from model-supplied receipt contents."""
    if not isinstance(receipts, list) or not 1 <= len(receipts) <= 100:
        raise ValueError("mission_evidence_required")
    facts = {}
    for receipt in receipts:
        task_id = receipt.get("task_id") if isinstance(receipt, dict) else None
        if not isinstance(task_id, str) or not _ID.fullmatch(task_id):
            raise ValueError("invalid_receipt_task_id")
        if task_id in facts:
            continue
        task = await client.get(f"/v1/tasks/{task_id}", timeout=15)
        task.raise_for_status()
        checks = await client.get(f"/v1/tasks/{task_id}/acceptance-checks", timeout=15)
        checks.raise_for_status()
        body = task.json()
        rows = checks.json().get("data")
        if not isinstance(body, dict) or not isinstance(rows, list):
            raise ValueError("invalid_receipt_response")
        facts[task_id] = (body, rows)
    return facts


def verify_receipts(
    assertions: tuple[str, ...],
    receipts: object,
    facts: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] | None,
    *,
    workspace: Path,
    conversation_id: str | None,
) -> list[dict[str, Any]]:
    """Verify inside the mission update lock; retain IDs and content hashes."""
    if not facts or not conversation_id or not isinstance(receipts, list):
        raise ValueError("mission_evidence_required")
    verified = []
    seen = set()
    for receipt in receipts:
        if not isinstance(receipt, dict):
            raise ValueError("invalid_mission_receipt")
        assertion = receipt.get("assertion_id")
        if not isinstance(assertion, str) or assertion not in assertions or assertion in seen:
            raise ValueError("receipt_assertion_mismatch")
        seen.add(assertion)
        task_id = receipt.get("task_id")
        if not isinstance(task_id, str) or task_id not in facts:
            raise ValueError("mission_evidence_required")
        task, checks = facts[task_id]
        try:
            check = verified_task_check(
                task, checks, receipt, conversation_id=conversation_id, kind="artifact"
            )
        except ValueError as exc:
            raise ValueError("mission_receipt_not_verified") from exc
        acceptance = task.get("acceptance", {})
        if acceptance.get("kind") != "artifact":
            raise ValueError("mission_artifact_required")
        spec = acceptance.get("spec", {})
        raw_path = spec.get("path")
        digest = check.get("detail", {}).get("sha256")
        if (
            not isinstance(raw_path, str)
            or not raw_path
            or not isinstance(digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", digest) is None
        ):
            raise ValueError("mission_artifact_required")
        path = (workspace / raw_path).resolve()
        if not path.is_relative_to(workspace.resolve()):
            raise ValueError("mission_artifact_outside_workspace")
        observed = observe_artifact({**spec, "sha256": digest}, workspace=workspace)
        if observed.outcome != "passed":
            raise ValueError("mission_artifact_changed")
        verified.append(
            {
                "assertion_id": assertion,
                "task_id": task["id"],
                "check_id": check["id"],
                "attempt": check["attempt"],
                "path": raw_path,
                "sha256": digest,
            }
        )
    if seen != set(assertions):
        raise ValueError("mission_evidence_required")
    return verified
