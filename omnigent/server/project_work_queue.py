"""Queue operations reuse the governance route's authenticated session boundary."""

from __future__ import annotations

import asyncio

from fastapi import HTTPException

from omnigent.orchestration.project_work_queue import QueueError
from omnigent.stores.project_governance_store import ProjectGovernanceStore
from omnigent.stores.project_work_queue import ProjectWorkQueueStore


def queue_view(graph: dict | None, payload: dict, blocked: dict | None = None) -> dict | None:
    """Bound routine tool responses; exact assignments require an explicit node read.

    :param blocked: ``{node_id: decision_id}`` for nodes an unanswered
        external question is holding. A node that is waiting on a person
        looks exactly like a node nobody has got to yet, and the two
        need very different responses from a coordinator.
    """
    if graph is None:
        return None
    from omnigent.orchestration.project_work_queue import all_queue_nodes

    all_nodes = all_queue_nodes(graph)
    held = blocked or {}

    def shown(key: str, node: dict, fields: set[str] | None = None) -> dict:
        visible = {k: v for k, v in node.items() if fields is None or k in fields}
        if key in held:
            visible["blocked_by_decision"] = held[key]
        return visible

    if "node_id" in payload:
        if (
            set(payload) != {"node_id"}
            or not isinstance(payload["node_id"], str)
            or payload["node_id"] not in all_nodes
        ):
            raise QueueError("Unknown queue node")
        return {
            "id": graph["id"],
            "node": shown(payload["node_id"], all_nodes[payload["node_id"]]),
        }
    offset = payload.get("offset", 0)
    if set(payload) - {"offset"} or type(offset) is not int or offset < 0:
        raise QueueError("queue_read accepts a nonnegative offset or node_id")
    nodes = list(all_nodes.items())
    fields = {
        "id",
        "member_id",
        "task_id",
        "state",
        "reservation_id",
        "session_id",
        "reason",
        "role",
        "check_id",
        "accepted_digest",
    }
    return {
        "id": graph["id"],
        **(
            {
                key: graph.get(key)
                for key in (
                    "version",
                    "graph_version",
                    "forecast",
                    "accepted_milestones",
                    "accepted_digest",
                    "time_to_accepted_s",
                )
            }
            if graph.get("version") == 2
            else {}
        ),
        "paused": graph["paused"],
        "blocked_reason": graph.get("blocked_reason"),
        "parent_task_id": graph["parent_task_id"],
        "total": len(nodes),
        "offset": offset,
        "has_more": offset + 10 < len(nodes),
        "nodes": {key: shown(key, node, fields) for key, node in nodes[offset : offset + 10]},
    }


async def manage_queue(
    governance: ProjectGovernanceStore,
    actor: str,
    state: dict | None,
    action: str,
    payload: dict,
    expected_revision: int,
) -> dict:
    if action == "queue_review_read" and state is not None:
        from omnigent.orchestration.adaptive_delivery import require

        try:
            require(
                set(payload) <= {"node_id", "reviewer_id", "offset"}
                and isinstance(payload.get("node_id"), str)
                and isinstance(payload.get("reviewer_id"), str),
                "Review read requires identities",
            )
            graph = state.get("work_queue") or {}
            node = graph.get("nodes", {}).get(payload["node_id"], {})
            member = next((m for m in state["members"] if m.get("session_id") == actor), {})
            require(
                member.get("id") is not None
                and member["id"] == node.get("delivery", {}).get("synthesizer"),
                "Only the assigned synthesizer may read independent reviews",
            )
            gate = graph.get("gate_tasks", {}).get(
                f"{payload['node_id']}:synthesizer:{member['id']}", {}
            )
            require(
                gate.get("session_id") == actor
                and gate.get("state") in {"bound", "running", "self_checked"},
                "Active synthesis Task required",
            )
            review = node.get("reviews", {}).get(payload["reviewer_id"])
            require(review is not None, "Recorded independent review required")
            offset = payload.get("offset", 0)
            require(type(offset) is int and offset >= 0, "Invalid review offset")
            return {
                **{k: v for k, v in review.items() if k != "findings"},
                "findings": review["findings"][offset : offset + 5],
                "has_more": len(review["findings"]) > offset + 5,
            }
        except QueueError as exc:
            raise HTTPException(409, str(exc)) from exc
    if action == "queue_execution_context" and state is not None:
        from sqlalchemy import select

        from omnigent.db.db_models import (
            SqlAdmissionReservation,
            SqlTask,
            SqlTaskAcceptanceCheck,
            current_workspace_id,
        )
        from omnigent.orchestration.project_work_queue import all_queue_nodes

        if set(payload) != {"task_id"} or not isinstance(payload["task_id"], str):
            raise HTTPException(422, "Execution context requires Task identity")
        graph = state.get("work_queue")
        if not isinstance(graph, dict) or graph.get("version") != 2:
            raise HTTPException(409, "Adaptive queue binding is absent")
        execution_graph: dict = graph
        nodes = [
            node
            for node in all_queue_nodes(graph).values()
            if node["task_id"] == payload["task_id"]
            and node.get("session_id") == actor
            and node["state"] in {"bound", "running"}
        ]
        if len(nodes) != 1:
            raise HTTPException(403, "Task Packet is not bound to this active session")

        def read_execution():
            import json
            import time

            from omnigent.orchestration.adaptive_delivery import packet_paths
            from omnigent.stores.admission_store import canonical_workspace_scope

            with governance._session("delivery_execution_context") as session:
                task = session.get(SqlTask, (current_workspace_id(), payload["task_id"]))
                lease = session.scalar(
                    select(SqlAdmissionReservation).where(
                        SqlAdmissionReservation.workspace_id == current_workspace_id(),
                        SqlAdmissionReservation.child_session_id == actor,
                        SqlAdmissionReservation.status == "bound",
                        SqlAdmissionReservation.lease_expires_at > int(time.time()),
                    )
                )
                packet = nodes[0]["packet"]
                latest = session.scalar(
                    select(SqlTaskAcceptanceCheck)
                    .where(
                        SqlTaskAcceptanceCheck.workspace_id == current_workspace_id(),
                        SqlTaskAcceptanceCheck.task_id == payload["task_id"],
                    )
                    .order_by(SqlTaskAcceptanceCheck.seq.desc())
                    .limit(1)
                )
                if latest is not None and json.loads(latest.detail).get("delivery_uncertain"):
                    return False
                if lease is not None and packet["role"] in {
                    "implementer",
                    "integrator",
                    "promoter",
                    "integration_repair",
                }:
                    if lease.scope != canonical_workspace_scope(
                        packet_paths(packet)["canonical_scope"]
                    ):
                        return False
                if packet["role"] == "promoter":
                    from omnigent.stores.adaptive_delivery import require_promotion_evidence

                    require_promotion_evidence(session, execution_graph, nodes[0])
                return (
                    task is not None
                    and task.state == "running"
                    and task.conversation_id == actor
                    and lease is not None
                )

        try:
            valid = await asyncio.to_thread(read_execution)
        except QueueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if not valid:
            raise HTTPException(409, "Running Task and durable global admission are required")
        return {"packet": nodes[0]["packet"]}
    if action == "queue_review_submit" and state is not None:
        if set(payload) != {"node_id", "verdict", "findings"}:
            raise HTTPException(422, "Review requires node_id, verdict and findings")
        try:
            await asyncio.to_thread(
                ProjectWorkQueueStore(governance.storage_location).submit_review,
                state["root_session_id"],
                actor,
                payload["node_id"],
                verdict=payload["verdict"],
                findings=payload["findings"],
            )
            return {"review_recorded": True}
        except QueueError as exc:
            raise HTTPException(409, str(exc)) from exc
    if state is None or state["root_session_id"] != actor:
        raise HTTPException(403, "Only the project chair may operate its queue")
    store = ProjectWorkQueueStore(governance.storage_location)
    try:
        if action == "queue_schema":
            from omnigent.orchestration.adaptive_delivery import delivery_schema

            if payload:
                raise QueueError("queue_schema takes no payload")
            return delivery_schema()
        if action == "queue_propose":
            if set(payload) != {"contract", "nodes"}:
                raise QueueError("Graph proposal requires contract and nodes")
            return {
                "proposal": await asyncio.to_thread(
                    store.propose,
                    actor,
                    payload["contract"],
                    payload["nodes"],
                    expected_revision=expected_revision,
                )
            }
        if action == "queue_reject_proposal":
            if payload:
                raise QueueError("Proposal rejection takes no payload")
            await asyncio.to_thread(
                store.reject_proposal, actor, expected_revision=expected_revision
            )
            return {"proposal_rejected": True}
        if action == "queue_repair":
            if set(payload) != {"node_id", "instruction"}:
                raise QueueError("Repair requires node_id and instruction")
            return {
                "queue": queue_view(
                    await asyncio.to_thread(
                        store.repair,
                        actor,
                        payload["node_id"],
                        payload["instruction"],
                        expected_revision=expected_revision,
                    ),
                    {},
                )
            }
        if action in {"queue_integration_repair", "queue_reconcile"}:
            if set(payload) != {"node_id"}:
                raise QueueError("Integration repair requires node_id")
            return {
                "queue": queue_view(
                    await asyncio.to_thread(
                        store.reconcile
                        if action == "queue_reconcile"
                        else store.integration_repair,
                        actor,
                        payload["node_id"],
                        expected_revision=expected_revision,
                    ),
                    {},
                )
            }
        if action == "queue_publish":
            if set(payload) not in ({"nodes"}, {"nodes", "contract"}):
                raise QueueError("queue_publish requires nodes and optional Outcome Contract")
            if "contract" in payload and not isinstance(payload["contract"], dict):
                raise QueueError("Outcome Contract must be an object")
            graph = await asyncio.to_thread(
                store.publish,
                actor,
                payload["nodes"],
                expected_revision=expected_revision,
                **({"contract": payload["contract"]} if "contract" in payload else {}),
            )
            return {"queue": queue_view(graph, {})}
        if action == "queue_begin":
            if set(payload) != {"reservation_id"} or not isinstance(
                payload["reservation_id"], str
            ):
                raise QueueError("queue_begin requires reservation_id")
            updated = await asyncio.to_thread(store.begin, actor, payload["reservation_id"])
            from omnigent.orchestration.project_governance import view

            return view(updated, actor)
        if action == "queue_pause":
            if set(payload) != {"paused"}:
                raise QueueError("queue_pause requires paused")
            return {
                "queue": queue_view(
                    await asyncio.to_thread(store.pause, actor, payload["paused"]), {}
                )
            }
        if action == "queue_read":
            from omnigent.orchestration.decision_registry import blocking_decisions

            queue_id = payload.get("queue_id")
            if queue_id is not None and not isinstance(queue_id, str):
                raise QueueError("queue_id must be a string")
            return {
                "queue": queue_view(
                    await asyncio.to_thread(store.read, actor, queue_id),
                    {k: v for k, v in payload.items() if k != "queue_id"},
                    blocking_decisions(state.get("decisions")),
                )
            }
        if payload:
            raise QueueError("Unexpected queue payload; lifecycle evidence is server-owned")
        if action == "queue_claim":
            return {"claim": await asyncio.to_thread(store.claim, actor)}
        if action == "queue_retire":
            return {"queue": queue_view(await asyncio.to_thread(store.retire, actor), {})}
        if action == "queue_observe":
            return {"queue": queue_view(await asyncio.to_thread(store.observe, actor), {})}
        raise QueueError("Unknown queue action")
    except QueueError as exc:
        raise HTTPException(409, str(exc)) from exc
