"""Re-read the evidence at close, so a success is true when it is recorded.

The measurement
---------------

On the live store, 94 tasks had succeeded and 19 of them rested on a
platform observation: 20.2%. The remaining 75 closed on the agent's own
word. Two things produce that number, and only one of them is a design
choice:

- ``judge`` and ``manual`` criteria are agent-reported and human-attested
  by construction. That is honest and stays.
- A ``command`` or ``artifact`` criterion *is* observed when it is
  checked — and then the task closes in a separate call, minutes later,
  with nothing re-read. Between the passing check and the close the
  agent can edit, delete or regenerate the very artifact the success
  rests on, and the record keeps the old digest.

What this does
--------------

At ``task_close(succeeded)`` the runner re-reads what the passing check
observed and compares digests:

- an ``artifact`` criterion's file;
- the ``artifacts`` a passing ``command`` check bound (the deliverables,
  already hashed at check time — the command itself is not re-run, since
  re-running a deploy or a migration to confirm it once passed would be
  worse than the doubt).

A match appends a second ``platform_observed`` check, so the success
rests on an observation made at the moment it was claimed. A mismatch, a
vanished file or an unreadable one refuses the close and says what
changed: the work may be fine, but *this* success is no longer the one
that was checked, and it has to be re-checked rather than recorded.

Fail-soft by construction: no workspace, no recorded digests, or a
criterion of another kind all return ``None`` and the close proceeds
exactly as before. This raises the verified share; it does not invent a
new way for honest work to fail.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx

from omnigent.orchestration.task_acceptance import (
    ACCEPTANCE_ARTIFACT,
    ACCEPTANCE_COMMAND,
    CHECK_FAILED,
    CHECK_PASSED,
    PROVENANCE_PLATFORM_OBSERVED,
    SUCCEEDED,
)
from omnigent.runner.artifact_observation import observe_file

#: The most files re-read at close. A delivery with more than this has
#: other problems; the bound keeps a close from turning into a scan.
MAX_REVERIFIED_FILES = 64


class CloseRefused(Exception):
    """The evidence moved after it was checked; the close is refused."""

    def __init__(self, detail: dict[str, Any]) -> None:
        super().__init__(detail.get("reason", "evidence changed since the passing check"))
        self.detail = detail


def _expected_files(task: Mapping[str, Any], check: Mapping[str, Any]) -> list[dict[str, Any]]:
    """What the passing check observed, as ``[{path, sha256, size_bytes?}]``.

    :param task: The task row.
    :param check: The passing check on the closing attempt.
    :returns: The files to re-read; empty when there is nothing to compare.
    """
    acceptance = task.get("acceptance") if isinstance(task.get("acceptance"), Mapping) else {}
    kind = acceptance.get("kind")
    detail = check.get("detail") if isinstance(check.get("detail"), Mapping) else {}
    if kind == ACCEPTANCE_ARTIFACT:
        path, digest = detail.get("path"), detail.get("sha256")
        if isinstance(path, str) and isinstance(digest, str):
            return [{"path": path, "sha256": digest, "size_bytes": detail.get("size_bytes")}]
        return []
    if kind == ACCEPTANCE_COMMAND:
        artifacts = detail.get("artifacts")
        if isinstance(artifacts, list):
            return [
                item
                for item in artifacts[:MAX_REVERIFIED_FILES]
                if isinstance(item, Mapping)
                and isinstance(item.get("path"), str)
                and isinstance(item.get("sha256"), str)
            ]
    return []


def _compare(expected: list[dict[str, Any]], workspace: Path) -> dict[str, Any]:
    """Re-read each file and report what changed.

    :param expected: Files and the digests the check recorded.
    :param workspace: Base for relative paths.
    :returns: A detail mapping with ``files`` and, when something moved,
        a ``reason``.
    """
    observed: list[dict[str, Any]] = []
    changed: list[str] = []
    for item in expected:
        raw_path = str(item["path"])
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            candidate = workspace / candidate
        record: dict[str, Any] = {"path": raw_path, "expected_sha256": item["sha256"]}
        if not candidate.is_file():
            record["exists"] = False
            changed.append(f"{raw_path} no longer exists")
        else:
            try:
                size, digest = observe_file(candidate)
            except OSError as exc:
                record["error"] = str(exc)
                changed.append(f"{raw_path} is unreadable: {exc}")
            else:
                record.update(exists=True, size_bytes=size, sha256=digest)
                if digest != item["sha256"]:
                    changed.append(f"{raw_path} changed after the passing check")
        observed.append(record)
    detail: dict[str, Any] = {"files": observed, "reverified": len(observed)}
    if changed:
        detail["reason"] = "; ".join(changed[:5])
    return detail


async def reverify_before_close(
    task_id: str,
    args: Mapping[str, Any],
    *,
    server_client: httpx.AsyncClient,
    workspace: Path | None,
) -> dict[str, Any] | None:
    """Re-read the closing evidence and record what was seen.

    :param task_id: The task being closed.
    :param args: The ``task_close`` arguments.
    :param server_client: HTTP client bound to the Omnigent server.
    :param workspace: The session's workspace, for relative paths.
    :returns: The recorded check, or ``None`` when there was nothing to
        re-read (another kind, no digests, no workspace).
    :raises CloseRefused: When the evidence moved since the passing check.
    """
    if args.get("state") != SUCCEEDED or workspace is None:
        return None
    try:
        loaded = await server_client.get(f"/v1/tasks/{task_id}", timeout=30.0)
        if loaded.status_code >= 400:
            return None
        task = loaded.json()
        listed = await server_client.get(f"/v1/tasks/{task_id}/acceptance-checks", timeout=30.0)
        checks = listed.json().get("data") if listed.status_code < 400 else None
    except Exception:  # noqa: BLE001 — an unreadable store must not block a close
        return None
    if not isinstance(task, Mapping) or not isinstance(checks, list):
        return None
    attempts = task.get("attempts")
    passing = next(
        (
            check
            for check in reversed(checks)
            if isinstance(check, Mapping)
            and check.get("outcome") == CHECK_PASSED
            and check.get("attempt") == attempts
        ),
        None,
    )
    if passing is None:
        return None
    expected = _expected_files(task, passing)
    if not expected:
        return None

    detail = _compare(expected, workspace)
    detail["reverification_of_check"] = passing.get("id")
    moved = "reason" in detail
    payload = {
        "outcome": CHECK_FAILED if moved else CHECK_PASSED,
        "provenance": PROVENANCE_PLATFORM_OBSERVED,
        "detail": detail,
    }
    recorded = await server_client.post(
        f"/v1/tasks/{task_id}/acceptance-checks", json=payload, timeout=30.0
    )
    if moved:
        raise CloseRefused(detail)
    return dict(recorded.json()) if recorded.status_code < 400 else None


async def close_task(
    args: Mapping[str, Any],
    *,
    server_client: httpx.AsyncClient,
    workspace: Path | None,
) -> str:
    """Perform ``task_close``: re-read the evidence, then close.

    The whole builtin lives here rather than in the runner's dispatch
    table, so the hot dispatch file carries one call instead of the
    lifecycle.

    :param args: The tool arguments (``task_id``, ``state``, ``reason``).
    :param server_client: HTTP client bound to the Omnigent server.
    :param workspace: The session's workspace, for relative artifact paths.
    :returns: JSON: the closed task, plus ``reverified`` when the closing
        evidence was re-read, or the refusal when it had moved.
    """
    task_id = args.get("task_id")
    if not task_id:
        return "Error: task_close requires task_id"
    try:
        reverified = await reverify_before_close(
            str(task_id), args, server_client=server_client, workspace=workspace
        )
    except CloseRefused as refused:
        return refusal_response(str(task_id), refused)
    closed = await server_client.post(
        f"/v1/tasks/{task_id}/transitions",
        json={"target_state": args.get("state"), "terminal_reason": args.get("reason")},
        timeout=30.0,
    )
    if closed.status_code >= 400:
        return f"Error: task_close returned {closed.status_code}: {closed.text[:500]}"
    result = dict(closed.json())
    if reverified is not None:
        result["reverified"] = reverified
    return json.dumps(result)


def refusal_response(task_id: str, error: CloseRefused) -> str:
    """Render the refusal the agent sees.

    :param task_id: The task that stayed open.
    :param error: The refusal.
    :returns: A JSON string naming what moved and what to do.
    """
    return json.dumps(
        {
            "error": "closing_evidence_changed",
            "task_id": task_id,
            "detail": error.detail,
            "message": (
                "The evidence this success rests on is not what the passing check "
                f"observed: {error.detail.get('reason')}. The task is still open. "
                "Run task_check again so the record matches what exists now."
            ),
        }
    )


__all__ = [
    "MAX_REVERIFIED_FILES",
    "CloseRefused",
    "close_task",
    "refusal_response",
    "reverify_before_close",
]
