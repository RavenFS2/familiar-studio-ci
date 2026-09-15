"""Transactional reconciliation with a durable receipt for exact-request retries."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from typing import TYPE_CHECKING, Any

from sqlalchemy import or_, select, text, update

from omnigent.db.db_models import (
    SqlAdmissionReservation,
    SqlConversationItem,
    SqlConversationMetadata,
    SqlTask,
    SqlTaskAcceptanceCheck,
    current_workspace_id,
)
from omnigent.db.enum_codecs import encode_item_status
from omnigent.stores.conversation_store import runner_seen_is_fresh
from omnigent.stores.task_store import TaskRefusal
from omnigent.task_metrics.reconciliation import RunnerLiveness, build_reconciliation_plan

if TYPE_CHECKING:
    from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore


def reconcile_tasks(
    store: SqlAlchemyTaskStore,
    *,
    expected: list[dict[str, Any]] | None = None,
    dry_run: bool = True,
    actor: str | None = None,
    now: int | None = None,
) -> list[dict[str, Any]]:
    """Re-read all proof inside the write transaction; any conflict rolls back the batch."""
    from omnigent.stores.task_store.sqlalchemy_store import _check_to_entity, _task_to_entity

    stamp = int(time.time()) if now is None else now
    if not dry_run and not expected:
        raise ValueError("Apply requires explicit preview records")
    if expected is not None and (
        len(expected) > 500 or len({e["task_id"] for e in expected}) != len(expected)
    ):
        raise ValueError("Expected records must contain at most 500 unique tasks")
    with store._session("reconcile_tasks") as session:
        if not dry_run and store._engine.dialect.name == "sqlite":
            session.execute(text("BEGIN IMMEDIATE"))
        query = select(SqlTask).where(SqlTask.workspace_id == current_workspace_id())
        if expected is None:
            query = query.where(SqlTask.closed_at.is_(None)).order_by(SqlTask.id).limit(500)
        else:
            query = query.where(SqlTask.id.in_([e["task_id"] for e in expected]))
        if not dry_run:
            query = query.with_for_update()
        rows = {row.id: row for row in session.scalars(query)}
        if expected is not None and len(rows) != len(expected):
            raise TaskRefusal(("RECONCILIATION_CONFLICT",), "Task snapshot unavailable")
        snapshots = expected if expected is not None else [{"task_id": key} for key in rows]
        results = []
        for snapshot in snapshots:
            row = rows[snapshot["task_id"]]
            checks = list(
                session.scalars(
                    select(SqlTaskAcceptanceCheck)
                    .where(
                        SqlTaskAcceptanceCheck.workspace_id == current_workspace_id(),
                        SqlTaskAcceptanceCheck.task_id == row.id,
                    )
                    .order_by(SqlTaskAcceptanceCheck.seq)
                )
            )
            fingerprint = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
            previous = next(
                (
                    json.loads(check.detail)
                    for check in reversed(checks)
                    if json.loads(check.detail).get("reconciliation_request") == fingerprint
                ),
                None,
            )
            if not dry_run and previous is not None:
                results.append(previous["result"])
                continue
            active = False
            if row.conversation_id is not None:
                active = (
                    session.scalar(
                        select(SqlAdmissionReservation.id)
                        .where(
                            SqlAdmissionReservation.workspace_id == current_workspace_id(),
                            SqlAdmissionReservation.status.in_(["pending", "bound"]),
                            or_(
                                SqlAdmissionReservation.child_session_id == row.conversation_id,
                                SqlAdmissionReservation.actor_session_id == row.conversation_id,
                            ),
                        )
                        .limit(1)
                    )
                    is not None
                )
            liveness = RunnerLiveness()
            if row.conversation_id is not None:
                metadata = session.scalar(
                    select(SqlConversationMetadata)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.id == row.conversation_id,
                    )
                    .with_for_update()
                )
                output = (
                    session.scalar(
                        select(SqlConversationItem.id)
                        .where(
                            SqlConversationItem.workspace_id == current_workspace_id(),
                            SqlConversationItem.conversation_id == row.conversation_id,
                            SqlConversationItem.status == encode_item_status("completed"),
                        )
                        .limit(1)
                    )
                    is not None
                )
                if metadata is not None and metadata.runner_id:
                    liveness = RunnerLiveness(
                        status="live"
                        if runner_seen_is_fresh(metadata.runner_last_seen, now=stamp)
                        else "unknown",
                        runner_id=metadata.runner_id,
                        output_observed=output,
                    )
                    latest = checks[-1] if checks else None
                    detail = json.loads(latest.detail) if latest is not None else {}
                    if (
                        liveness.status != "live"
                        and latest is not None
                        and latest.attempt == row.attempts
                        and latest.provenance == "platform_observed"
                        and latest.outcome == "not_evaluated"
                        and detail.get("runner_id") == metadata.runner_id
                        and detail.get("interrupted") in {"runner_exited", "host_reported_dead"}
                    ):
                        liveness = RunnerLiveness(
                            status="dead",
                            runner_id=metadata.runner_id,
                            reason=detail["interrupted"],
                            output_observed=output,
                        )
            # Expired heartbeat alone is uncertainty, never an authoritative death receipt.
            decision = build_reconciliation_plan(
                _task_to_entity(row),
                [_check_to_entity(check) for check in checks],
                active,
                liveness,
                stamp,
            )
            result = {
                "task_id": row.id,
                "before_state": row.state,
                "expected_updated_at": row.updated_at,
                "last_check_seq": checks[-1].seq if checks else 0,
                "action": decision.action,
                "reason": decision.reason,
                "after_state": decision.after_state,
            }
            if not dry_run:
                if result != snapshot:
                    raise TaskRefusal(("RECONCILIATION_CONFLICT",), f"Task changed: {row.id}")
                if decision.action != "none":
                    # Same-state attention still claims the timestamp, fencing concurrent writes.
                    updated = session.scalar(
                        update(SqlTask)
                        .where(
                            SqlTask.workspace_id == current_workspace_id(),
                            SqlTask.id == row.id,
                            SqlTask.state == snapshot["before_state"],
                            SqlTask.updated_at == snapshot["expected_updated_at"],
                        )
                        .values(updated_at=max(stamp, row.updated_at + 1))
                        .returning(SqlTask.id)
                    )
                    if updated is None:
                        raise TaskRefusal(("RECONCILIATION_CONFLICT",), "Task changed")
                    if decision.after_state != row.state:
                        store._transition_row(
                            session,
                            row,
                            decision.after_state,
                            terminal_reason=decision.reason
                            if decision.after_state in {"abandoned", "failed"}
                            else None,
                            now=stamp,
                        )
                    detail: dict[str, Any] = {
                        "reconciliation_request": fingerprint,
                        "reconciliation_action": decision.action,
                        "reason": decision.reason,
                        "result": result,
                    }
                    if decision.action == "record_runner_loss":
                        detail.update(
                            interrupted=decision.reason,
                            runner_id=liveness.runner_id,
                            resumable=decision.after_state == "ready",
                        )
                    session.add(
                        SqlTaskAcceptanceCheck(
                            task_id=row.id,
                            id=uuid.uuid4().hex,
                            seq=result["last_check_seq"] + 1,
                            attempt=row.attempts,
                            kind=row.acceptance_kind,
                            outcome="not_evaluated",
                            provenance="platform_observed",
                            detail=json.dumps(detail, sort_keys=True),
                            evidence=None,
                            created_at=stamp,
                            created_by=actor,
                        )
                    )
            results.append(result)
        return results
