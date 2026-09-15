"""Explicit bounded repairs at durable idle checkpoints, preserving every old Task."""

from copy import deepcopy

from omnigent.db.db_models import SqlTask, current_workspace_id
from omnigent.orchestration.adaptive_delivery import require, text
from omnigent.orchestration.project_work_queue import ACTIVE_STATES, all_queue_nodes
from omnigent.stores.adaptive_delivery import refresh_future_packets


def inherit_revision(state, graph, parents, root):
    """A retired v2 graph can revise its still-running Outcome Contract without resetting TAR."""
    from omnigent.orchestration.adaptive_delivery import content_digest

    previous = next(
        (g for g in reversed(state.get("queue_history", [])) if g.get("version") == 2), None
    )
    require(
        previous is not None and parents == [previous["parent_task_id"]],
        "Cannot freeze a delivery contract over an unrelated running Task",
    )
    assert previous is not None
    contract, prior = graph["contract"], previous["contract"]
    require(
        contract["version"] == prior["version"] + 1, "Replan requires the next contract version"
    )
    require(
        contract["canonical_workspace"] == prior["canonical_workspace"],
        "Replan cannot replace canonical authority",
    )
    require(
        contract["canonical_base"]
        == previous.get(
            "reconciled_revision", previous.get("canonical_revision", prior["canonical_base"])
        ),
        "Replan canonical base changed",
    )
    predicates = {p["id"]: p for p in contract["quality_floor"]}
    require(
        all(predicates.get(p["id"]) == p for p in prior["quality_floor"]),
        "Replan cannot weaken the frozen quality floor",
    )
    contract.pop("digest")
    contract.update(parent_task_id=parents[0], project_session_id=root)
    contract["digest"] = content_digest(contract)
    graph.update(
        started_at=previous["started_at"],
        graph_version=previous["graph_version"] + 1,
        previous_graph_id=previous["id"],
    )
    for key, node in graph["nodes"].items():
        matching = [old for old in state["queue_history"] if old.get("version") == 2]
        lineages = [
            old["repair_lineages"][old_key]
            for old in matching
            for old_key, source in old["nodes"].items()
            if old_key in old["repair_lineages"] and scopes_overlap(source, node)
        ]
        if lineages:
            lineage = deepcopy(max(lineages, key=lambda item: item.get("repair_attempts", 0)))
            require(
                lineage.get("repair_attempts", 0) < 2,
                "Two-cycle repair bound survives graph and node renaming",
            )
            lineage["repair_attempts"] = lineage.get("repair_attempts", 0) + 1
            graph["repair_lineages"][key] = lineage


def scopes_overlap(left, right):
    from omnigent.orchestration.adaptive_delivery import contains

    return any(
        contains(a, b) or contains(b, a)
        for a in left["delivery"]["write_scope"]
        for b in right["delivery"]["write_scope"]
    )


def integration_repair(session, state, node_id):
    from omnigent.stores.adaptive_delivery import create_gate_task

    graph = state.get("work_queue")
    require(
        graph is not None and graph.get("version") == 2 and graph["paused"],
        "Pause adaptive delivery before integration repair",
    )
    require(
        not any(r["status"] != "released" for r in state["reservations"].values()),
        "Reconcile active dispatches first",
    )
    require(
        not any(n["state"] in ACTIVE_STATES for n in all_queue_nodes(graph).values()),
        "Uncertain effects cannot be replayed",
    )
    text(node_id, "node identity", 100)
    node = graph["nodes"].get(node_id)
    require(node is not None and bool(node.get("candidate")), "Observed candidate required")
    gates = [g for g in graph.get("gate_tasks", {}).values() if g["source_node_id"] == node_id]
    require(
        any(
            g["role"] in {"integrator", "qa"} and g["state"] in {"failed", "blocked"}
            for g in gates
        ),
        "Observed integration/acceptance failure required",
    )
    require(
        not any(g["role"] == "promoter" for g in gates),
        "Canonical promotion requires read reconciliation, not repair",
    )
    lineage = graph["repair_lineages"].setdefault(node_id, {"cycles": 0, "findings": []})
    require(lineage.get("repair_attempts", 0) < 2, "Two-cycle repair bound exhausted")
    lineage["repair_attempts"] = lineage.get("repair_attempts", 0) + 1
    for item in graph["integration_queue"]:
        if item["id"] == graph.get("integration_active"):
            item["state"] = "repair_required"
    create_gate_task(
        session, graph, node, graph["contract"]["integration_owner"], "integration_repair"
    )
    graph["events"].append(
        {
            "kind": "integration_repair_proposed",
            "node_id": node_id,
            "cycle": lineage["repair_attempts"],
        }
    )


def repair(session, state, node_id, instruction):
    graph = state.get("work_queue")
    require(graph is not None and graph.get("version") == 2, "Adaptive delivery graph required")
    text(node_id, "node identity", 100)
    text(instruction, "repair instruction", 4000)
    require(graph["paused"], "Pause admission before proposing a repair")
    require(
        not any(r["status"] != "released" for r in state["reservations"].values()),
        "Reconcile all active reservations before repair",
    )
    require(
        not any(n["state"] in ACTIVE_STATES for n in all_queue_nodes(graph).values()),
        "Active or uncertain effects cannot be replayed",
    )
    node = graph["nodes"].get(node_id)
    require(
        node is not None and node["state"] in {"rejected", "failed", "blocked"},
        "An observed failed candidate is required",
    )
    require(not graph.get("integration_active"), "Integration uncertainty requires reconciliation")
    lineage = graph["repair_lineages"].setdefault(node_id, {"cycles": 0, "findings": []})
    require(lineage.get("repair_attempts", 0) < 2, "Two-cycle repair bound exhausted")
    # A missing observation or ambiguous transport is not permission to rerun a mutation.
    task = session.get(SqlTask, (current_workspace_id(), node["task_id"]))
    require(
        task is not None and task.state in {"succeeded", "failed", "abandoned"},
        "Terminal writer Task required",
    )
    require(
        node.get("terminal_observation_recorded") and node.get("reason") != "task_binding_changed",
        "Unobserved writer requires reconciliation, not repair",
    )
    history = graph.setdefault("task_history", [])
    history.append(deepcopy(node))
    for key, gate in list(graph.get("gate_tasks", {}).items()):
        if gate["source_node_id"] != node_id:
            continue
        gate_task = session.get(SqlTask, (current_workspace_id(), gate["task_id"]))
        require(gate_task is not None, "Gate Task identity changed")
        if gate_task.state == "ready" and gate_task.attempts == 0:
            from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore

            # Use the standard terminal transition; retain its audit history.
            SqlAlchemyTaskStore("", engine=session.get_bind())._transition_row(
                session,
                gate_task,
                "abandoned",
                terminal_reason="Superseded by bounded repair",
                now=None,
            )
        require(
            gate_task.state in {"succeeded", "failed", "abandoned"},
            "Open gate Task requires reconciliation",
        )
        history.append(deepcopy(gate))
        del graph["gate_tasks"][key]
    lineage["repair_attempts"] = lineage.get("repair_attempts", 0) + 1
    immutable = {
        k: deepcopy(node[k])
        for k in ("id", "member_id", "delivery", "authority_scope", "depends_on", "priority")
    }
    immutable.update(
        input=instruction,
        acceptance=deepcopy(node["packet"]["acceptance"]),
        task_id=node["task_id"],
        state="queued",
        repair_of=node["task_id"],
    )
    graph["nodes"][node_id] = immutable
    refresh_future_packets(session, graph, replace_terminal={node["task_id"]})
    graph["events"].append(
        {
            "kind": "repair_proposed",
            "node_id": node_id,
            "graph_version": graph["graph_version"],
            "cycle": lineage["repair_attempts"],
        }
    )
