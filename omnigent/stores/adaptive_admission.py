"""Keep the existing global lease when a delivery mutation has no resolved evidence."""

import json

from sqlalchemy import select

from omnigent.db.db_models import (
    SqlAdmissionReservation,
    SqlTask,
    SqlTaskAcceptanceCheck,
    current_workspace_id,
)
from omnigent.db.project_governance_models import SqlProjectGovernance
from omnigent.orchestration.project_work_queue import all_queue_nodes


def protected_delivery_leases(session, now: int) -> set[str]:
    protected = set()
    rows = session.scalars(
        select(SqlAdmissionReservation).where(
            SqlAdmissionReservation.workspace_id == current_workspace_id(),
            SqlAdmissionReservation.status == "bound",
            SqlAdmissionReservation.scope.is_not(None),
        )
    )
    for lease in rows:
        governance = session.get(
            SqlProjectGovernance, (current_workspace_id(), lease.actor_session_id)
        )
        if governance is None:
            continue
        state = json.loads(governance.state)
        graphs = [state.get("work_queue"), *state.get("queue_history", [])]
        candidates = [
            n
            for graph in graphs
            if graph and graph.get("version") == 2
            for n in [*all_queue_nodes(graph).values(), *graph.get("task_history", [])]
        ]
        node = next((n for n in candidates if n.get("session_id") == lease.child_session_id), None)
        if node is None or node["packet"]["role"] not in {
            "implementer",
            "integrator",
            "promoter",
            "integration_repair",
        }:
            continue
        task = session.get(SqlTask, (current_workspace_id(), node["task_id"]))
        check = session.scalar(
            select(SqlTaskAcceptanceCheck)
            .where(
                SqlTaskAcceptanceCheck.workspace_id == current_workspace_id(),
                SqlTaskAcceptanceCheck.task_id == node["task_id"],
            )
            .order_by(SqlTaskAcceptanceCheck.seq.desc())
            .limit(1)
        )
        detail = json.loads(check.detail) if check is not None else {}
        snapshot = detail.get("delivery", {})
        resolution = node.get("resolution", {})
        resolution_task = (
            session.get(SqlTask, (current_workspace_id(), resolution["task_id"]))
            if resolution
            else None
        )
        resolution_check = (
            session.scalar(
                select(SqlTaskAcceptanceCheck)
                .where(
                    SqlTaskAcceptanceCheck.workspace_id == current_workspace_id(),
                    SqlTaskAcceptanceCheck.task_id == resolution["task_id"],
                )
                .order_by(SqlTaskAcceptanceCheck.seq.desc())
                .limit(1)
            )
            if resolution
            else None
        )
        if (
            resolution_task is not None
            and resolution_check is not None
            and resolution_check.id == resolution["check_id"]
            and resolution_task.state == "succeeded"
            and resolution_check.task_id == resolution_task.id
            and resolution_check.attempt == resolution_task.attempts
            and resolution_check.outcome == "passed"
            and resolution_check.provenance == "platform_observed"
        ):
            continue
        resolved = bool(
            task is not None
            and task.state in {"succeeded", "failed"}
            and check is not None
            and check.attempt == task.attempts
            and check.provenance == "platform_observed"
            and check.outcome in {"passed", "failed"}
            and not detail.get("delivery_uncertain")
            and snapshot.get("packet_digest") == node["packet"]["digest"]
            and snapshot.get("clean") is True
        )
        if not resolved:
            protected.add(lease.id)
            lease.lease_expires_at = max(lease.lease_expires_at, now + 21600)
    session.flush()
    return protected
