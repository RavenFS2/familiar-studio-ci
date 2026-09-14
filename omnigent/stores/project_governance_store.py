"""Transactional persistence of already validated project governance states."""

from __future__ import annotations

import json
from typing import Any, cast

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from omnigent.db.db_models import current_workspace_id
from omnigent.db.project_governance_models import SqlProjectGovernance, SqlProjectGovernanceSession
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker


class GovernanceConflict(ValueError):
    """The revision or unique session membership changed concurrently."""


class ProjectGovernanceStore:
    """Compare-and-swap state plus membership in one database transaction."""

    def __init__(self, storage_location: str) -> None:
        self.storage_location = storage_location
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.project_governance"
        )

    def get_for_session(self, session_id: str) -> dict[str, Any] | None:
        """Resolve current or retired bindings in the active workspace.

        Retired sessions remain managed: removing the index would make an old
        coordinator appear unmanaged and bypass dispatch governance.
        """
        with self._session("read") as session:
            row = session.execute(
                select(SqlProjectGovernance.state)
                .join(
                    SqlProjectGovernanceSession,
                    (
                        SqlProjectGovernanceSession.root_session_id
                        == SqlProjectGovernance.root_session_id
                    )
                    & (
                        SqlProjectGovernanceSession.workspace_id
                        == SqlProjectGovernance.workspace_id
                    ),
                )
                .where(
                    SqlProjectGovernance.workspace_id == current_workspace_id(),
                    SqlProjectGovernanceSession.session_id == session_id,
                )
            ).scalar_one_or_none()
            return json.loads(row) if row is not None else None

    @staticmethod
    def _bindings(session: Session, state: dict[str, Any]) -> None:
        root = state["root_session_id"]
        workspace = current_workspace_id()
        ids = [
            root,
            *(member["session_id"] for member in state["members"] if member.get("session_id")),
        ]
        if len(set(ids)) != len(ids):
            raise GovernanceConflict("Duplicate session binding")
        existing = set(
            session.execute(
                select(SqlProjectGovernanceSession.session_id).where(
                    SqlProjectGovernanceSession.workspace_id == workspace,
                    SqlProjectGovernanceSession.root_session_id == root,
                )
            ).scalars()
        )
        session.add_all(
            SqlProjectGovernanceSession(
                workspace_id=workspace, session_id=value, root_session_id=root
            )
            for value in ids
            if value not in existing
        )

    def create(self, state: dict[str, Any]) -> dict[str, Any]:
        """Insert a new root and its bindings atomically; never overwrite."""
        if state["revision"] != 0:
            raise GovernanceConflict("Initial revision must be zero")
        try:
            with self._session("create") as session:
                session.add(
                    SqlProjectGovernance(
                        workspace_id=current_workspace_id(),
                        root_session_id=state["root_session_id"],
                        revision=0,
                        state=json.dumps(state),
                    )
                )
                self._bindings(session, state)
        except IntegrityError as exc:
            raise GovernanceConflict("Organization or session binding already exists") from exc
        return state

    def save(self, state: dict[str, Any], *, expected_revision: int) -> dict[str, Any]:
        """Commit one transition, or roll back state and bindings together."""
        if isinstance(expected_revision, bool) or state["revision"] != expected_revision + 1:
            raise GovernanceConflict("Invalid revision transition")
        try:
            with self._session("update") as session:
                result = session.execute(
                    update(SqlProjectGovernance)
                    .where(
                        SqlProjectGovernance.workspace_id == current_workspace_id(),
                        SqlProjectGovernance.root_session_id == state["root_session_id"],
                        SqlProjectGovernance.revision == expected_revision,
                    )
                    .values(revision=state["revision"], state=json.dumps(state))
                )
                if cast(CursorResult[Any], result).rowcount != 1:
                    raise GovernanceConflict(
                        "Stale project revision; read current state before retrying"
                    )
                self._bindings(session, state)
                if state.get("work_queue"):
                    from omnigent.stores.project_work_queue import bind_queue_tasks

                    bind_queue_tasks(session, state, self.storage_location)
                    session.execute(
                        update(SqlProjectGovernance)
                        .where(
                            SqlProjectGovernance.workspace_id == current_workspace_id(),
                            SqlProjectGovernance.root_session_id == state["root_session_id"],
                        )
                        .values(state=json.dumps(state))
                    )
        except IntegrityError as exc:
            raise GovernanceConflict("Session already belongs to another organization") from exc
        return state

    def dispatch_member(
        self,
        session_id: str,
        action: str,
        payload: dict[str, Any],
        *,
        expected_revision: int,
        bound_after_item_id: str | None = None,
    ) -> dict[str, Any]:
        """Commit a validated launch transition; retry CAS, never child execution."""
        from omnigent.orchestration.project_governance import (
            dispatch_revision_compatible,
            transition,
        )

        for _ in range(64):
            state = self.get_for_session(session_id)
            if state is None or not dispatch_revision_compatible(
                state, session_id, action, payload, expected_revision
            ):
                raise GovernanceConflict(
                    "Stale dispatch context; read current state before retrying"
                )
            updated = transition(state, session_id, action, payload)
            if action == "bind":
                updated["reservations"][payload["reservation_id"]]["bound_after_item_id"] = (
                    bound_after_item_id
                )
            try:
                return self.save(updated, expected_revision=state["revision"])
            except GovernanceConflict:
                continue
        raise GovernanceConflict("Project remains busy; read current state before retrying")

    def submit_member(
        self, session_id: str, action: str, payload: dict[str, Any], *, expected_revision: int
    ) -> dict[str, Any]:
        """Retry independent submissions without relaxing authority boundaries."""
        from omnigent.orchestration.project_governance import (
            MEMBER_SUBMISSIONS,
            submission_revision_compatible,
            transition,
        )

        if action not in MEMBER_SUBMISSIONS:
            raise GovernanceConflict("Only member submissions support compatible revisions")
        for _ in range(16):
            state = self.get_for_session(session_id)
            if state is None or not submission_revision_compatible(
                state, session_id, action, expected_revision
            ):
                raise GovernanceConflict(
                    "Stale project context; read current state before retrying"
                )
            updated = transition(state, session_id, action, payload)
            try:
                return self.save(updated, expected_revision=state["revision"])
            except GovernanceConflict:
                continue
        raise GovernanceConflict("Project remains busy; read current state before retrying")
