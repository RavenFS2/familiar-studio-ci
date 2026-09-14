"""Execute a scoped emergency stop before its durable success is recorded."""

from __future__ import annotations

import asyncio

import httpx

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.binding_fence import runner_binding_fence
from omnigent.runner.routing import RunnerRouter
from omnigent.server.emergency_stop_receipts import current_stop_attempt
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes._sessions import helpers
from omnigent.server.routes._sessions.common import (
    _intentional_stop_sessions,
    _interrupt_fenced_sessions,
)
from omnigent.stores import ConversationStore


async def stop_emergency_session(
    session_id: str,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    host_registry: HostRegistry | None,
) -> str | None:
    """Fence attachment admission while stopping the captured runner generation."""
    conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
    if conv is None:
        raise _unconfirmed(session_id)
    if conv.runner_id:
        async with runner_binding_fence(conv.runner_id, failure_key=session_id):
            return await _stop_captured_session(
                session_id, conversation_store, runner_router, host_registry, conv.runner_id
            )
    return await _stop_captured_session(
        session_id, conversation_store, runner_router, host_registry, None
    )


async def _stop_captured_session(
    session_id: str,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    host_registry: HostRegistry | None,
    expected_runner_id: str | None,
) -> str | None:
    """Stop the captured session runner, returning its binding for reconciliation.

    A host-backed dedicated runner must acknowledge process teardown; a relay
    acceptance alone left an SDK coordinator executing in the 2026-09-08 incident.
    Shared runners receive only the session-local stop, then an execution-status
    check on the same runner to confirm cessation without expanding scope.
    Missing tunnels never prove that an offline host process has stopped.
    """
    conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
    if conv is None or conv.runner_id != expected_runner_id:
        raise _unconfirmed(session_id)
    _interrupt_fenced_sessions.add(session_id)
    relay_delivered = False
    relay_error: Exception | None = None
    try:
        relay_delivered = await helpers._stop_session_via_runner(session_id, runner_router)
    except (OmnigentError, ConnectionError) as exc:
        # A broken relay must not prevent the host from stopping its process.
        relay_error = exc

    refreshed = await asyncio.to_thread(conversation_store.get_conversation, session_id)
    if refreshed is None or (refreshed.runner_id, refreshed.host_id) != (
        conv.runner_id,
        conv.host_id,
    ):
        raise _unconfirmed(session_id)

    # A dead PID does not prove that an independently grouped shell stopped.
    # Capture cleanup evidence before host teardown removes the runner endpoint.
    binding = (conv.runner_id, conv.host_id)
    attempt = current_stop_attempt.get()
    if attempt is not None:
        authority = await asyncio.to_thread(
            conversation_store.get_conversation, attempt.authority_id
        )
        if (
            authority is None
            or authority.labels.get("omnigent.emergency_stop") != f"stopping:{attempt.claim}"
        ):
            raise _unconfirmed(session_id)
    if (
        attempt is not None
        and attempt.execution_stopped(session_id, binding)
        and (
            conv.runner_id is None
            or runner_router is None
            or not runner_router.runner_is_online(conv.runner_id)
        )
    ):
        return conv.runner_id
    cleanup_confirmed = bool(attempt and attempt.confirmed(session_id, binding))
    if not cleanup_confirmed:
        cleanup_confirmed = await _session_execution_stopped(
            session_id, runner_router, expected_runner_id=conv.runner_id
        )
    boot_confirmed = False
    if not cleanup_confirmed or (attempt and attempt.get_boot_witness(session_id, binding)):
        from omnigent.server.host_boot_recovery import try_boot_recovery

        boot_confirmed = await try_boot_recovery(
            session_id, binding, conversation_store, runner_router, host_registry
        )
        cleanup_confirmed = cleanup_confirmed or boot_confirmed
    if cleanup_confirmed:
        refreshed = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if refreshed is None or (refreshed.runner_id, refreshed.host_id) != binding:
            raise _unconfirmed(session_id)
        if attempt is not None:
            # Adopt prior proof only after the service CAS claimed this still-
            # latched generation. A restart or different binding cannot reuse it.
            attempt.record(session_id, binding)

    # The fresh authenticated boot proof covers the captured runner and its
    # local descendants, including Windows interop for WSL. No old PID exists
    # to stop; do not demand a process-local tombstone from the new host.
    if boot_confirmed:
        return conv.runner_id

    if conv.host_id and conv.runner_id:
        bound = await asyncio.to_thread(
            conversation_store.list_conversations_by_runner_id, conv.runner_id
        )
        if all(row.id == session_id for row in bound):
            _intentional_stop_sessions.add(session_id)
            try:
                stopped = await helpers._stop_session_host_runner(
                    session_id, conv.host_id, conv.runner_id, host_registry
                )
            except BaseException:
                _intentional_stop_sessions.discard(session_id)
                raise
            if not stopped:
                _intentional_stop_sessions.discard(session_id)
                # A retry can reach a runner already reaped by the first stop.
                # Only its owning host can prove death; an absent tunnel cannot.
                connection = host_registry.get(conv.host_id) if host_registry else None
                if connection is not None and host_registry is not None:
                    verdict = await helpers._query_host_runner_status(
                        connection, host_registry, conv.runner_id
                    )
                    stopped = (
                        verdict == "dead"
                        and host_registry.get(conv.host_id) is connection
                        and (
                            runner_router is None
                            or not runner_router.runner_is_online(conv.runner_id)
                        )
                    )
            if not stopped or not cleanup_confirmed:
                raise _unconfirmed(session_id) from relay_error
            refreshed = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if refreshed is None or (refreshed.runner_id, refreshed.host_id) != (
                conv.runner_id,
                conv.host_id,
            ):
                raise _unconfirmed(session_id)
            return conv.runner_id

    if relay_error is not None and not cleanup_confirmed:
        raise relay_error
    if (
        not relay_delivered
        and not cleanup_confirmed
        and (conv.runner_id or conv.live_status in ("running", "waiting"))
    ):
        raise _unconfirmed(session_id)
    if conv.runner_id or relay_delivered:
        if not cleanup_confirmed:
            raise _unconfirmed(session_id)
        refreshed = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if refreshed is None or refreshed.runner_id != conv.runner_id:
            raise _unconfirmed(session_id)
    return conv.runner_id


async def _session_execution_stopped(
    session_id: str, runner_router: RunnerRouter | None, *, expected_runner_id: str | None
) -> bool:
    """An old runner without confirmation support leaves the stop incomplete."""
    try:
        from omnigent.runtime import get_runner_client

        client = await helpers._get_runner_client(session_id, runner_router)
        if client is None and expected_runner_id is None:
            client = get_runner_client()
        if client is None:
            return False
        response = await client.get(f"/v1/sessions/{session_id}/execution-status", timeout=5.0)
        response.raise_for_status()
        payload = response.json()
        return (
            isinstance(payload, dict)
            and payload.get("active") is False
            and payload.get("os_shells_drained") is True
            and payload.get("os_admission_stopped") is True
        )
    except (OmnigentError, httpx.HTTPError, ConnectionError, ValueError):
        return False


def _unconfirmed(session_id: str) -> OmnigentError:
    return OmnigentError(
        f"Emergency stop of session {session_id!r} could not be confirmed",
        code=ErrorCode.RUNNER_UNAVAILABLE,
    )
