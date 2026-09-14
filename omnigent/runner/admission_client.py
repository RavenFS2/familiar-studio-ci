"""Fail-closed runner client for durable server-owned admission leases."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import MutableSet
from dataclasses import dataclass
from typing import Any

import httpx

from omnigent.onboarding.provider_config import provider_family_for_harness
from omnigent.runner.wave_gate import dispatch_purpose


@dataclass(frozen=True, slots=True)
class AdmissionLease:
    reservation_id: str
    actor_session_id: str


class AdmissionClientError(RuntimeError):
    """Admission could not be confirmed; callers must not dispatch."""


@dataclass(slots=True)
class DispatchAdmission:
    """One confirmed dispatch lease with compact bind/release operations."""

    server_client: httpx.AsyncClient
    reservation_id: str
    actor_session_id: str
    logger: logging.Logger
    child_session_id: str | None = None

    async def bind(self, child_session_id: str) -> str | None:
        """Bind or release on failure, returning a caller-facing error."""
        try:
            await bind_admission(
                self.server_client,
                reservation_id=self.reservation_id,
                actor_session_id=self.actor_session_id,
                child_session_id=child_session_id,
            )
        except AdmissionClientError as exc:
            await self.release("bind_failed")
            return f"Error: sys_session_send {exc}"
        self.child_session_id = child_session_id
        track_bound_admission(
            child_session_id,
            reservation_id=self.reservation_id,
            actor_session_id=self.actor_session_id,
        )
        return None

    async def release(self, reason: str) -> None:
        """Best-effort release that leaves uncertainty to reconciliation."""
        if self.child_session_id is not None:
            forget_bound_admission(
                self.child_session_id,
                reservation_id=self.reservation_id,
            )
        await release_admission_best_effort(
            self.server_client,
            reservation_id=self.reservation_id,
            actor_session_id=self.actor_session_id,
            reason=reason,
            logger=self.logger,
        )


_bound_admissions: dict[str, tuple[str, str]] = {}


def track_bound_admission(
    child_session_id: str,
    *,
    reservation_id: str,
    actor_session_id: str,
) -> None:
    """Track the lease bound to the child's current turn."""
    _bound_admissions[child_session_id] = (reservation_id, actor_session_id)


def forget_bound_admission(child_session_id: str, *, reservation_id: str) -> None:
    """Forget only the matching turn so an older failure cannot erase a newer lease."""
    tracked = _bound_admissions.get(child_session_id)
    if tracked is not None and tracked[0] == reservation_id:
        _bound_admissions.pop(child_session_id, None)


def _failure(response: httpx.Response) -> AdmissionClientError:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if response.status_code == 409 and isinstance(detail, dict):
        codes = detail.get("reason_codes")
        blockers = detail.get("blocking_seats")
        rendered_codes = ", ".join(codes) if isinstance(codes, list) else "admission_refused"
        rendered_blockers = ", ".join(blockers) if isinstance(blockers, list) else "unknown"
        return AdmissionClientError(
            f"durable admission refused: {rendered_codes}; blocking seats: {rendered_blockers}"
        )
    return AdmissionClientError(
        f"durable admission unavailable: server returned {response.status_code} "
        f"{response.text[:200]}"
    )


async def acquire_admission(
    server_client: httpx.AsyncClient,
    *,
    reservation_id: str,
    actor_session_id: str,
    seat_id: str,
    agent_name: str,
    harness: str | None,
    args: dict[str, Any],
    workspace: str | None,
    provider_family: str | None = None,
    provider_account: str | None = None,
    provider_limit: int | None = None,
) -> AdmissionLease:
    """Acquire before dispatch; provenance is a hint and limits only tighten server caps."""
    family = provider_family or provider_family_for_harness(harness) or harness or "unknown"
    account = provider_account or f"subscription:{family}"
    purpose = dispatch_purpose(args)
    body: dict[str, object] = {
        "reservation_id": reservation_id,
        "actor_session_id": actor_session_id,
        "seat_id": seat_id,
        "agent_name": agent_name,
        "provider_family": family,
        "provider_account": account,
        "purpose": purpose,
        "workspace": workspace if purpose == "implement" else None,
    }
    if provider_limit is not None:
        body["provider_limit"] = provider_limit
    try:
        response = await server_client.post(
            "/v1/admissions/reservations",
            json=body,
            timeout=30.0,
        )
    except httpx.HTTPError as exc:
        raise AdmissionClientError(
            f"durable admission unavailable: {type(exc).__name__}: {exc}"
        ) from exc
    if response.status_code >= 400:
        raise _failure(response)
    try:
        payload = response.json()
    except ValueError as exc:
        raise AdmissionClientError("durable admission returned unreadable JSON") from exc
    if not isinstance(payload, dict) or payload.get("id") != reservation_id:
        raise AdmissionClientError("durable admission returned an unconfirmed reservation")
    return AdmissionLease(reservation_id=reservation_id, actor_session_id=actor_session_id)


async def bind_admission(
    server_client: httpx.AsyncClient,
    *,
    reservation_id: str,
    actor_session_id: str,
    child_session_id: str,
) -> None:
    """Bind a confirmed pending reservation to its real direct child."""
    try:
        response = await server_client.post(
            f"/v1/admissions/reservations/{reservation_id}/bind",
            json={
                "actor_session_id": actor_session_id,
                "child_session_id": child_session_id,
            },
            timeout=30.0,
        )
    except httpx.HTTPError as exc:
        raise AdmissionClientError(f"durable admission bind unavailable: {exc}") from exc
    if response.status_code >= 400:
        raise _failure(response)


async def release_admission(
    server_client: httpx.AsyncClient,
    *,
    reservation_id: str,
    actor_session_id: str,
    reason: str,
) -> None:
    """Idempotently release a reservation; raise so callers can log uncertainty."""
    try:
        response = await server_client.post(
            f"/v1/admissions/reservations/{reservation_id}/release",
            json={"actor_session_id": actor_session_id, "reason": reason},
            timeout=30.0,
        )
    except httpx.HTTPError as exc:
        raise AdmissionClientError(f"durable admission release unavailable: {exc}") from exc
    if response.status_code >= 400:
        raise _failure(response)


async def release_child_admission(
    server_client: httpx.AsyncClient,
    *,
    child_session_id: str,
    reason: str,
) -> None:
    """Release by authorized durable child identity after runner-local state loss."""
    try:
        response = await server_client.post(
            f"/v1/admissions/children/{child_session_id}/release",
            json={"reason": reason},
            timeout=30.0,
        )
    except httpx.HTTPError as exc:
        raise AdmissionClientError(f"durable child admission release unavailable: {exc}") from exc
    if response.status_code >= 400:
        raise _failure(response)


async def reserve_dispatch_admission(
    server_client: httpx.AsyncClient,
    *,
    actor_session_id: str,
    seat_id: str,
    agent_name: str,
    harness: str | None,
    args: dict[str, Any],
    workspace: str | None,
    provider_family: str | None = None,
    provider_account: str | None = None,
    provider_limit: int | None = None,
    logger: logging.Logger,
) -> tuple[DispatchAdmission | None, str | None]:
    """Acquire a fresh dispatch id and render a caller-facing refusal."""
    reservation_id = uuid.uuid4().hex
    try:
        await acquire_admission(
            server_client,
            reservation_id=reservation_id,
            actor_session_id=actor_session_id,
            seat_id=seat_id,
            agent_name=agent_name,
            harness=harness,
            args=args,
            workspace=workspace,
            provider_family=provider_family,
            provider_account=provider_account,
            provider_limit=provider_limit,
        )
    except AdmissionClientError as exc:
        return None, f"Error: sys_session_send {exc}"
    return DispatchAdmission(server_client, reservation_id, actor_session_id, logger), None


async def release_admission_best_effort(
    server_client: httpx.AsyncClient,
    *,
    reservation_id: str,
    actor_session_id: str,
    reason: str,
    logger: logging.Logger,
) -> None:
    """Release a lease without hiding terminal work when transport is down."""
    try:
        await release_admission(
            server_client,
            reservation_id=reservation_id,
            actor_session_id=actor_session_id,
            reason=reason,
        )
    except AdmissionClientError:
        logger.warning(
            "durable admission release deferred to lease reconciliation: %s",
            reservation_id,
            exc_info=True,
        )


async def release_child_admission_best_effort(
    server_client: httpx.AsyncClient,
    *,
    child_session_id: str,
    reason: str,
    logger: logging.Logger,
) -> None:
    """Release a terminal child even when a runner restart erased correlation."""
    try:
        await release_child_admission(
            server_client,
            child_session_id=child_session_id,
            reason=reason,
        )
    except AdmissionClientError:
        logger.warning(
            "durable child admission release deferred to lease reconciliation: %s",
            child_session_id,
            exc_info=True,
        )


def schedule_admission_release(
    server_client: httpx.AsyncClient,
    *,
    reservation_id: str,
    actor_session_id: str,
    reason: str,
    background_tasks: MutableSet[asyncio.Task[None]],
    logger: logging.Logger,
) -> None:
    """Schedule best-effort terminal release and retain the task until done."""
    task = asyncio.create_task(
        release_admission_best_effort(
            server_client,
            reservation_id=reservation_id,
            actor_session_id=actor_session_id,
            reason=reason,
            logger=logger,
        )
    )
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


def schedule_child_admission_release(
    child_session_id: str,
    status: str,
    server_client: httpx.AsyncClient,
    background_tasks: MutableSet[asyncio.Task[None]],
    logger: logging.Logger,
) -> None:
    """Pop and release the lease tracked for one terminal child turn."""
    tracked = _bound_admissions.pop(child_session_id, None)
    if tracked is None:
        task = asyncio.create_task(
            release_child_admission_best_effort(
                server_client,
                child_session_id=child_session_id,
                reason=f"terminal:{status}",
                logger=logger,
            )
        )
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)
        return
    reservation_id, actor_session_id = tracked
    schedule_admission_release(
        server_client,
        reservation_id=reservation_id,
        actor_session_id=actor_session_id,
        reason=f"terminal:{status}",
        background_tasks=background_tasks,
        logger=logger,
    )


def reset_admission_tracking_for_tests() -> None:
    """Clear runner-local lease correlation between isolated tests."""
    _bound_admissions.clear()


__all__ = [
    "AdmissionClientError",
    "AdmissionLease",
    "DispatchAdmission",
    "acquire_admission",
    "bind_admission",
    "release_admission",
    "release_admission_best_effort",
    "release_child_admission",
    "release_child_admission_best_effort",
    "reserve_dispatch_admission",
    "reset_admission_tracking_for_tests",
    "schedule_admission_release",
    "schedule_child_admission_release",
    "track_bound_admission",
]
