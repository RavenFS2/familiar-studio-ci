"""Authenticated server-owned admission reservation endpoints."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from typing import Literal

from fastapi import APIRouter, HTTPException, Path, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from omnigent.server.auth import LEVEL_EDIT, AuthProvider
from omnigent.server.routes._auth_helpers import get_user_id, require_access
from omnigent.server.server_config import AdmissionLimitConfig
from omnigent.stores import ConversationStore
from omnigent.stores.admission_store import AdmissionConflict, AdmissionStore
from omnigent.stores.agent_store import AgentStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store import PermissionStore

_RESERVATION_ID_PATTERN = r"^[0-9a-f]{32}$"
_DEFAULT_LIMITS = AdmissionLimitConfig()


class AdmissionAcquireRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reservation_id: str = Field(pattern=_RESERVATION_ID_PATTERN)
    actor_session_id: str = Field(min_length=1, max_length=128)
    seat_id: str = Field(min_length=1, max_length=256)
    agent_name: str = Field(min_length=1, max_length=256)
    provider_family: str = Field(min_length=1, max_length=128)
    provider_account: str = Field(min_length=1, max_length=256)
    purpose: Literal["implement", "review", "explore", "search"] | None = None
    workspace: str | None = Field(default=None, max_length=2048)
    provider_limit: StrictInt | None = Field(default=None, ge=1)


class AdmissionBindRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actor_session_id: str = Field(min_length=1, max_length=128)
    child_session_id: str = Field(min_length=1, max_length=128)


class AdmissionReleaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actor_session_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=128)


class AdmissionChildReleaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=128)


def create_admissions_router(
    admission_store: AdmissionStore,
    conversation_store: ConversationStore,
    *,
    agent_store: AgentStore,
    host_store: HostStore | None = None,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    limits: AdmissionLimitConfig = _DEFAULT_LIMITS,
) -> APIRouter:
    """Build the internal orchestration admission router."""
    router = APIRouter()

    async def authorize(request: Request, session_id: str):
        user_id = get_user_id(request, auth_provider)
        await require_access(
            user_id,
            session_id,
            LEVEL_EDIT,
            permission_store,
            conversation_store,
        )
        conversation = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conversation is None:
            raise HTTPException(404, "Session not found")
        return conversation

    @router.post("/admissions/reservations", status_code=201)
    async def acquire_reservation(
        body: AdmissionAcquireRequest, request: Request
    ) -> dict[str, int | str | None]:
        actor = await authorize(request, body.actor_session_id)
        from omnigent.runtime.project_routes import project_routes
        from omnigent.server.routes._sessions.helpers import _load_agent_spec_for_session_impl

        spec = await asyncio.to_thread(_load_agent_spec_for_session_impl, actor, agent_store)
        route = project_routes(spec).get(body.agent_name) if spec is not None else None
        if route is None:
            raise HTTPException(409, "Configured worker identity unavailable for admission")
        # Client provenance is only a hint: aliases cannot manufacture new budget buckets.
        provider_account = route["account_key"]
        provider_family = route["provider_family"]
        host_id = getattr(actor, "host_id", None)
        host_limit = limits.default_host_limit
        if host_store is not None and isinstance(host_id, str) and host_id:
            host = await asyncio.to_thread(host_store.get_host, host_id)
            if host is not None:
                declared = host.max_concurrent_admissions
                if declared is not None:
                    if type(declared) is not int or declared <= 0:
                        raise HTTPException(409, "Invalid registered host admission limit")
                    host_limit = min(host_limit, declared)
        if not isinstance(host_id, str) or not host_id:
            raise HTTPException(409, "Session host identity is required for admission")
        provider_limit = limits.provider_limit(provider_account)
        if body.provider_limit is not None:
            provider_limit = min(provider_limit, body.provider_limit)
        workspace = body.workspace if body.purpose == "implement" else None
        if body.purpose == "implement" and workspace is None:
            raise HTTPException(422, "implement admission requires workspace")
        from omnigent.stores.project_governance_store import ProjectGovernanceStore

        governance = await asyncio.to_thread(
            ProjectGovernanceStore(admission_store.storage_location).get_for_session,
            body.actor_session_id,
        )
        if governance and (governance.get("work_queue") or {}).get("version") == 2:
            from omnigent.orchestration.adaptive_delivery import packet_paths
            from omnigent.orchestration.project_work_queue import all_queue_nodes
            from omnigent.runtime.project_authority import lexical_workspace_target

            matching = [
                node
                for node in all_queue_nodes(governance["work_queue"]).values()
                if node["state"] == "launching"
                and body.seat_id
                == (
                    f"{body.actor_session_id}:{body.agent_name}:project-{node['member_id']}-{node['reservation_id']}"
                )
                and any(
                    member["id"] == node["member_id"] and member["route"] == body.agent_name
                    for member in governance["members"]
                )
            ]
            if body.purpose == "implement":
                assert body.workspace is not None
                matching = [
                    node
                    for node in matching
                    if lexical_workspace_target(packet_paths(node["packet"])["workspace"], ".")
                    == lexical_workspace_target(body.workspace, ".")
                ]
            if len(matching) != 1:
                raise HTTPException(
                    409, "One immutable delivery dispatch is required for admission"
                )
            packet = matching[0]["packet"]
            if (
                packet["role"] in {"implementer", "integrator", "promoter", "integration_repair"}
            ) != (body.purpose == "implement"):
                raise HTTPException(403, "Delivery role and requested mutation authority disagree")
            workspace = (
                packet_paths(packet)["canonical_scope"] if body.purpose == "implement" else None
            )
        try:
            reservation = await asyncio.to_thread(
                admission_store.acquire,
                reservation_id=body.reservation_id,
                actor_session_id=body.actor_session_id,
                seat_id=body.seat_id,
                agent_name=body.agent_name,
                provider_family=provider_family,
                provider_account=provider_account,
                workspace=workspace,
                project_id=getattr(actor, "project_id", None),
                runner_id=getattr(actor, "runner_id", None),
                host_id=host_id,
                provider_limit=provider_limit,
                host_limit=host_limit,
            )
        except AdmissionConflict as exc:
            raise HTTPException(
                409,
                detail={
                    "code": "admission_refused",
                    "reason_codes": list(exc.reason_codes),
                    "blocking_seats": list(exc.blocking_seats),
                },
            ) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return asdict(reservation)

    @router.post("/admissions/reservations/{reservation_id}/bind")
    async def bind_reservation(
        body: AdmissionBindRequest,
        request: Request,
        reservation_id: str = Path(pattern=_RESERVATION_ID_PATTERN),
    ) -> dict[str, int | str | None]:
        await authorize(request, body.actor_session_id)
        child = await authorize(request, body.child_session_id)
        reservation = await asyncio.to_thread(admission_store.get, reservation_id)
        if reservation is None:
            raise HTTPException(404, "Admission reservation not found")
        if reservation.actor_session_id != body.actor_session_id:
            raise HTTPException(403, "Admission reservation belongs to another actor")
        if getattr(child, "parent_conversation_id", None) != body.actor_session_id:
            raise HTTPException(403, "Admission child is not a direct child of its actor")
        if reservation.project_id != getattr(child, "project_id", None):
            raise HTTPException(403, "Admission child crosses the reserved project boundary")
        child_runner = getattr(child, "runner_id", None)
        if reservation.runner_id is not None and child_runner not in (
            None,
            reservation.runner_id,
        ):
            raise HTTPException(403, "Admission child crosses the reserved runner boundary")
        child_host = getattr(child, "host_id", None)
        if reservation.host_id is not None and child_host not in (None, reservation.host_id):
            raise HTTPException(403, "Admission child crosses the reserved host boundary")
        try:
            bound = await asyncio.to_thread(
                admission_store.bind,
                reservation_id,
                child_session_id=body.child_session_id,
                actor_session_id=body.actor_session_id,
            )
        except KeyError as exc:
            raise HTTPException(404, "Admission reservation not found") from exc
        except AdmissionConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        return asdict(bound)

    @router.post("/admissions/reservations/{reservation_id}/release")
    async def release_reservation(
        body: AdmissionReleaseRequest,
        request: Request,
        reservation_id: str = Path(pattern=_RESERVATION_ID_PATTERN),
    ) -> dict[str, int | str | None]:
        await authorize(request, body.actor_session_id)
        reservation = await asyncio.to_thread(admission_store.get, reservation_id)
        if reservation is None:
            raise HTTPException(404, "Admission reservation not found")
        if reservation.actor_session_id != body.actor_session_id:
            raise HTTPException(403, "Admission reservation belongs to another actor")
        released = await asyncio.to_thread(
            admission_store.release,
            reservation_id,
            reason=body.reason,
        )
        return asdict(released)

    @router.post("/admissions/children/{child_session_id}/release")
    async def release_child_reservation(
        body: AdmissionChildReleaseRequest,
        request: Request,
        child_session_id: str = Path(min_length=1, max_length=128),
    ) -> dict[str, int]:
        await authorize(request, child_session_id)
        released = await asyncio.to_thread(
            admission_store.release_by_child,
            child_session_id,
            reason=body.reason,
        )
        return {"released": released}

    return router


__all__ = [
    "AdmissionAcquireRequest",
    "AdmissionBindRequest",
    "AdmissionChildReleaseRequest",
    "AdmissionReleaseRequest",
    "create_admissions_router",
]
