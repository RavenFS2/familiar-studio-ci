"""Metadata observer: durable incident admission, no continuous LLM polling."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from omnigent.db.db_models import workspace_scope
from omnigent.stores.jarvis_store import JarvisStore

_logger = logging.getLogger(__name__)
Profile = dict[str, Any]
Project = dict[str, Any]


class JarvisObserver:
    """Inspect bounded project metadata and wake only for durable new incidents.

    Callbacks must recheck ACL and session busy state immediately before I/O.
    ``offline`` means proven not sent; every ambiguous exception is uncertain.
    """

    def __init__(
        self,
        store: JarvisStore,
        *,
        inspect_project: Callable[[Profile, Project], Awaitable[dict[str, Any] | None]],
        wake: Callable[[Profile, dict[str, Any]], Awaitable[str]],
        can_access: Callable[[Profile, Project], Awaitable[bool]],
        is_busy: Callable[[Profile], Awaitable[bool]],
        sweep: Callable[[], Awaitable[Any]] | None = None,
        interval_seconds: float = 15,
    ) -> None:
        self.store = store
        self.inspect_project = inspect_project
        self.wake = wake
        self.can_access = can_access
        self.is_busy = is_busy
        # Durable monitor rows are observed even when no profile tracks them.
        self.sweep = sweep
        self.interval_seconds = max(1, interval_seconds)
        self._task: asyncio.Task[None] | None = None
        self._tick_lock = asyncio.Lock()

    async def start(self) -> None:
        """Start one metadata loop, including reconciliation on its first tick."""
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """Stop observation; a cancelled in-flight dispatch remains uncertain."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                _logger.exception("Jarvis metadata reconciliation failed")
            await asyncio.sleep(self.interval_seconds)

    async def tick(self) -> None:
        """Recover claims, observe tracked metadata, and admit at most one wake per owner."""
        async with self._tick_lock:
            profiles = await asyncio.to_thread(self.store.list_profiles)
            recovered = set()
            for profile in profiles:
                with workspace_scope(profile["workspace_id"]):
                    if profile["workspace_id"] not in recovered:
                        await asyncio.to_thread(self.store.recover)
                        recovered.add(profile["workspace_id"])
                    for manager in self.store.managers(profile):
                        try:
                            await self._profile_tick(manager)
                        except Exception:
                            # One unavailable manager must not stop other discussions.
                            _logger.exception("Jarvis manager reconciliation failed")
            if self.sweep is not None:
                await self.sweep()

    async def _profile_tick(self, profile: Profile) -> None:
        owner = profile["owner_id"]
        if not profile["active"]:
            return
        for project in profile["projects"]:
            if not await self.can_access(profile, project):
                continue
            evidence = await self.inspect_project(profile, project)
            if evidence is None:
                continue
            await asyncio.to_thread(
                self.store.enqueue,
                owner,
                project["session_id"],
                evidence["incident_key"],
                evidence["kind"],
                evidence["summary"],
            )
            if evidence.get("phase") != project.get("phase"):
                await asyncio.to_thread(
                    self.store.observe, owner, project["session_id"], evidence.get("phase")
                )
        fresh = await asyncio.to_thread(self.store.get_for_session, owner, profile["session_id"])
        if fresh is None or fresh["paused"] or await self.is_busy(fresh):
            return
        event = await asyncio.to_thread(self.store.claim, owner, session_id=profile["session_id"])
        if event is None:
            return
        # Re-read after claim: pause/untrack/ACL may have changed during observation.
        fresh = await asyncio.to_thread(self.store.get_for_session, owner, profile["session_id"])
        project = next(
            (
                p
                for p in (fresh or {}).get("projects", [])
                if p["session_id"] == event["project_session_id"]
            ),
            None,
        )
        if fresh is None or project is None or not await self.can_access(fresh, project):
            for event_id in event["coalesced_ids"]:
                await asyncio.to_thread(self.store.acknowledge, owner, event_id)
            return
        if fresh["paused"] or await self.is_busy(fresh):
            await asyncio.to_thread(
                self.store.finish, owner, event["id"], "deferred", event_ids=event["coalesced_ids"]
            )
            return
        try:
            outcome = await self.wake(fresh, event)
        except asyncio.CancelledError:
            await asyncio.shield(
                asyncio.to_thread(
                    self.store.finish,
                    owner,
                    event["id"],
                    "uncertain",
                    event_ids=event["coalesced_ids"],
                )
            )
            raise
        except Exception:
            _logger.exception("Jarvis delivery outcome is uncertain")
            outcome = "uncertain"
        await asyncio.to_thread(
            self.store.finish, owner, event["id"], outcome, event_ids=event["coalesced_ids"]
        )
