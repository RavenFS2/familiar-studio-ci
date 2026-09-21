"""Bounded deterministic project DAG selection; execution and evidence stay outside."""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

from omnigent.orchestration.plan_parallelism import measure_plan
from omnigent.orchestration.task_acceptance import validate_acceptance

ACTIVE_STATES = frozenset({"claimed", "launching", "bound", "running", "uncertain"})
NODE_FIELDS = frozenset(
    {"id", "member_id", "input", "acceptance", "depends_on", "priority", "scope"}
)


def all_queue_nodes(graph: dict) -> dict:
    return {**graph["nodes"], **graph.get("gate_tasks", {})}


class QueueError(ValueError):
    """The proposed graph or transition violates the queue contract."""


def queue_assignment(node: dict) -> str:
    """Recover the already-bound Task instead of declaring a competing worker task."""
    packet = node.get("packet")
    if packet is not None:
        from omnigent.orchestration.adaptive_delivery import content_digest

        if packet.get("task_id") != node.get("task_id") or packet.get("digest") != content_digest(
            {key: value for key, value in packet.items() if key != "digest"}
        ):
            raise QueueError("Task Packet identity or digest changed")
        return "Immutable Task Packet:\n" + json.dumps(
            packet, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
    return (
        f"The platform has already admitted Task {node['task_id']} for this assignment. "
        "First use task_list with scope=session to recover that running Task and its "
        "immutable acceptance. Do not declare a replacement task. Execute only this "
        "assignment, run task_check and close this exact Task, then return its evidence.\n\n"
        + node["input"]
    )


def _text(value: Any, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise QueueError(f"Invalid {field}")
    return value


def compile_graph(
    nodes: Any, member_ids: set[str], *, member_scopes: dict[str, str] | None = None
) -> dict:
    """Validate the entire plan before creating any tasks or launching any worker.

    :param member_scopes: Each member's workspace scope. A node that
        declares none inherits its member's, which is what makes the
        parallel-overlap rule below mean anything for a plan whose
        author never thought about scopes. Callers with no roster to
        hand omit it; then no node carries a scope, the rule finds
        nothing, and the pre-scope behaviour is unchanged.
    """
    from omnigent.orchestration.project_governance import GovernanceError, _scope

    if not isinstance(nodes, list) or not 1 <= len(nodes) <= 100:
        raise QueueError("Graph must contain 1..100 nodes")
    try:
        if len(json.dumps(nodes, allow_nan=False).encode("utf-8")) > 131072:
            raise QueueError("Graph exceeds 128KiB")
    except (TypeError, ValueError) as exc:
        raise QueueError("Graph must be bounded JSON") from exc
    result: dict[str, dict[str, Any]] = {}
    for raw in nodes:
        if not isinstance(raw, dict) or set(raw) - NODE_FIELDS:
            raise QueueError("Unknown node fields; lifecycle and evidence are server-owned")
        key = _text(raw.get("id"), "node id", 100)
        member = _text(raw.get("member_id"), "member id", 100)
        if key in result or member not in member_ids:
            raise QueueError("Duplicate node or unknown member")
        assignment = _text(raw.get("input"), "assignment", 12000)
        acceptance = raw.get("acceptance")
        if not isinstance(acceptance, dict) or set(acceptance) != {"kind", "spec"}:
            raise QueueError("Acceptance kind and spec required")
        verdict = validate_acceptance(acceptance["kind"], acceptance["spec"])
        if not verdict.valid or not verdict.machine_checkable:
            raise QueueError("Queue tasks require machine-checkable acceptance")
        if len(json.dumps(acceptance, ensure_ascii=False).encode("utf-8")) > 8000:
            raise QueueError("Acceptance exceeds 8KiB; reference a check script or artifact")
        dependencies = raw.get("depends_on", [])
        if (
            not isinstance(dependencies, list)
            or any(not isinstance(dep, str) for dep in dependencies)
            or len(set(dependencies)) != len(dependencies)
        ):
            raise QueueError("Dependencies must be unique node ids")
        priority = raw.get("priority", 0)
        if type(priority) is not int or not 0 <= priority <= 100:
            raise QueueError("Priority must be an integer in 0..100")
        try:
            scope = (
                _scope(raw["scope"]) if "scope" in raw else (member_scopes or {}).get(member, "")
            )
        except GovernanceError as exc:
            raise QueueError(f"Invalid node scope: {exc}") from exc
        result[key] = {
            "id": key,
            "member_id": member,
            "input": assignment,
            "acceptance": deepcopy(acceptance),
            "depends_on": list(dependencies),
            "priority": priority,
            "scope": scope,
            "state": "queued",
        }
    visited: set[str] = set()
    visiting: set[str] = set()

    def visit(key: str) -> None:
        if key not in result:
            raise QueueError("Dependency names an absent task")
        if key in visiting:
            raise QueueError("Dependency cycle")
        if key in visited:
            return
        visiting.add(key)
        for dependency in result[key]["depends_on"]:
            visit(dependency)
        visiting.remove(key)
        visited.add(key)

    for key in result:
        visit(key)
    # Two nodes nothing orders, owned by different members, writing one
    # directory: the plan says they may run together and the filesystem
    # says they may not. Refusing here names the pair while the plan can
    # still be changed, instead of discovering it as a corrupted working
    # tree halfway through a wave.
    from omnigent.orchestration.scope_parallelism import disjoint_scope_verdict

    ok, pairs, _codes = disjoint_scope_verdict(result)
    if not ok:
        collisions = "; ".join(f"{left}, {right}" for left, right in pairs)
        raise QueueError(
            "Nodes that can run in parallel write overlapping scopes: "
            f"{collisions}. Give them disjoint scopes or order them with depends_on"
        )
    return {"version": 1, "paused": False, "nodes": result, "plan_shape": plan_shape(result)}


def plan_shape(nodes: dict) -> dict:
    """Measure a compiled plan's parallelism, for every graph version.

    Recorded on the graph rather than enforced here: publishing keeps
    the rules it always had, and the refusal belongs where a narrow plan
    costs something — ``project_governance`` will not seat a worker
    inside a graph that cannot run wide. A plan that cannot be measured
    records nothing rather than failing a compile that the surrounding
    validation already accepted.
    """
    from dataclasses import asdict

    from omnigent.orchestration.plan_parallelism import PlanShapeError

    try:
        return asdict(measure_plan(nodes))
    except PlanShapeError:
        return {}


def ready_nodes(
    graph: dict,
    *,
    occupied_members: set[str] | None = None,
    blocked_nodes: Any = None,
) -> list[str]:
    """Select one ready node per idle member without a whole-wave completion barrier.

    Scopes are occupied alongside members. The compiler refuses a plan
    whose *concurrently runnable* nodes overlap, but the order it
    accepted is not the order execution takes: a repaired, retried or
    requeued node can become ready while an overlapping one is still
    in flight. One directory has one writer, decided here against what
    is actually running rather than against what the plan predicted.

    :param blocked_nodes: Node ids an open external decision is waiting
        on — anything supporting ``in``. Only those nodes are held: a
        question about checkout must not stop the documentation, which
        is what the mission-wide attention halt used to do.
    """
    from omnigent.orchestration.scope_parallelism import scopes_overlap

    if graph["paused"]:
        return []
    blocked = blocked_nodes or ()
    nodes = graph["nodes"]
    active = [node for node in nodes.values() if node["state"] in ACTIVE_STATES]
    occupied = set(occupied_members or ()) | {node["member_id"] for node in active}
    held = [node["scope"] for node in active if node.get("scope")]
    ready = []
    for key, node in sorted(nodes.items(), key=lambda item: -item[1]["priority"]):
        if node["state"] != "queued" or node["member_id"] in occupied or key in blocked:
            continue
        if not all(nodes[dep]["state"] == "succeeded" for dep in node["depends_on"]):
            continue
        scope = node.get("scope", "")
        if scope and any(scopes_overlap(scope, other) for other in held):
            continue
        ready.append(key)
        occupied.add(node["member_id"])
        if scope:
            held.append(scope)
    return ready
