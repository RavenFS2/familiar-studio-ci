"""By-id child continuation with durable admission ownership."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx

from omnigent.runner.admission_client import reserve_dispatch_admission
from omnigent.session_lifecycle import is_session_closed

_logger = logging.getLogger(__name__)
_JsonObject = dict[str, Any]


async def send_to_existing_session(
    target_session_id: str,
    message: str,
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    publish_event: Callable[[str, _JsonObject], None] | None = None,
    created_by: str | None = None,
    before_send: Callable[[str], Awaitable[None]] | None = None,
    dispatch_args: _JsonObject | None = None,
    runner_workspace: Path | None = None,
    admission_provider_family: str | None = None,
    admission_provider_account: str | None = None,
    admission_provider_limit: int | None = None,
) -> str:
    """Post one admitted turn to an existing direct-child session."""
    from omnigent.runner import app as runner_app
    from omnigent.runner.tool_dispatch import (
        _effective_session_workspace,
        _parse_session_title,
        _post_child_message_event,
        _publish_child_launching_update,
        _reconcile_before_child_redispatch,
        _session_wrapper_label,
    )

    try:
        snap = await server_client.get(f"/v1/sessions/{target_session_id}", timeout=30.0)
    except Exception as exc:  # noqa: BLE001
        return f"Error: sys_session_send failed to look up session: {exc}"
    if snap.status_code == 404:
        return json.dumps({"error": "session_not_found", "conversation_id": target_session_id})
    if snap.status_code in (401, 403):
        return json.dumps({"error": "session_out_of_tree", "conversation_id": target_session_id})
    if snap.status_code != 200:
        return f"Error: sys_session_send lookup returned {snap.status_code}"
    snap_data = snap.json()
    if snap_data.get("parent_session_id") != conversation_id:
        return json.dumps(
            {
                "error": "session_out_of_tree",
                "conversation_id": target_session_id,
                "message": (
                    "target is not a direct child of the calling session; "
                    "sys_session_send by session_id is child-only."
                ),
            }
        )
    if is_session_closed(snap_data.get("labels"), snap_data.get("title")):
        return json.dumps(
            {
                "error": "session_closed",
                "conversation_id": target_session_id,
                "message": "target sub-agent session is closed; create a new session to continue.",
            }
        )
    parsed = _parse_session_title(snap_data.get("title"))
    agent_label = parsed.agent or "agent"
    existing_work = runner_app.get_subagent_work(target_session_id)
    if not await _reconcile_before_child_redispatch(target_session_id, server_client):
        return "Error: child cancellation reconciliation pending; retry this send after recovery"
    if existing_work is not None and existing_work.status in ("launching", "running", "waiting"):
        if runner_app.reconcile_orphaned_turn(target_session_id):
            existing_work = runner_app.get_subagent_work(target_session_id)
    if existing_work is not None and existing_work.status in ("launching", "running", "waiting"):
        return (
            f"Error: session {target_session_id!r} already has a launching or running turn; "
            "wait for completion before sending again"
        )
    if snap_data.get("busy") is True and not (
        existing_work is not None and existing_work.status == "failed"
    ):
        return (
            f"Error: session {target_session_id!r} is already running; "
            "wait for completion before sending again"
        )

    persisted_workspace = snap_data.get("workspace")
    effective_workspace = (
        persisted_workspace
        if isinstance(persisted_workspace, str) and persisted_workspace
        else _effective_session_workspace(target_session_id, runner_workspace)
    )
    admission, admission_error = await reserve_dispatch_admission(
        server_client,
        actor_session_id=conversation_id,
        seat_id=f"{conversation_id}:{snap_data.get('title') or target_session_id}",
        agent_name=agent_label,
        harness=None,
        args=dispatch_args or {},
        workspace=str(effective_workspace) if effective_workspace is not None else None,
        provider_family=admission_provider_family,
        provider_account=admission_provider_account,
        provider_limit=admission_provider_limit,
        logger=_logger,
    )
    if admission_error is not None:
        return admission_error
    assert admission is not None
    if before_send is not None:
        try:
            await before_send(target_session_id)
        except Exception:
            await admission.release("authority_bind_failed")
            raise
    bind_error = await admission.bind(target_session_id)
    if bind_error is not None:
        return bind_error

    runner_app.register_child_session(
        target_session_id,
        parent_session_id=conversation_id,
        title=snap_data.get("title") or "",
        tool=agent_label,
        session_name=parsed.title or "",
    )
    work_entry = runner_app.register_subagent_work(
        parent_session_id=conversation_id,
        child_session_id=target_session_id,
        agent=agent_label,
        title=parsed.title or "",
        wrapper_label=_session_wrapper_label(snap_data),
        created_by=created_by,
    )
    _publish_child_launching_update(
        parent_session_id=conversation_id,
        child_session_id=target_session_id,
        title=snap_data.get("title") or "",
        tool=agent_label,
        session_name=parsed.title or "",
        publish_event=publish_event,
    )
    try:
        msg_resp = await _post_child_message_event(
            server_client,
            target_session_id,
            content=[{"type": "input_text", "text": message}],
            created_by=created_by,
        )
    except httpx.HTTPError as exc:
        runner_app.unregister_child_session(target_session_id)
        runner_app.unregister_subagent_work(target_session_id)
        await admission.release("message_failed")
        return f"Error: failed to send message to child: {type(exc).__name__}: {exc}"
    if msg_resp.status_code >= 400:
        runner_app.unregister_child_session(target_session_id)
        runner_app.unregister_subagent_work(target_session_id)
        await admission.release("message_failed")
        return (
            f"Error: failed to send message to child: {msg_resp.status_code} {msg_resp.text[:200]}"
        )
    return json.dumps(
        {
            "task_id": target_session_id,
            "handle_id": target_session_id,
            "work_id": work_entry.work_id,
            "conversation_id": target_session_id,
            "kind": "sub_agent",
            "agent": agent_label,
            "title": parsed.title,
            "status": "launching",
            "message": (
                f"[System: sub-agent {agent_label} title {parsed.title!r} "
                f"launching as task {target_session_id}. Result will appear in "
                "your inbox; call sys_read_inbox to check or sys_cancel_task "
                "to interrupt it.]"
            ),
        }
    )


__all__ = ["send_to_existing_session"]
