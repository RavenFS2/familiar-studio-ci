"""Real session/host adapters for the durable Jarvis observer."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import time
from typing import Any

from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.jarvis_usage import project_usage
from omnigent.server.routes._auth_helpers import require_access
from omnigent.server.session_admission import session_admission_lock

_logger = logging.getLogger(__name__)


def _governance_summary(state: dict | None) -> dict | None:
    """Expose bounded accepted planning facts, excluding private council submissions."""
    if state is None:
        return None
    from omnigent.orchestration.project_governance import PASSPORT_FIELDS

    truncated = False

    def text(value: Any, limit: int) -> str | None:
        nonlocal truncated
        if not isinstance(value, str):
            return None
        if len(value) <= limit:
            return value
        truncated = True
        return value[: limit - 1] + "…"

    passport = state.get("passport") or {}
    limits = state.get("limits") or {}
    timing = state.get("timing") or {}
    result: dict[str, Any] = {
        "passport": {key: text(passport[key], 2000) for key in PASSPORT_FIELDS if key in passport},
        "limits": {
            key: limits[key]
            for key in ("max_active", "max_dispatches", "max_per_account", "time_budget_seconds")
            if key in limits
        },
        "timing": {key: timing.get(key) for key in ("started_at", "deadline_at")},
        "decision": None,
        "members": [],
    }
    decision = state.get("decision")
    if decision is not None:
        resolutions = decision.get("resolutions") or {}
        truncated |= len(resolutions) > 3
        result["decision"] = {
            "summary": text(decision.get("summary"), 4000),
            "resolutions": {
                text(key, 120): text(value, 1000) for key, value in list(resolutions.items())[:3]
            },
        }
    members = state.get("members") or []
    truncated |= len(members) > 100
    result["members"] = [
        {
            key: text(member.get(key), limit)
            for key, limit in (
                ("id", 100),
                ("role", 32),
                ("model", 256),
                ("route", 256),
                ("supervisor_id", 100),
                ("session_id", 200),
            )
        }
        for member in members[:100]
    ]
    result["truncated"] = truncated
    queue = state.get("work_queue")
    if isinstance(queue, dict):
        counts: dict[str, int] = {}
        for node in queue["nodes"].values():
            counts[node["state"]] = counts.get(node["state"], 0) + 1
        result["queue"] = {
            "id": queue["id"],
            "paused": queue["paused"],
            "counts": counts,
            "blocked_reason": queue.get("blocked_reason"),
        }
    return result


class JarvisRuntime:
    def __init__(
        self,
        *,
        store: Any,
        conversation_store: Any,
        governance_store: Any,
        task_store: Any,
        permission_store: Any,
        host_store: Any,
        host_registry: Any,
        runner_router: Any,
        tunnel_registry: Any,
        file_store: Any,
        artifact_store: Any,
        post_event: Any = None,
        app: Any = None,
    ) -> None:
        self.store = store
        self.conversations = conversation_store
        self.governance = governance_store
        self.tasks = task_store
        self.permissions = permission_store
        self.hosts = host_store
        self.host_registry = host_registry
        self.runner_router = runner_router
        self.tunnel_registry = tunnel_registry
        self.file_store = file_store
        self.artifact_store = artifact_store
        self.post_event = post_event
        self.app = app

    def creation_adapter(
        self, raw_create: Any, *, agent_store: Any, agent_cache: Any, auth_provider: Any
    ) -> Any:
        """Reuse session creation while repairing a reserved, partially created row."""

        async def create(request: Any, payload: dict) -> Any:
            from fastapi import HTTPException

            from omnigent.server.auth import RESERVED_USER_LOCAL
            from omnigent.server.routes._auth_helpers import require_user
            from omnigent.server.routes._sessions.orchestration import _validate_session_workspace

            user_id = require_user(request, auth_provider)
            profile = await asyncio.to_thread(self.store.get, user_id or RESERVED_USER_LOCAL)
            session_id = payload["conversation_id"]
            if (
                profile is None
                or session_id not in profile.get("creation", {})
                or (
                    self.store.scoped(profile, session_id) is None
                    and not any(p["session_id"] == session_id for p in profile["projects"])
                )
            ):
                raise HTTPException(403, "Session ID was not reserved by this Jarvis owner")
            project = next((p for p in profile["projects"] if p["session_id"] == session_id), None)
            manager_id = (project or {}).get("jarvis_session_id")
            if manager_id:
                scoped_profile = self.store.scoped(profile, manager_id)
                if scoped_profile is None:
                    raise HTTPException(403, "Project manager no longer exists")
                profile = scoped_profile
            async with session_admission_lock(f"create:{session_id}"):
                existing = await asyncio.to_thread(self.conversations.get_conversation, session_id)
                if existing is not None:
                    agent = await asyncio.to_thread(agent_store.get, payload["agent_id"])
                    canonical = await _validate_session_workspace(
                        user_id=user_id,
                        host_id=payload["host_id"],
                        workspace=payload["workspace"],
                        agent=agent,
                        agent_cache=agent_cache,
                        request=request,
                    )
                    if (
                        existing.agent_id != payload["agent_id"]
                        or existing.parent_conversation_id is not None
                        or existing.host_id != payload["host_id"]
                        or existing.workspace != canonical
                    ):
                        raise HTTPException(
                            409, "Reserved session binding differs; automatic reuse refused"
                        )
                    # Repair only the first grant, atomically with its durable
                    # initialization marker. Completed/revoked ownership cannot
                    # be resurrected by repeating the same creation request.
                    if self.permissions is not None and user_id is not None:
                        await asyncio.to_thread(self.permissions.ensure_user, user_id)
                    try:
                        await asyncio.to_thread(
                            self.store.initialize_authority, profile["owner_id"], session_id
                        )
                    except PermissionError as exc:
                        raise HTTPException(403, str(exc)) from exc
                    await require_access(
                        user_id, session_id, LEVEL_OWNER, self.permissions, self.conversations
                    )
                    response = {"id": session_id}
                else:
                    create_payload = {k: v for k, v in payload.items() if k != "initial_items"}
                    response = await raw_create(request, create_payload)
                creation = await asyncio.to_thread(
                    self.store.creation_state, profile["owner_id"], session_id
                )
                if not creation["authority_initialized"]:
                    raise HTTPException(409, "Initial ownership has not been committed")
                # Initial_items on unbound sessions are history-only in the generic
                # API. Launch an actual turn while still holding the creation lease.
                if payload.get("initial_items") and creation["initial_dispatch"] != "delivered":
                    previous = await asyncio.to_thread(
                        self.conversations.list_items, session_id, limit=1
                    )
                    if (
                        creation["initial_dispatch"] in {"dispatching", "uncertain"}
                        or previous.data
                    ):
                        await asyncio.to_thread(
                            self.store.set_initial_dispatch,
                            profile["owner_id"],
                            session_id,
                            "uncertain",
                        )
                        await asyncio.to_thread(
                            self.store.enqueue,
                            profile["owner_id"],
                            session_id,
                            "initial-dispatch-uncertain",
                            "failure",
                            "Initial project dispatch is uncertain; inspect receipts "
                            "before continuing.",
                        )
                        raise HTTPException(
                            409, "Initial dispatch is uncertain; inspect status before continuing"
                        )
                    item = payload["initial_items"][0]
                    message = "\n".join(c.get("text", "") for c in item["data"].get("content", []))
                    await asyncio.to_thread(
                        self.store.set_initial_dispatch,
                        profile["owner_id"],
                        session_id,
                        "dispatching",
                        expected="not_sent",
                    )
                    try:
                        outcome = await self.send_message(
                            profile, {"session_id": session_id}, message
                        )
                    except Exception:
                        _logger.exception("Initial Jarvis project dispatch is uncertain")
                        outcome = "uncertain"
                    status = (
                        "delivered"
                        if outcome == "delivered"
                        else ("not_sent" if outcome in {"offline", "deferred"} else "uncertain")
                    )
                    await asyncio.to_thread(
                        self.store.set_initial_dispatch, profile["owner_id"], session_id, status
                    )
                    if status == "uncertain":
                        await asyncio.to_thread(
                            self.store.enqueue,
                            profile["owner_id"],
                            session_id,
                            "initial-dispatch-uncertain",
                            "failure",
                            "Initial project dispatch is uncertain; inspect receipts "
                            "before continuing.",
                        )
                    if outcome != "delivered":
                        raise HTTPException(
                            409,
                            f"Project is registered; initial dispatch {outcome}. "
                            "Read its status before retrying.",
                        )
            return response

        return create

    async def can_access(self, profile: dict, project: dict) -> bool:
        session_id = project["session_id"]
        if (
            profile.get("scope") == "project"
            and session_id != profile["session_id"]
            and not any(p["session_id"] == session_id for p in profile["projects"])
        ):
            return False
        try:
            if profile.get("scope") == "project":
                await require_access(
                    profile["owner_id"] or None,
                    profile["session_id"],
                    LEVEL_OWNER,
                    self.permissions,
                    self.conversations,
                )
            await require_access(
                profile["owner_id"] or None,
                session_id,
                LEVEL_OWNER,
                self.permissions,
                self.conversations,
            )
        except Exception:  # noqa: BLE001 - inaccessible projects must fail closed
            return False
        conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
        return conv is not None and not getattr(conv, "archived", False)

    async def is_busy(self, profile: dict) -> bool:
        conv = await asyncio.to_thread(self.conversations.get_conversation, profile["session_id"])
        if conv is None or conv.live_status not in {"idle", "failed", "completed"}:
            return True
        # A freshly admitted human message may precede the running status push.
        items = await asyncio.to_thread(
            self.conversations.list_items,
            conv.id,
            limit=1,
            order="desc",
            type="message",
        )
        return bool(
            items.data
            and getattr(items.data[0].data, "role", None) == "user"
            and conv.live_status != "failed"
        )

    async def read_project(self, profile: dict, project: dict) -> dict:
        if not await self.can_access(profile, project):
            raise PermissionError("Project access is no longer available")
        session_id = project["session_id"]
        conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
        state = await asyncio.to_thread(self.governance.get_for_session, session_id)
        tasks = (
            await asyncio.to_thread(self.tasks.list_tasks, conversation_id=session_id, limit=10)
            if self.tasks
            else []
        )
        items = await asyncio.to_thread(
            self.conversations.list_items, session_id, limit=12, order="desc"
        )
        evidence = []
        for item in items.data:
            if item.type == "error" or (
                item.type == "message" and getattr(item.data, "role", None) == "assistant"
            ):
                evidence.append(
                    {"id": item.id, "type": item.type, "data": item.data.model_dump(mode="json")}
                )
                if len(evidence) == 3:
                    break
        return {
            "session_id": session_id,
            "server_time": time.time(),
            "title": conv.title,
            "status": conv.live_status,
            "phase": state.get("phase") if state else None,
            "revision": state.get("revision") if state else None,
            "usage": await asyncio.to_thread(project_usage, self.conversations, session_id),
            "governance": _governance_summary(state),
            "tasks": [{"id": t.id, "state": t.state, "reason": t.terminal_reason} for t in tasks],
            "evidence": evidence,
        }

    async def inspect_project(self, profile: dict, project: dict) -> dict | None:
        from omnigent.server.project_queue_runtime import refill_project_queue

        queue_control = await refill_project_queue(self, profile, project)
        snapshot = await self.read_project(profile, project)
        terminal = [
            t for t in snapshot["tasks"] if t["state"] in {"succeeded", "failed", "cancelled"}
        ]
        errors = [e["id"] for e in snapshot["evidence"] if e["type"] == "error"]
        kind = "failure" if snapshot["status"] == "failed" or errors else "project_update"
        # No event for token streaming, repeated idle or every roster revision.
        meaningful = {"phase": snapshot["phase"], "tasks": terminal, "errors": errors}
        if queue_control["status"] in {"missing_dependency", "unavailable", "approval_required"}:
            meaningful["queue_control"] = queue_control["status"]
            kind = "failure"
        queue = (snapshot.get("governance") or {}).get("queue")
        if queue:
            meaningful["queue"] = {
                "id": queue["id"],
                "paused": queue["paused"],
                "blocked_reason": queue.get("blocked_reason"),
                "terminal": {
                    k: v
                    for k, v in queue["counts"].items()
                    if k in {"succeeded", "failed", "blocked", "uncertain"}
                },
            }
            if queue.get("blocked_reason") or any(
                queue["counts"].get(k) for k in {"failed", "blocked", "uncertain"}
            ):
                kind = "failure"
        deadline = ((snapshot.get("governance") or {}).get("timing") or {}).get("deadline_at")
        deadline_evidence = {}
        if (
            snapshot["status"] == "running"
            and isinstance(deadline, (int, float))
            and not isinstance(deadline, bool)
            and math.isfinite(deadline)
            and snapshot["server_time"] >= deadline
        ):
            kind = "failure"
            meaningful["time_budget_exceeded"] = True
            # Clock values explain this observation but never identify an
            # incident: repeated reads of the same overdue state must coalesce.
            deadline_evidence = {
                "time_budget_exceeded": True,
                "deadline_at": deadline,
                "server_time": snapshot["server_time"],
            }
        if not any(meaningful.values()) and kind != "failure":
            return None
        meaningful["failed"] = snapshot["status"] == "failed"
        key = hashlib.sha256(json.dumps(meaningful, sort_keys=True).encode()).hexdigest()[:24]
        return {
            "incident_key": key,
            "kind": kind,
            "phase": snapshot["phase"],
            "summary": json.dumps(
                {
                    "session_id": snapshot["session_id"],
                    **deadline_evidence,
                    "title": snapshot["title"],
                    **meaningful,
                },
                ensure_ascii=False,
            )[:4000],
        }

    async def wake(self, profile: dict, event: dict) -> str:
        message = (
            f"[Jarvis event {event['id']}]\n"
            "Сервер обнаружил изменение проекта. Проверь read_project, прими ограниченные меры "
            "в пределах цели пользователя, затем acknowledge с event_id.\n"
            + str(event.get("summary", ""))
        )
        return await self._send(
            profile, {"session_id": profile["session_id"]}, message, idle_only=True
        )

    async def send_message(self, profile: dict, project: dict, message: str) -> str:
        return await self._send(profile, project, message, idle_only=False)

    async def _send(self, profile: dict, project: dict, message: str, *, idle_only: bool) -> str:
        from fastapi import Request

        from omnigent.server.routes._host_launch import resolve_host_owner
        from omnigent.server.schemas import SessionEventInput

        session_id = project["session_id"]
        async with session_admission_lock(session_id):
            current = await asyncio.to_thread(
                self.store.get_for_session, profile["owner_id"], profile["session_id"]
            )
            if current is None or (idle_only and current["paused"]):
                return "deferred"
            if not await self.can_access(current, project):
                return "uncertain"
            if idle_only and await self.is_busy(current):
                return "deferred"
            conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
            if self.hosts is None or self.host_registry is None or not conv.host_id:
                return "offline"
            if self.post_event is None or self.app is None:
                return "offline"
            try:
                await asyncio.to_thread(
                    resolve_host_owner,
                    user_id=current["owner_id"] or None,
                    host_id=conv.host_id,
                    host_store=self.hosts,
                )
            except Exception:
                _logger.exception("Jarvis could not prepare authorized session dispatch")
                return "offline"

            async def still_allowed() -> bool:
                from omnigent.server.emergency_stop import require_tree_running

                fresh = await asyncio.to_thread(
                    self.store.get_for_session, profile["owner_id"], profile["session_id"]
                )
                if fresh is None or (idle_only and fresh["paused"]):
                    return False
                if not await self.can_access(fresh, project):
                    return False
                if idle_only and await self.is_busy(fresh):
                    return False
                await asyncio.to_thread(require_tree_running, self.conversations, session_id)
                return True

            request = Request(
                {
                    "type": "http",
                    "app": self.app,
                    "method": "POST",
                    "scheme": "http",
                    "path": f"/v1/sessions/{session_id}/events",
                    "query_string": b"",
                    "headers": [],
                    "server": ("127.0.0.1", 0),
                    "client": ("127.0.0.1", 0),
                }
            )
            try:
                result = await self.post_event(
                    request,
                    session_id,
                    SessionEventInput(
                        type="message",
                        data={
                            "role": "user",
                            "content": [{"type": "input_text", "text": message}],
                        },
                    ),
                    current["owner_id"] or None,
                    still_allowed,
                )
            except Exception:
                _logger.exception("Jarvis dispatch outcome is uncertain")
                # Persistence precedes transport. Do not resend without proof.
                return "uncertain"
            if result.get("deferred"):
                return "deferred"
            if result.get("denied"):
                return "blocked"
            return "delivered" if result.get("item_id") else "uncertain"
