"""Durable singleton profiles and bounded, deduplicated Jarvis wakes."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import Callable
from typing import Any, cast

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError

from omnigent.db.db_models import SqlSessionPermission, current_workspace_id
from omnigent.db.jarvis_models import SqlJarvisEvent, SqlJarvisProfile
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker
from omnigent.jarvis_spec import COUNCIL_MODELS, JARVIS_MODEL

COUNCIL = [{"role": role, "model": model} for role, model in COUNCIL_MODELS.items()]


class JarvisConflict(ValueError):
    """Concurrent state change; refresh before retrying."""


class JarvisStore:
    """The database owns identity, event uniqueness, and dispatch budgets."""

    def __init__(self, storage_location: str) -> None:
        self.storage_location = storage_location
        self._session = make_named_managed_session_maker(
            get_or_create_engine(storage_location), query_name_prefix="omnigent.jarvis"
        )

    def _arm_monitor(self, owner: str, project_session_id: str) -> None:
        """Arm the durable monitor for a project this profile just registered.

        That row, not this profile, is what the observer sweeps: an owner who
        later pauses or untracks must not silently strand a running queue.
        Re-arming never clears an existing ``paused_reason``.
        """
        from omnigent.stores.project_monitor import ProjectMonitorStore

        ProjectMonitorStore(self.storage_location).upsert_enabled(project_session_id, owner)

    @staticmethod
    def _key(owner: str) -> tuple[int, str]:
        return current_workspace_id(), owner

    def get(self, owner: str) -> dict[str, Any] | None:
        """Read only the active workspace's owner profile."""
        with self._session("get") as session:
            row = session.get(SqlJarvisProfile, self._key(owner))
            return json.loads(row.state) if row else None

    def list_profiles(self) -> list[dict[str, Any]]:
        """Privileged observer enumeration; never exposed by the public API."""
        with self._session("profiles") as session:
            return [json.loads(row.state) for row in session.scalars(select(SqlJarvisProfile))]

    @staticmethod
    def scoped(state: dict[str, Any], session_id: str) -> dict[str, Any] | None:
        """Resolve manager authority exclusively from its durable owner registry."""
        if state["session_id"] == session_id:
            return {
                **state,
                "scope": "global",
                "global_session_id": session_id,
                "project_title": None,
            }
        discussion = state.get("discussions", {}).get(session_id)
        if discussion is None:
            return None
        return {
            **state,
            **discussion,
            "session_id": session_id,
            "scope": "project",
            "global_session_id": state["session_id"],
            "project_title": discussion["title"],
            "projects": [p for p in state["projects"] if p.get("jarvis_session_id") == session_id],
        }

    def get_for_session(self, owner: str, session_id: str) -> dict[str, Any] | None:
        """Read a global or project manager without crossing owner/workspace boundaries."""
        state = self.get(owner)
        return self.scoped(state, session_id) if state else None

    def managers(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        """Observer partitions: a council belongs to precisely one manager."""
        global_profile = self.scoped(state, state["session_id"])
        assert global_profile is not None
        global_profile["projects"] = [
            p for p in state["projects"] if not p.get("jarvis_session_id")
        ]
        return [global_profile] + [
            profile
            for sid in state.get("discussions", {})
            if (profile := self.scoped(state, sid)) is not None
        ]

    @staticmethod
    def discussion_id(owner: str, request_id: str) -> str:
        """Stable identity for reservation checks before any environment validation."""
        return hashlib.sha256(
            json.dumps([current_workspace_id(), owner, "discussion", request_id]).encode()
        ).hexdigest()[:32]

    def reserve_discussion(
        self, owner: str, request_id: str, *, title: str, host_id: str, workspace: str
    ) -> str:
        """Reserve one immutable, blank project discussion per idempotency key."""
        sid = self.discussion_id(owner, request_id)
        binding = {"title": title, "host_id": host_id, "workspace": workspace}

        def change(state: dict[str, Any]) -> None:
            discussions = state.setdefault("discussions", {})
            existing = discussions.get(sid)
            if existing:
                if any(existing[key] != value for key, value in binding.items()):
                    raise JarvisConflict("Discussion request_id binding differs")
                return
            if (
                len(discussions) + sum(not p.get("jarvis_session_id") for p in state["projects"])
                >= 30
            ):
                raise ValueError("Jarvis project limit reached (30)")
            discussions[sid] = {
                **binding,
                "active": False,
                "memory": [],
                "paused": False,
                "council_session_id": None,
            }
            state.setdefault("creation", {})[sid] = {
                "authority_initialized": False,
                "initial_dispatch": "not_sent",
            }

        self.mutate(owner, change)
        return sid

    def activate_discussion(self, owner: str, session_id: str) -> None:
        """Expose a discussion only after authorized session initialization succeeds."""
        self.mutate(owner, lambda state: state["discussions"][session_id].update(active=True))

    def reserve_council(self, owner: str, manager_id: str, project: dict[str, Any]) -> None:
        """Atomically bind at most one immutable council request to a discussion."""

        def change(state: dict[str, Any]) -> None:
            discussion = state.get("discussions", {}).get(manager_id)
            if discussion is None or not discussion["active"]:
                raise JarvisConflict("Project discussion not found")
            existing = discussion["council_session_id"]
            if existing is not None:
                if existing != project["session_id"]:
                    raise JarvisConflict("This discussion already has a council; use send")
                return
            discussion["council_session_id"] = project["session_id"]
            state["projects"].append(
                {
                    **project,
                    "jarvis_session_id": manager_id,
                    "council_session_id": project["session_id"],
                    "phase": None,
                }
            )
            state.setdefault("creation", {})[project["session_id"]] = {
                "authority_initialized": False,
                "initial_dispatch": "not_sent",
            }

        self.mutate(owner, change)
        self._arm_monitor(owner, project["session_id"])

    def reserve(
        self, owner: str, *, host_id: str | None = None, workspace: str | None = None
    ) -> tuple[dict[str, Any], bool]:
        """Reserve a permanent UUID before creating its authorized session."""
        state: dict[str, Any] = {
            "owner_id": owner,
            "workspace_id": current_workspace_id(),
            "session_id": uuid.uuid4().hex,
            "active": False,
            "host_id": host_id,
            "workspace": workspace,
            "model": JARVIS_MODEL,
            "council": COUNCIL,
            "memory": [],
            "projects": [],
            "paused": False,
        }
        state["creation"] = {
            state["session_id"]: {"authority_initialized": False, "initial_dispatch": "not_sent"}
        }
        try:
            with self._session("reserve") as session:
                session.add(
                    SqlJarvisProfile(
                        workspace_id=current_workspace_id(),
                        owner_id=owner,
                        revision=0,
                        state=json.dumps(state),
                    )
                )
            return state, True
        except IntegrityError:
            existing = self.get(owner)
            if existing is None:
                raise
            return existing, False

    def mutate(self, owner: str, change: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        """Retry a pure bounded mutation against the latest profile revision."""
        for _ in range(16):
            with self._session("mutate") as session:
                row = session.get(SqlJarvisProfile, self._key(owner))
                if row is None:
                    raise JarvisConflict("Jarvis profile not found")
                state, revision = json.loads(row.state), row.revision
                change(state)
                result = session.execute(
                    update(SqlJarvisProfile)
                    .where(
                        SqlJarvisProfile.workspace_id == current_workspace_id(),
                        SqlJarvisProfile.owner_id == owner,
                        SqlJarvisProfile.revision == revision,
                    )
                    .values(state=json.dumps(state), revision=revision + 1)
                )
                if cast(CursorResult, result).rowcount == 1:
                    return state
        raise JarvisConflict("Jarvis profile changed concurrently")

    def activate(self, owner: str) -> dict[str, Any]:
        """Mark the reserved conversation as successfully created."""
        return self.mutate(owner, lambda state: state.update(active=True))

    def initialize_authority(self, owner: str, session_id: str) -> None:
        """Atomically commit the first owner grant and its never-regrant marker.

        The generic internal create path must use this in place of its ordinary
        permission grant. A revoked or downgraded initialized grant fails closed.
        """
        with self._session("initialize_authority") as session:
            row = session.get(SqlJarvisProfile, self._key(owner))
            if row is None:
                raise JarvisConflict("Jarvis profile not found")
            state = json.loads(row.state)
            creation = state.get("creation", {}).get(session_id)
            if creation is None:
                raise ValueError("Session has no durable creation reservation")
            result = session.execute(
                update(SqlJarvisProfile)
                .where(
                    SqlJarvisProfile.workspace_id == current_workspace_id(),
                    SqlJarvisProfile.owner_id == owner,
                    SqlJarvisProfile.revision == row.revision,
                )
                .values(revision=row.revision + 1)
            )
            if cast(CursorResult, result).rowcount != 1:
                raise JarvisConflict("Creation authority changed concurrently")
            grant = session.get(SqlSessionPermission, (current_workspace_id(), owner, session_id))
            if creation["authority_initialized"]:
                if grant is None or grant.level != 4:
                    raise PermissionError("Jarvis session ownership was revoked")
                return
            if grant is not None and grant.level != 4:
                raise PermissionError("Jarvis session ownership was changed")
            if grant is None:
                session.add(
                    SqlSessionPermission(
                        workspace_id=current_workspace_id(),
                        user_id=owner,
                        conversation_id=session_id,
                        level=4,
                    )
                )
            creation["authority_initialized"] = True
            session.execute(
                update(SqlJarvisProfile)
                .where(
                    SqlJarvisProfile.workspace_id == current_workspace_id(),
                    SqlJarvisProfile.owner_id == owner,
                )
                .values(state=json.dumps(state))
            )

    def creation_state(self, owner: str, session_id: str) -> dict[str, Any]:
        """Read initialization receipts; absent metadata cannot authorize repair."""
        profile = self.get(owner)
        state = (profile or {}).get("creation", {}).get(session_id)
        if state is None:
            raise JarvisConflict("Session has no durable creation reservation")
        return state

    def set_initial_dispatch(
        self, owner: str, session_id: str, status: str, *, expected: str | None = None
    ) -> None:
        """Persist admission before I/O and never infer delivery from transcript presence."""
        if status not in {"not_sent", "dispatching", "delivered", "uncertain"}:
            raise ValueError("Invalid initial dispatch status")

        def change(profile: dict[str, Any]) -> None:
            state = profile.get("creation", {}).get(session_id)
            if state is None or (expected is not None and state["initial_dispatch"] != expected):
                raise JarvisConflict("Initial dispatch has already been admitted; inspect status")
            state["initial_dispatch"] = status
            if status == "dispatching":
                state["dispatch_started_at"] = time.time()

        self.mutate(owner, change)

    def remember(self, owner: str, text: str, *, session_id: str | None = None) -> dict[str, Any]:
        """Append a user-authorized memory with a stable identifier."""
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            raise ValueError("Memory text must contain 1..4000 characters")
        item = {"id": uuid.uuid4().hex, "text": text.strip(), "created_at": time.time()}

        def change(state: dict[str, Any]) -> None:
            if session_id and session_id != state["session_id"]:
                state = state["discussions"][session_id]
            if len(state["memory"]) >= 100:
                raise ValueError("Jarvis memory limit reached (100)")
            state["memory"].append(item)

        return self.mutate(owner, change)

    def set_paused(
        self, owner: str, paused: bool, *, session_id: str | None = None
    ) -> dict[str, Any]:
        """Pause dispatch without losing queued observations."""

        def change(state: dict[str, Any]) -> None:
            target = (
                state
                if not session_id or session_id == state["session_id"]
                else state["discussions"][session_id]
            )
            target.update(paused=paused)

        return self.mutate(owner, change)

    def track(
        self, owner: str, project: dict[str, Any], *, creation: bool = False
    ) -> dict[str, Any]:
        """Record an already-authorized independent project, idempotently."""

        def change(state: dict[str, Any]) -> None:
            if any(item["session_id"] == project["session_id"] for item in state["projects"]):
                return
            if (
                len(state.get("discussions", {}))
                + sum(not p.get("jarvis_session_id") for p in state["projects"])
            ) >= 30:
                raise ValueError("Jarvis project limit reached (30)")
            state["projects"].append({**project, "phase": None})
            if creation:
                state.setdefault("creation", {}).setdefault(
                    project["session_id"],
                    {"authority_initialized": False, "initial_dispatch": "not_sent"},
                )

        result = self.mutate(owner, change)
        self._arm_monitor(owner, project["session_id"])
        return result

    def untrack(self, owner: str, session_id: str) -> dict[str, Any]:
        """Remove a project; dispatch checks the current registry again."""
        return self.mutate(
            owner,
            lambda state: state.update(
                projects=[item for item in state["projects"] if item["session_id"] != session_id]
            ),
        )

    def is_jarvis_session(self, session_id: str) -> bool:
        """Resolve a reserved permanent chat from trusted workspace state."""
        with self._session("manager_session") as session:
            rows = session.scalars(
                select(SqlJarvisProfile.state).where(
                    SqlJarvisProfile.workspace_id == current_workspace_id()
                )
            )
            return any(self.scoped(json.loads(row), session_id) is not None for row in rows)

    def is_managed_project(self, session_id: str) -> bool:
        """Trusted council-pinning lookup within the current DB workspace."""
        with self._session("managed_project") as session:
            rows = session.scalars(
                select(SqlJarvisProfile.state).where(
                    SqlJarvisProfile.workspace_id == current_workspace_id()
                )
            )
            return any(
                any(project["session_id"] == session_id for project in json.loads(row)["projects"])
                for row in rows
            )

    def observe(self, owner: str, session_id: str, phase: str | None) -> None:
        """Persist the presentation phase after durable event insertion."""

        def change(state: dict[str, Any]) -> None:
            for project in state["projects"]:
                if project["session_id"] == session_id:
                    project["phase"] = phase

        self.mutate(owner, change)

    def enqueue(
        self,
        owner: str,
        project: str,
        incident: str,
        kind: str,
        summary: str,
        *,
        now: float | None = None,
    ) -> str:
        """Insert a stable incident once; duplicate observation is a no-op."""
        now = time.time() if now is None else now
        event_id = hashlib.sha256(
            json.dumps([current_workspace_id(), owner, project, incident]).encode()
        ).hexdigest()
        try:
            with self._session("enqueue") as session:
                session.add(
                    SqlJarvisEvent(
                        id=event_id,
                        workspace_id=current_workspace_id(),
                        owner_id=owner,
                        project_session_id=project,
                        kind=kind,
                        summary=summary[:4000],
                        status="pending",
                        created_at=now,
                        next_attempt_at=now,
                        attempts=0,
                    )
                )
        except IntegrityError:
            with self._session("dedupe") as session:
                if session.get(SqlJarvisEvent, event_id) is None:
                    raise
        return event_id

    def enqueue_for_project(
        self, session_id: str, incident: str, kind: str, summary: str, *, now: float | None = None
    ) -> str | None:
        """Wake whichever manager owns *session_id*, if any owns it.

        Callers outside the observer loop hold a project session, not an
        owner. Resolving the owner here keeps that lookup in the store
        that already indexes it, and returns ``None`` for an untracked
        project rather than inventing a recipient.
        """
        for profile in self.list_profiles():
            if profile["workspace_id"] != current_workspace_id():
                continue
            if any(project["session_id"] == session_id for project in profile["projects"]):
                return self.enqueue(
                    profile["owner_id"], session_id, incident, kind, summary, now=now
                )
        return None

    @staticmethod
    def _event(row: SqlJarvisEvent) -> dict[str, Any]:
        return {
            key: getattr(row, key)
            for key in (
                "id",
                "project_session_id",
                "kind",
                "summary",
                "status",
                "created_at",
                "attempts",
            )
        }

    def events(
        self, owner: str, *, limit: int = 100, project_ids: list[str] | None = None
    ) -> list[dict[str, Any]]:
        """Bounded presentation history, owner and workspace scoped."""
        with self._session("events") as session:
            scope = [
                SqlJarvisEvent.workspace_id == current_workspace_id(),
                SqlJarvisEvent.owner_id == owner,
            ]
            if project_ids is not None:
                scope.append(SqlJarvisEvent.project_session_id.in_(project_ids))
            rows = session.scalars(
                select(SqlJarvisEvent)
                .where(*scope)
                .order_by(SqlJarvisEvent.created_at.desc(), SqlJarvisEvent.id)
                .limit(limit)
            )
            return [self._event(row) for row in rows]

    def claim(
        self, owner: str, *, now: float | None = None, session_id: str | None = None
    ) -> dict[str, Any] | None:
        """Serialize wake admission per profile, with a five minute uncertainty lease."""
        now = time.time() if now is None else now
        with self._session("claim") as session:
            profile = session.get(SqlJarvisProfile, self._key(owner))
            if profile is None:
                return None
            state = json.loads(profile.state)
            manager = self.scoped(state, session_id or state["session_id"])
            if manager is None or manager["paused"]:
                return None
            # The revision update obtains the profile write lock before examining events.
            result = session.execute(
                update(SqlJarvisProfile)
                .where(
                    SqlJarvisProfile.workspace_id == current_workspace_id(),
                    SqlJarvisProfile.owner_id == owner,
                    SqlJarvisProfile.revision == profile.revision,
                )
                .values(revision=profile.revision + 1)
            )
            if cast(CursorResult, result).rowcount != 1:
                return None
            scope = (
                SqlJarvisEvent.workspace_id == current_workspace_id(),
                SqlJarvisEvent.owner_id == owner,
            )
            if session_id is not None:
                projects = manager["projects"]
                if manager["scope"] == "global":
                    projects = [p for p in projects if not p.get("jarvis_session_id")]
                scope += (
                    SqlJarvisEvent.project_session_id.in_([p["session_id"] for p in projects]),
                )
            if session.scalar(
                select(SqlJarvisEvent.id)
                .where(*scope, SqlJarvisEvent.status == "dispatching")
                .limit(1)
            ):
                return None
            row = session.scalar(
                select(SqlJarvisEvent)
                .where(
                    *scope,
                    SqlJarvisEvent.status == "pending",
                    SqlJarvisEvent.next_attempt_at <= now,
                )
                .order_by(SqlJarvisEvent.created_at, SqlJarvisEvent.id)
                .limit(1)
            )
            if row is None:
                return None
            rows = list(
                session.scalars(
                    select(SqlJarvisEvent)
                    .where(
                        *scope,
                        SqlJarvisEvent.status == "pending",
                        SqlJarvisEvent.next_attempt_at <= now,
                        SqlJarvisEvent.project_session_id == row.project_session_id,
                    )
                    .order_by(SqlJarvisEvent.created_at, SqlJarvisEvent.id)
                    .limit(10)
                )
            )
            for item in rows:
                item.status = "dispatching"
                item.attempts += 1
                item.next_attempt_at = now + 300
            event = self._event(row)
            event["coalesced_ids"] = [item.id for item in rows]
            if len(rows) > 1:
                event["summary"] = "\n".join(item.summary[:500] for item in rows)
            return event

    def finish(
        self,
        owner: str,
        event_id: str,
        outcome: str,
        *,
        now: float | None = None,
        event_ids: list[str] | None = None,
    ) -> None:
        """Only proven offline delivery may retry; unknown delivery stays uncertain."""
        now = time.time() if now is None else now
        with self._session("finish") as session:
            rows = session.scalars(
                select(SqlJarvisEvent).where(
                    SqlJarvisEvent.id.in_(event_ids or [event_id]),
                    SqlJarvisEvent.workspace_id == current_workspace_id(),
                    SqlJarvisEvent.owner_id == owner,
                    SqlJarvisEvent.status == "dispatching",
                )
            )
            for row in rows:
                row.status = "delivered" if outcome == "delivered" else "uncertain"
                if outcome == "deferred":
                    row.status = "pending"
                    row.attempts = max(0, row.attempts - 1)
                    row.next_attempt_at = now + 15
                elif outcome == "offline":
                    row.status = "pending" if row.attempts < 3 else "exhausted"
                    row.next_attempt_at = now + 30 * 2 ** (row.attempts - 1)

    def acknowledge(self, owner: str, event_id: str) -> bool:
        """Explicitly acknowledge only this owner's event."""
        with self._session("acknowledge") as session:
            result = session.execute(
                update(SqlJarvisEvent)
                .where(
                    SqlJarvisEvent.id == event_id,
                    SqlJarvisEvent.workspace_id == current_workspace_id(),
                    SqlJarvisEvent.owner_id == owner,
                )
                .values(status="acknowledged")
            )
            return cast(CursorResult, result).rowcount == 1

    def recover(self, *, now: float | None = None) -> None:
        """Expired dispatch claims become uncertain, never fresh retry candidates."""
        now = time.time() if now is None else now
        with self._session("recover") as session:
            session.execute(
                update(SqlJarvisEvent)
                .where(
                    SqlJarvisEvent.workspace_id == current_workspace_id(),
                    SqlJarvisEvent.status == "dispatching",
                    SqlJarvisEvent.next_attempt_at <= now,
                )
                .values(status="uncertain")
            )
        for profile in self.list_profiles():
            if profile["workspace_id"] != current_workspace_id():
                continue
            project_ids = {project["session_id"] for project in profile["projects"]}
            for session_id, creation in profile.get("creation", {}).items():
                if (
                    session_id not in project_ids
                    or creation["initial_dispatch"] != "dispatching"
                    or creation.get("dispatch_started_at", now) + 300 > now
                ):
                    continue
                try:
                    self.set_initial_dispatch(
                        profile["owner_id"], session_id, "uncertain", expected="dispatching"
                    )
                except JarvisConflict:
                    continue
                self.enqueue(
                    profile["owner_id"],
                    session_id,
                    "initial-dispatch-uncertain",
                    "failure",
                    "Initial project dispatch is uncertain after restart.",
                    now=now,
                )
