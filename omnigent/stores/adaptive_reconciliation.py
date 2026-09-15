"""Explicit inspection can release a quarantined scope, never replay or accept old work."""

import time
from copy import deepcopy

from sqlalchemy import update

from omnigent.db.db_models import SqlAdmissionReservation, SqlTask, current_workspace_id
from omnigent.orchestration.adaptive_delivery import require
from omnigent.orchestration.project_work_queue import all_queue_nodes


def propose(session, graph, state, node_id):
    from omnigent.stores.adaptive_delivery import create_gate_task

    require(
        graph is not None and graph.get("version") == 2 and graph["paused"],
        "Pause delivery before reconciliation",
    )
    require(isinstance(node_id, str), "Node identity required")
    node = all_queue_nodes(graph).get(node_id)
    require(
        node is not None and node["state"] in {"failed", "blocked", "uncertain"},
        "Unresolved original node required",
    )
    assert node is not None
    reservation = state["reservations"].get(node.get("reservation_id"), {})
    require(
        reservation.get("status", "released") == "released",
        "Fence and release the original child dispatch first",
    )
    task = session.get(SqlTask, (current_workspace_id(), node["task_id"]))
    require(
        task is not None and task.state in {"failed", "abandoned"},
        "Original Task must be terminal and fenced",
    )
    source = graph["nodes"][node.get("source_node_id", node_id)]
    key = f"{source['id']}:reconciler:{source['delivery']['qa_member']}"
    existing = graph.get("gate_tasks", {}).get(key)
    if existing:
        prior = session.get(SqlTask, (current_workspace_id(), existing["task_id"]))
        require(
            existing["state"] in {"failed", "blocked"}
            and prior is not None
            and prior.state in {"failed", "abandoned"},
            "Existing reconciliation must be inspected, not replayed",
        )
        graph.setdefault("task_history", []).append(deepcopy(existing))
        del graph["gate_tasks"][key]
    draft = deepcopy(source)
    # This is an expected inspection base, not a claimed candidate observation.
    draft["candidate"] = {
        "revision": graph.get("canonical_revision", graph["contract"]["canonical_base"]),
        "artifact_digest": None,
    }
    create_gate_task(session, graph, draft, source["delivery"]["qa_member"], "reconciler")
    graph["gate_tasks"][key]["reconciles_node_id"] = node_id


def complete(session, graph, gate, observation):
    node = all_queue_nodes(graph)[gate["reconciles_node_id"]]
    old = session.get(SqlTask, (current_workspace_id(), node["task_id"]))
    require(
        old is not None and old.state in {"failed", "abandoned"}, "Original Task fence changed"
    )
    assert old is not None
    require(
        observation.get("clean") is True and observation.get("reconciliation") is True,
        "Clean canonical inspection is required",
    )
    node.update(
        state="blocked",
        reason="reconciled_candidate_preserved_replan_required",
        resolution={
            "task_id": gate["task_id"],
            "check_id": gate["check_id"],
            "attempt": gate["attempt"],
        },
    )
    graph.update(
        paused=True, blocked_reason=node["reason"], reconciled_revision=observation["revision"]
    )
    if old.conversation_id is not None:
        now = int(time.time())
        session.execute(
            update(SqlAdmissionReservation)
            .where(
                SqlAdmissionReservation.workspace_id == current_workspace_id(),
                SqlAdmissionReservation.actor_session_id
                == graph["contract"]["project_session_id"],
                SqlAdmissionReservation.child_session_id == old.conversation_id,
                SqlAdmissionReservation.status == "bound",
            )
            .values(
                status="released",
                released_at=now,
                updated_at=now,
                release_reason="delivery_reconciled_without_replay",
            )
        )
    if node.get("role") in {"integrator", "promoter", "integration_repair"}:
        for item in graph["integration_queue"]:
            if item["id"] == graph.get("integration_active"):
                item["state"] = "reconciled_replan_required"
        graph["integration_active"] = None
    gate["state"] = "completed"
    graph["events"].append(
        {
            "kind": "mutation_reconciled_without_replay",
            "node_id": node["id"],
            "check_id": gate["check_id"],
            "revision": observation["revision"],
        }
    )
