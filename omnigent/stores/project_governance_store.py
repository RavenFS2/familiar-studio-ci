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

    def release_session_reservations(
        self, session_id: str, *, reason: str, node_reason: str
    ) -> dict[str, int]:
        """Free what a stopped session held in its project, honestly.

        Platform reconciliation, not a member action: the session is gone,
        so no actor can call ``release`` for it and ``transition`` has no
        authority to represent. A reservation bound to the dead session is
        marked released with ``release_outcome="emergency_stop"`` so the
        seat returns to the roster with its cause on the record, and the
        queue node that reservation was carrying moves to ``uncertain``
        — the platform cannot know how far a killed worker got, and
        ``uncertain`` is the state that demands reconciliation and forbids
        a blind replay.

        Idempotent: a reservation already released, and a node already in
        a terminal state, are left untouched, so a retried stop reports
        zero rather than double-counting.

        :param session_id: The stopped session.
        :param reason: Recorded as the reservation's release reason.
        :param node_reason: Recorded on each node moved to ``uncertain``.
        :returns: ``{"reservations": n, "nodes": n}``.
        :raises GovernanceConflict: When the state changed under the write
            more times than the bounded retry allows; the caller treats
            that as an incomplete stop.
        """
        from omnigent.orchestration.project_work_queue import ACTIVE_STATES, all_queue_nodes

        # A node already ``uncertain`` is already awaiting reconciliation:
        # re-stamping it would burn a revision and report work that was not
        # done, which is exactly the double-counting a retried stop must not do.
        movable = set(ACTIVE_STATES) - {"uncertain"}
        for _ in range(16):
            state = self.get_for_session(session_id)
            if state is None:
                return {"reservations": 0, "nodes": 0}
            reservation_ids = {
                reservation_id
                for reservation_id, reservation in state.get("reservations", {}).items()
                if reservation.get("session_id") == session_id
                and reservation.get("status") != "released"
            }
            graph = state.get("work_queue")
            node_ids = (
                {
                    node_id
                    for node_id, node in all_queue_nodes(graph).items()
                    if node.get("session_id") == session_id and node.get("state") in movable
                }
                if isinstance(graph, dict)
                else set()
            )
            if not reservation_ids and not node_ids:
                return {"reservations": 0, "nodes": 0}
            expected_revision = state["revision"]
            for reservation_id in reservation_ids:
                state["reservations"][reservation_id].update(
                    status="released",
                    release_outcome="emergency_stop",
                    release_reason=reason[:1000],
                )
            for node_id in node_ids:
                all_queue_nodes(graph)[node_id].update(state="uncertain", reason=node_reason)
            state["revision"] = expected_revision + 1
            try:
                self.save(state, expected_revision=expected_revision)
            except GovernanceConflict:
                continue
            return {"reservations": len(reservation_ids), "nodes": len(node_ids)}
        raise GovernanceConflict("Project state kept changing during emergency-stop release")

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
