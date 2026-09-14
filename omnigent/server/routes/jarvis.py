"""Owner-authorized permanent Jarvis chat and independent project portfolio."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from omnigent.db.db_models import current_workspace_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.routes._auth_helpers import require_access_and_level, require_user
from omnigent.server.session_admission import session_admission_lock
from omnigent.stores import ConversationStore
from omnigent.stores.jarvis_store import COUNCIL, JARVIS_MODEL, JarvisConflict, JarvisStore
from omnigent.stores.permission_store import PermissionStore


class BootstrapRequest(BaseModel):
    """Host/workspace binding is chosen only when creating the permanent chat."""

    model_config = ConfigDict(extra="forbid")
    host_id: str = Field(min_length=1, max_length=128)
    workspace: str = Field(min_length=1, max_length=4096)


class ManageRequest(BaseModel):
    """One explicitly authorized management action."""

    model_config = ConfigDict(extra="forbid")
    action: str = Field(min_length=1, max_length=32)
    payload: dict[str, Any] = Field(default_factory=dict)


class DiscussionRequest(BootstrapRequest):
    """Blank discussion creation is idempotent and never dispatches an LLM."""

    request_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=200)


class ProjectRequest(BaseModel):
    """An independent project, never a child of the Jarvis conversation."""

    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=200)
    message: str = Field(min_length=1, max_length=16000)
    workspace: str = Field(min_length=1, max_length=4096)
    host_id: str | None = Field(default=None, min_length=1, max_length=128)


def create_jarvis_router(
    store: JarvisStore,
    conversation_store: ConversationStore,
    *,
    create_session: Callable[[Request, dict[str, Any]], Awaitable[Any]],
    jarvis_agent_id: str | Callable[[], str],
    omni_agent_id: str | Callable[[], str],
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    send_message: Callable[[dict[str, Any], dict[str, Any], str], Awaitable[str]] | None = None,
    read_project: Callable[[dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any]]]
    | None = None,
    preflight: Callable[[Request, dict[str, Any]], Awaitable[None]] | None = None,
) -> APIRouter:
    """Reuse the canonical authorized creation/dispatch path through injected adapters."""
    router = APIRouter()

    def owner(request: Request) -> str:
        return require_user(request, auth_provider) or RESERVED_USER_LOCAL

    async def access(request: Request, session_id: str, level: int = 1) -> Any:
        result = await require_access_and_level(
            require_user(request, auth_provider),
            session_id,
            level,
            permission_store,
            conversation_store,
        )
        conv = result.conversation or await asyncio.to_thread(
            conversation_store.get_conversation, session_id
        )
        if conv is None:
            raise HTTPException(404, "Session not found")
        return conv

    async def visible(request: Request, session_id: str) -> bool:
        try:
            await access(request, session_id)
            return True
        except HTTPException as exc:
            if exc.status_code not in {401, 403, 404}:
                raise
        except OmnigentError as exc:
            if exc.code not in {ErrorCode.UNAUTHORIZED, ErrorCode.FORBIDDEN, ErrorCode.NOT_FOUND}:
                raise
        return False

    async def profile_for(request: Request, session_id: str) -> dict[str, Any]:
        profile = await asyncio.to_thread(store.get_for_session, owner(request), session_id)
        if profile is None or not profile["active"]:
            raise HTTPException(404, "Jarvis profile not found")
        await access(request, session_id, 4)
        return profile

    async def projection(request: Request, session_id: str | None = None) -> dict[str, Any]:
        profile = (
            await profile_for(request, session_id)
            if session_id
            else await asyncio.to_thread(store.get, owner(request))
        )
        if profile is None or not profile["active"]:
            return {
                "session_id": None,
                "model": JARVIS_MODEL,
                "council": COUNCIL,
                "memory": [],
                "projects": [],
                "events": [],
                "paused": False,
                "host_id": None,
                "workspace": None,
                "scope": "global",
                "global_session_id": None,
                "project_title": None,
            }
        await access(request, profile["session_id"], 4)
        projects = [
            project
            for project in profile["projects"]
            if await visible(request, project["session_id"])
        ]
        if profile.get("scope", "global") == "global":
            visible_managers = {p.get("jarvis_session_id") for p in projects}
            projects += [
                {
                    "session_id": sid,
                    "jarvis_session_id": sid,
                    "council_session_id": None,
                    "title": item["title"],
                    "host_id": item["host_id"],
                    "workspace": item["workspace"],
                    "phase": "discussion" if item["council_session_id"] is None else "unavailable",
                }
                for sid, item in profile.get("discussions", {}).items()
                if item["active"] and sid not in visible_managers and await visible(request, sid)
            ]
        ids = {p["session_id"] for p in projects}
        events = await asyncio.to_thread(store.events, owner(request), project_ids=list(ids))
        return {
            key: profile[key]
            for key in (
                "session_id",
                "model",
                "council",
                "memory",
                "paused",
                "host_id",
                "workspace",
            )
        } | {
            "scope": profile.get("scope", "global"),
            "global_session_id": profile.get("global_session_id", profile["session_id"]),
            "project_title": profile.get("project_title"),
            "projects": projects,
            "events": [event for event in events if event["project_session_id"] in ids],
        }

    @router.get("/jarvis")
    async def get_jarvis(request: Request, session_id: str | None = None) -> dict[str, Any]:
        return await projection(request, session_id)

    @router.post("/jarvis")
    async def bootstrap(request: Request, body: BootstrapRequest) -> dict[str, Any]:
        if preflight is not None:
            agent_id = jarvis_agent_id() if callable(jarvis_agent_id) else jarvis_agent_id
            await preflight(request, {"agent_id": agent_id, **body.model_dump()})
        profile, _ = await asyncio.to_thread(
            store.reserve, owner(request), host_id=body.host_id, workspace=body.workspace
        )
        if profile["host_id"] != body.host_id or profile["workspace"] != body.workspace:
            raise HTTPException(409, "Permanent Jarvis host/workspace binding differs")
        if not profile["active"]:
            # The internal callback accepts stable ID and repairs partial creation,
            # including ownership/host initialization, before returning success.
            agent_id = jarvis_agent_id() if callable(jarvis_agent_id) else jarvis_agent_id
            await create_session(
                request,
                {
                    "conversation_id": profile["session_id"],
                    "agent_id": agent_id,
                    "title": "Jarvis",
                    "host_id": body.host_id,
                    "workspace": body.workspace,
                },
            )
            await asyncio.to_thread(store.activate, owner(request))
        return await projection(request)

    @router.post("/jarvis/discussions")
    async def create_discussion(request: Request, body: DiscussionRequest) -> dict[str, Any]:
        sid = store.discussion_id(owner(request), body.request_id)
        # Both public creation paths share this admission lock. A validation-only
        # 422 therefore proves this request has not concurrently reserved a chat.
        async with session_admission_lock(f"jarvis-discussion:{sid}"):
            return await initialize_discussion(request, body, sid)

    async def initialize_discussion(
        request: Request, body: DiscussionRequest, sid: str
    ) -> dict[str, Any]:
        profile = await asyncio.to_thread(store.get, owner(request))
        if profile is None or not profile["active"]:
            raise HTTPException(409, "Activate the permanent Jarvis first")
        await access(request, profile["session_id"], 4)
        existing = profile.get("discussions", {}).get(sid)
        if existing is not None and any(
            existing[key] != getattr(body, key) for key in ("title", "host_id", "workspace")
        ):
            raise HTTPException(409, "Discussion request_id binding differs")
        try:
            agent_id = jarvis_agent_id() if callable(jarvis_agent_id) else jarvis_agent_id
            if preflight is not None:
                await preflight(
                    request,
                    {"agent_id": agent_id, "host_id": body.host_id, "workspace": body.workspace},
                )
        except HTTPException as exc:
            if exc.status_code == 422 and existing is not None:
                raise HTTPException(
                    409,
                    "Discussion already reserved; retain this request_id and resolve validation",
                ) from exc
            raise
        try:
            sid = await asyncio.to_thread(
                store.reserve_discussion,
                owner(request),
                body.request_id,
                title=body.title,
                host_id=body.host_id,
                workspace=body.workspace,
            )
        except JarvisConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        # Always use canonical repair on retry; an existing initialized grant may
        # have been revoked and must never be silently recreated.
        try:
            await create_session(
                request,
                {
                    "conversation_id": sid,
                    "agent_id": agent_id,
                    "title": body.title,
                    "host_id": body.host_id,
                    "workspace": body.workspace,
                },
            )
        except HTTPException as exc:
            if exc.status_code == 422:
                raise HTTPException(
                    409,
                    "Discussion reserved; retry this request after resolving session validation",
                ) from exc
            raise
        await asyncio.to_thread(store.activate_discussion, owner(request), sid)
        return {"session_id": sid, "jarvis": await projection(request)}

    async def linked(
        request: Request, profile: dict[str, Any], session_id: Any, *, level: int = 1
    ) -> dict[str, Any]:
        project = next((p for p in profile["projects"] if p["session_id"] == session_id), None)
        if project is None:
            raise HTTPException(404, "Tracked project not found")
        await access(request, project["session_id"], level)
        return project

    @router.post("/jarvis/{session_id}/manage")
    async def manage(request: Request, session_id: str, body: ManageRequest) -> dict[str, Any]:
        profile = await profile_for(request, session_id)
        if len(json.dumps(body.payload)) > 20000:
            raise HTTPException(422, "Jarvis payload too large")
        action, payload, user = body.action, body.payload, owner(request)
        try:
            if action == "remember":
                text = payload.get("text")
                if not isinstance(text, str):
                    raise HTTPException(422, "Memory text is required")
                await asyncio.to_thread(store.remember, user, text, session_id=session_id)
            elif action == "track":
                if profile.get("scope") == "project":
                    raise HTTPException(403, "Project Jarvis cannot track unrelated projects")
                target = payload.get("session_id")
                if not isinstance(target, str) or target == session_id:
                    raise HTTPException(422, "An independent project session is required")
                if await asyncio.to_thread(store.is_jarvis_session, target):
                    raise HTTPException(403, "A Jarvis discussion is not a council project")
                conv = await access(request, target, 2)
                if conv.parent_conversation_id is not None:
                    raise HTTPException(422, "Only a top-level project can be tracked")
                await asyncio.to_thread(
                    store.track,
                    user,
                    {
                        "session_id": target,
                        "title": conv.title or target,
                        "workspace": conv.workspace or "",
                        "host_id": getattr(conv, "host_id", None),
                    },
                )
            elif action == "untrack":
                if profile.get("scope") == "project":
                    raise HTTPException(403, "Project Jarvis cannot alter the global portfolio")
                target = payload.get("session_id")
                if not isinstance(target, str):
                    raise HTTPException(422, "session_id is required")
                if any(
                    p["session_id"] == target and p.get("jarvis_session_id")
                    for p in profile["projects"]
                ):
                    raise HTTPException(403, "A project discussion owns this council")
                await asyncio.to_thread(store.untrack, user, target)
            elif action == "acknowledge":
                event_id = payload.get("event_id")
                if profile.get("scope") == "project":
                    allowed = {p["session_id"] for p in profile["projects"]}
                    events = await asyncio.to_thread(store.events, user, project_ids=list(allowed))
                    if not any(
                        e["id"] == event_id and e["project_session_id"] in allowed for e in events
                    ):
                        raise HTTPException(404, "Event not found")
                if not isinstance(event_id, str) or not await asyncio.to_thread(
                    store.acknowledge, user, event_id
                ):
                    raise HTTPException(404, "Event not found")
            elif action in {"pause", "resume"}:
                await asyncio.to_thread(
                    store.set_paused, user, action == "pause", session_id=session_id
                )
            elif action in {"send", "read_project"}:
                project = await linked(
                    request, profile, payload.get("session_id"), level=2 if action == "send" else 1
                )
                if action == "read_project":
                    snapshot = (
                        await read_project(profile, project) if read_project else dict(project)
                    )
                    return {"project": snapshot, "jarvis": await projection(request, session_id)}
                message = payload.get("message")
                if not isinstance(message, str) or not message.strip() or len(message) > 16000:
                    raise HTTPException(422, "message must contain 1..16000 characters")
                if send_message is None:
                    raise HTTPException(503, "Project dispatch unavailable")
                outcome = await send_message(profile, project, message)
                return {"outcome": outcome, "jarvis": await projection(request, session_id)}
            elif action != "status":
                raise HTTPException(422, "Unknown Jarvis action")
        except JarvisConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return await projection(request, session_id)

    @router.post("/jarvis/{session_id}/projects")
    async def create_project(
        request: Request, session_id: str, body: ProjectRequest
    ) -> dict[str, Any]:
        profile = await profile_for(request, session_id)
        if profile.get("scope") == "project" and (
            body.workspace != profile["workspace"]
            or (body.host_id is not None and body.host_id != profile["host_id"])
        ):
            raise HTTPException(409, "Project discussion host/workspace binding differs")
        agent_id = omni_agent_id() if callable(omni_agent_id) else omni_agent_id
        if preflight is not None:
            await preflight(
                request,
                {
                    "agent_id": agent_id,
                    "workspace": body.workspace,
                    "host_id": body.host_id or profile["host_id"],
                },
            )
        project_id = hashlib.sha256(
            json.dumps(
                [
                    current_workspace_id(),
                    profile["owner_id"],
                    profile["session_id"],
                    body.title,
                    body.message,
                    body.workspace,
                    body.host_id or profile["host_id"],
                ]
            ).encode()
        ).hexdigest()[:32]
        project = {
            "session_id": project_id,
            "title": body.title,
            "workspace": body.workspace,
            "host_id": body.host_id or profile["host_id"],
        }
        try:
            # Reserve the trusted relationship and quota before any host/LLM I/O.
            if profile.get("scope") == "project":
                await asyncio.to_thread(store.reserve_council, owner(request), session_id, project)
            else:
                existing = next(
                    (p for p in profile["projects"] if p["session_id"] == project_id), None
                )
                if existing is not None and not existing.get("jarvis_session_id"):
                    # An old request remains attached to its original global manager.
                    await asyncio.to_thread(store.track, owner(request), project, creation=True)
                else:
                    discussion = await create_discussion(
                        request,
                        DiscussionRequest(
                            request_id=f"global-project:{project_id}",
                            title=body.title,
                            workspace=body.workspace,
                            host_id=project["host_id"],
                        ),
                    )
                    manager_id = discussion["session_id"]
                    await asyncio.to_thread(
                        store.reserve_council, owner(request), manager_id, project
                    )
        except JarvisConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        agent_id = omni_agent_id() if callable(omni_agent_id) else omni_agent_id
        await create_session(
            request,
            {
                "conversation_id": project_id,
                "agent_id": agent_id,
                "title": body.title,
                "workspace": body.workspace,
                "host_id": project["host_id"],
                "initial_items": [
                    {
                        "type": "message",
                        "data": {
                            "role": "user",
                            "content": [{"type": "input_text", "text": body.message}],
                        },
                    }
                ],
            },
        )
        return {"session_id": project_id, "jarvis": await projection(request, session_id)}

    return router
