"""Transactional delivery helpers share the existing governance and Task store."""

from __future__ import annotations

import json
import time
from uuid import uuid4

from omnigent.db.db_models import SqlTask, current_workspace_id
from omnigent.db.project_governance_models import SqlProjectGovernance
from omnigent.orchestration.adaptive_delivery import content_digest, make_packet


def freeze_parent(session, graph: dict, root: str, storage_location: str) -> str:
    """Create/freeze/start the parent within the queue publication transaction."""
    from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore

    contract = graph["contract"]
    first_check = contract["quality_floor"][0]["check"]
    parent_id = uuid4().hex
    stamp = int(time.time())
    parent = SqlTask(
        id=parent_id,
        goal=contract["outcome"],
        acceptance_kind=first_check["kind"],
        acceptance_spec=json.dumps(first_check["spec"], sort_keys=True),
        state="draft",
        attempts=0,
        max_attempts=1,
        conversation_id=root,
        parent_task_id=None,
        terminal_reason=None,
        created_at=stamp,
        updated_at=stamp,
        closed_at=None,
        created_by=None,
    )
    session.add(parent)
    session.flush()
    contract.pop("digest")
    contract.update(parent_task_id=parent_id, project_session_id=root)
    contract["digest"] = content_digest(contract)
    tasks = SqlAlchemyTaskStore(storage_location)
    for next_state in ("ready", "running"):
        tasks._transition_row(session, parent, next_state, terminal_reason=None, now=None)
    graph["started_at"] = time.time()
    return parent_id


def freeze_packets(graph: dict, *, session=None) -> None:
    for node in graph["nodes"].values():
        node["packet"] = make_packet(graph, node)
        if session is not None:
            bind_packet_acceptance(session, node)
    graph["events"].append(
        {
            "kind": "contract_frozen",
            "at": graph["started_at"],
            "contract_digest": graph["contract"]["digest"],
        }
    )


def require_parent_acceptance(session, task: SqlTask) -> None:
    """A parent Task cannot bypass canonical delivery through ordinary task_close."""
    from omnigent.stores.task_store import TaskRefusal

    if task.parent_task_id is not None or not task.conversation_id:
        return
    row = session.get(SqlProjectGovernance, (current_workspace_id(), task.conversation_id))
    if row is None:
        return
    state = json.loads(row.state)
    graphs = [state.get("work_queue"), *state.get("queue_history", [])]
    for graph in graphs:
        if not graph or graph.get("version") != 2 or graph.get("parent_task_id") != task.id:
            continue
        milestones = {m["id"] for m in graph["contract"]["milestones"]}
        if not graph.get("accepted_digest") or set(graph["accepted_milestones"]) != milestones:
            raise TaskRefusal(
                ("DELIVERY_ACCEPTANCE_REQUIRED",),
                "Integrated product delivery acceptance is required",
            )
        return


def bind_packet_acceptance(session, node: dict) -> None:
    """The runner reads its immutable packet from the authoritative Task criterion."""
    from copy import deepcopy

    node["acceptance"]["spec"]["delivery_packet"] = deepcopy(node["packet"])
    task = session.get(SqlTask, (current_workspace_id(), node["task_id"]))
    if task is None or task.state != "ready":
        raise ValueError("Task must exist and be unstarted before packet binding")
    task.acceptance_spec = json.dumps(node["acceptance"]["spec"], sort_keys=True)


def create_gate_task(session, graph: dict, node: dict, member_id: str, role: str) -> dict:
    from copy import deepcopy

    task_id = uuid4().hex
    key = f"{node['id']}:{role}:{member_id}"
    packet = deepcopy(node["packet"])
    packet.update(
        task_id=task_id,
        role=role,
        candidate_revision=node["candidate"]["revision"],
        candidate_digest=node["candidate"]["artifact_digest"],
        write_scope=[],
        scope="",
        source_node_id=node["id"],
    )
    packet["assigned_member_id"] = member_id
    packet["outcome"] = (
        f"Independently {role} immutable candidate {node['candidate']['revision']} for: "
        + graph["contract"]["outcome"]
    )
    if role in {"reviewer", "adversary", "synthesizer"}:
        packet["review_submission"] = {
            "action": "queue_review_submit",
            "node_id": node["id"],
            "verdicts": ["passed", "rejected"],
        }
    if role == "synthesizer":
        packet["independent_reviews"] = {
            key: {field: value for field, value in review.items() if field != "findings"}
            for key, review in node["reviews"].items()
        }
        packet["review_read_action"] = "queue_review_read"
    if role in {"promoter", "reconciler"}:
        packet["acceptance"] = {"kind": "command", "spec": {"command": "git status --porcelain"}}
    packet["canonical_base"] = graph.get("canonical_revision", graph["contract"]["canonical_base"])
    if role in {"integrator", "integration_repair"}:
        packet["integration_base"] = graph.get("staging_revision", packet["canonical_base"])
    if role == "integration_repair":
        packet["scope"] = graph["integration_authority_scope"]
        packet["write_scope"] = deepcopy(graph["contract"]["scope_in"])
        packet["read_scope"] = deepcopy(graph["contract"]["scope_in"])
        packet["artifact_scope"] = deepcopy(graph["contract"]["artifacts"])
        packet["outcome"] = (
            "Resolve integration conflicts or failed product checks "
            "while preserving the reviewed outcome: " + graph["contract"]["outcome"]
        )
    if role in {"qa", "promoter"}:
        packet["candidate_revision"] = graph["staging_revision"]
        packet["milestone"] = node["delivery"]["milestone"]
        milestone = next(
            m for m in graph["contract"]["milestones"] if m["id"] == packet["milestone"]
        )
        packet["quality_floor"] = [
            p for p in graph["contract"]["quality_floor"] if p["id"] in milestone["checks"]
        ]
        packet["artifact_scope"] = sorted(
            {
                path
                for key in milestone["nodes"]
                for path in graph["nodes"][key]["delivery"]["artifact_scope"]
            }
        )
    packet.pop("digest")
    packet["digest"] = content_digest(packet)
    acceptance = deepcopy(packet["acceptance"])
    gate = {
        "id": key,
        "task_id": task_id,
        "member_id": member_id,
        "source_node_id": node["id"],
        "role": role,
        "state": "queued",
        "depends_on": [],
        "priority": 100,
        "input": f"Independently {role} candidate {node['candidate']['revision']}",
        "acceptance": acceptance,
        "packet": packet,
    }
    stamp = int(time.time())
    session.add(
        SqlTask(
            id=task_id,
            goal=gate["input"],
            acceptance_kind=acceptance["kind"],
            acceptance_spec=json.dumps(acceptance["spec"]),
            state="ready",
            attempts=0,
            max_attempts=1,
            conversation_id=None,
            parent_task_id=graph["parent_task_id"],
            terminal_reason=None,
            created_at=stamp,
            updated_at=stamp,
            closed_at=None,
            created_by=None,
        )
    )
    session.flush()
    bind_packet_acceptance(session, gate)
    graph.setdefault("gate_tasks", {})[key] = gate
    return gate


def observe_delivery_check(session, graph: dict, node: dict, task, check) -> None:
    from omnigent.orchestration.adaptive_delivery_evidence import (
        candidate_from_check,
        observed_snapshot,
    )
    from omnigent.orchestration.project_work_queue import QueueError

    task_fact = {
        "id": task.id,
        "state": task.state,
        "attempts": task.attempts,
        "conversation_id": task.conversation_id,
    }
    check_fact = {
        "id": check.id,
        "attempt": check.attempt,
        "outcome": check.outcome,
        "provenance": check.provenance,
        "detail": json.loads(check.detail),
    }
    try:
        require_snapshot_workspace(check_fact["detail"].get("delivery", {}), node["packet"])
        if node.get("role") == "reconciler":
            from omnigent.stores.adaptive_reconciliation import complete

            observation = check_fact["detail"]["delivery"]
            if observation.get("packet_digest") != node["packet"]["digest"]:
                raise QueueError("Reconciliation packet changed")
            node.update(check_id=check.id, attempt=task.attempts)
            complete(session, graph, node, observation)
            return
        if node.get("role"):
            observation = observed_snapshot(task_fact, check_fact)
            if observation.get("packet_digest") != node["packet"]["digest"]:
                raise QueueError("Gate Task Packet changed")
            node.update(
                state="self_checked",
                observation=observation,
                check_id=check.id,
                attempt=task.attempts,
            )
            advance_gate(session, graph, node)
            return
        candidate = candidate_from_check(node, task_fact, check_fact)
    except (QueueError, ValueError) as exc:
        node.update(state="blocked", reason=str(exc))
        record_unsuccessful_observation(graph, node, task, "blocked")
        return
    node.update(
        state="self_checked", candidate=candidate, check_id=check.id, attempt=task.attempts
    )
    for member_id in node["delivery"]["reviewers"]:
        create_gate_task(session, graph, node, member_id, "reviewer")
    if node["delivery"].get("adversary"):
        create_gate_task(session, graph, node, node["delivery"]["adversary"], "adversary")
    graph["events"].append(
        {
            "kind": "candidate_ready",
            "node_id": node["id"],
            "at": time.time(),
            "revision": candidate["revision"],
        }
    )


def require_snapshot_workspace(observation: dict, packet: dict) -> None:
    from pathlib import PureWindowsPath

    from omnigent.orchestration.adaptive_delivery import packet_paths, require

    expected = packet_paths(packet)["root"].replace("\\", "/").rstrip("/")
    actual = observation.get("workspace")
    require(isinstance(actual, str), "Observed delivery workspace required")
    assert isinstance(actual, str)
    actual = actual.replace("\\", "/").rstrip("/")
    if PureWindowsPath(packet["canonical_workspace"]).is_absolute():
        expected, actual = expected.casefold(), actual.casefold()
    require(actual == expected, "Observed workspace does not match immutable Task Packet")


def record_unsuccessful_observation(graph: dict, node: dict, task, outcome: str) -> None:
    if node.get("role") or node.get("terminal_observation_recorded"):
        return
    node["terminal_observation_recorded"] = True
    graph["observations"].append(
        {
            "source": "platform_observed",
            "task_id": node["task_id"],
            "attempt": task.attempts if task is not None else 0,
            "artifact_digest": (node.get("candidate") or {}).get("artifact_digest"),
            "member_id": node["member_id"],
            "capability": node["delivery"]["capability"],
            "risk": node["delivery"]["risk"],
            "environment": graph["contract"]["environment"],
            "stratum": "current",
            "quality_pass": False,
            "accepted": False,
            "terminal_state": outcome,
            "reason": node.get("reason"),
            "duration_s": time.time() - (node.get("claimed_at") or graph["started_at"]),
        }
    )


def submit_review(
    session, state: dict, actor: str, node_id: str, *, verdict: str, findings: list
) -> None:
    from sqlalchemy import select

    from omnigent.db.db_models import SqlTaskAcceptanceCheck
    from omnigent.orchestration.adaptive_delivery import require
    from omnigent.orchestration.adaptive_delivery_evidence import review_from_check

    graph = state.get("work_queue")
    require(
        isinstance(graph, dict) and graph.get("version") == 2, "Adaptive delivery queue required"
    )
    assert isinstance(graph, dict)
    require(isinstance(node_id, str), "Node identity required")
    node = graph["nodes"].get(node_id)
    require(node is not None and bool(node.get("candidate")), "Immutable candidate required")
    assert node is not None
    member = next((m for m in state["members"] if m.get("session_id") == actor), None)
    judges = set(node["delivery"]["reviewers"]) | {
        node["delivery"].get("adversary"),
        node["delivery"].get("synthesizer"),
    }
    require(
        member is not None and member["id"] in judges,
        "Assigned independent reviewer required",
    )
    assert member is not None
    require(
        member["id"] not in node.get("reviews", {}),
        "Review already recorded; history is immutable",
    )
    role = (
        "synthesizer"
        if member["id"] == node["delivery"].get("synthesizer")
        else "adversary"
        if member["id"] == node["delivery"].get("adversary")
        else "reviewer"
    )
    gate = graph.get("gate_tasks", {}).get(f"{node_id}:{role}:{member['id']}")
    require(
        gate is not None
        and gate["state"] in {"bound", "running", "self_checked"}
        and gate.get("session_id") == actor,
        "Review Task observation required",
    )
    assert gate is not None
    task = session.get(SqlTask, (current_workspace_id(), gate["task_id"]))
    check = session.scalar(
        select(SqlTaskAcceptanceCheck)
        .where(
            SqlTaskAcceptanceCheck.workspace_id == current_workspace_id(),
            SqlTaskAcceptanceCheck.task_id == gate["task_id"],
        )
        .order_by(SqlTaskAcceptanceCheck.seq.desc())
        .limit(1)
    )
    require(task is not None and check is not None, "Current review Task/check required")
    require_snapshot_workspace(json.loads(check.detail).get("delivery", {}), gate["packet"])
    require(
        task.acceptance_kind == check.kind == gate["acceptance"]["kind"]
        and json.loads(task.acceptance_spec) == gate["acceptance"]["spec"]
        and json.loads(check.detail).get("delivery", {}).get("packet_digest")
        == gate["packet"]["digest"],
        "Review acceptance or Task Packet changed",
    )
    review = review_from_check(
        node["candidate"],
        member,
        {
            "id": task.id,
            "state": task.state,
            "attempts": task.attempts,
            "conversation_id": task.conversation_id,
        },
        {
            "id": check.id,
            "attempt": check.attempt,
            "outcome": check.outcome,
            "provenance": check.provenance,
            "detail": json.loads(check.detail),
        },
        verdict=verdict,
        findings=findings,
    )
    node.setdefault("reviews", {})[member["id"]] = review
    gate.update(
        state="review_recorded",
        task_state=task.state,
        attempt=task.attempts,
        check_id=check.id,
        completed_at=task.closed_at,
    )
    if verdict == "rejected":
        lineage = graph["repair_lineages"].setdefault(node_id, {"cycles": 0, "findings": []})
        defects = sorted(
            f["text"].strip().casefold() for f in findings if f["kind"] == "objective"
        )
        if defects:
            signature = content_digest(defects)
            if signature in lineage.get("defect_signatures", []):
                graph.update(
                    paused=True, blocked_reason="repeated_defect_requires_stronger_replan"
                )
            lineage.setdefault("defect_signatures", []).append(signature)
        lineage["cycles"] += 1
        lineage["findings"].append(review)
        node.update(state="rejected", reason="bounded_repair_required")
        writer_task = session.get(SqlTask, (current_workspace_id(), node["task_id"]))
        record_unsuccessful_observation(graph, node, writer_task, "rejected")
        if lineage.get("repair_attempts", 0) >= 2:
            graph.update(paused=True, blocked_reason="repair_bound_exhausted")
    elif all(
        node.get("reviews", {}).get(m, {}).get("verdict") == "passed"
        for m in judges - {None, node["delivery"].get("synthesizer")}
    ):
        synthesizer = node["delivery"].get("synthesizer")
        if synthesizer and synthesizer not in node["reviews"]:
            create_gate_task(session, graph, node, synthesizer, "synthesizer")
            return
        node["state"] = "integration_queued"
        graph["integration_queue"].append(
            {
                "id": uuid4().hex,
                "node_id": node_id,
                "candidate_revision": node["candidate"]["revision"],
                "candidate_digest": node["candidate"]["artifact_digest"],
                "expected_base": graph.get(
                    "canonical_revision", graph["contract"]["canonical_base"]
                ),
                "owner": graph["contract"]["integration_owner"],
                "state": "queued",
                "queued_at": time.time(),
            }
        )
    graph["events"].append(
        {
            "kind": "review_recorded",
            "node_id": node_id,
            "at": time.time(),
            "reviewer_id": member["id"],
            "verdict": verdict,
        }
    )


def prepare_next_integration(session, graph: dict) -> None:
    """Persist a single integration consumer; restart cannot create another one."""
    if graph.get("integration_active") or graph["paused"]:
        return
    item = next((item for item in graph["integration_queue"] if item["state"] == "queued"), None)
    if item is None:
        return
    gate = create_gate_task(
        session, graph, graph["nodes"][item["node_id"]], item["owner"], "integrator"
    )
    item.update(
        state="claimed", task_id=gate["task_id"], expected_base=gate["packet"]["canonical_base"]
    )
    graph["integration_active"] = item["id"]


def advance_gate(session, graph: dict, gate: dict) -> None:
    from omnigent.orchestration.adaptive_delivery import require

    role = gate["role"]
    if role in {"reviewer", "adversary", "synthesizer"}:
        return
    node = graph["nodes"][gate["source_node_id"]]
    observation = gate["observation"]
    if role == "integration_repair":
        from copy import deepcopy

        graph.setdefault("task_history", []).append(deepcopy(node))
        for key, old in list(graph["gate_tasks"].items()):
            if old["source_node_id"] == node["id"] and old is not gate:
                graph["task_history"].append(deepcopy(old))
                del graph["gate_tasks"][key]
        # The repair writer becomes the candidate owner. The new exact digest
        # must pass a fresh independent quorum before another integration claim.
        node.update(
            task_id=gate["task_id"],
            member_id=gate["member_id"],
            packet=deepcopy(gate["packet"]),
            session_id=gate["session_id"],
            acceptance=deepcopy(gate["acceptance"]),
            state="self_checked",
            reviews={},
            check_id=gate["check_id"],
            attempt=gate["attempt"],
            claimed_at=gate["claimed_at"],
        )
        node["candidate"] = {
            **deepcopy(observation),
            "task_id": gate["task_id"],
            "attempt": gate["attempt"],
            "writer_id": gate["member_id"],
            "writer_session_id": gate["session_id"],
            "check_id": gate["check_id"],
            "node_id": node["id"],
        }
        node.pop("terminal_observation_recorded", None)
        node["delivery"]["write_scope"] = deepcopy(gate["packet"]["write_scope"])
        node["delivery"]["artifact_scope"] = deepcopy(gate["packet"]["artifact_scope"])
        node["authority_scope"] = gate["packet"]["scope"]
        graph.pop("integration_active", None)
        for member in node["delivery"]["reviewers"]:
            create_gate_task(session, graph, node, member, "reviewer")
        if node["delivery"].get("adversary"):
            create_gate_task(session, graph, node, node["delivery"]["adversary"], "adversary")
    elif role == "integrator":
        node.update(state="integrated", integrated_revision=observation["revision"])
        graph["staging_revision"] = observation["revision"]
        item = next(
            i for i in graph["integration_queue"] if i["id"] == graph["integration_active"]
        )
        item.update(state="integrated", revision=observation["revision"])
        milestone = next(
            m for m in graph["contract"]["milestones"] if m["id"] == node["delivery"]["milestone"]
        )
        if all(
            graph["nodes"][key]["state"] in {"integrated", "accepted"}
            for key in milestone["nodes"]
        ):
            create_gate_task(session, graph, node, node["delivery"]["qa_member"], "qa")
        else:
            graph.pop("integration_active", None)
    elif role == "qa":
        require(
            observation["revision"] == gate["packet"]["candidate_revision"],
            "QA integrated revision changed",
        )
        checks = observation.get("quality_checks", {})
        required = {predicate["id"] for predicate in gate["packet"]["quality_floor"]}
        require(
            required <= checks.keys()
            and all(
                checks[key].get("outcome") == "passed"
                and checks[key].get("provenance") == "platform_observed"
                for key in required
            ),
            "Mandatory quality floor failed or lacks observation",
        )
        node["qa_evidence"] = {
            "task_id": gate["task_id"],
            "check_id": gate["check_id"],
            "revision": observation["revision"],
        }
        create_gate_task(session, graph, node, graph["contract"]["integration_owner"], "promoter")
    elif role == "promoter":
        require_promotion_evidence(session, graph, gate)
        require(
            observation["revision"]
            == node.get("qa_evidence", {}).get("revision")
            == gate["packet"]["candidate_revision"],
            "Promotion does not match independent product acceptance",
        )
        milestone = next(
            m for m in graph["contract"]["milestones"] if m["id"] == gate["packet"]["milestone"]
        )
        graph["accepted_milestones"].append(milestone["id"])
        graph.update(
            accepted_digest=observation["revision"],
            canonical_revision=observation["revision"],
            accepted_at=time.time(),
        )
        for key in milestone["nodes"]:
            accepted = graph["nodes"][key]
            accepted.update(
                state="accepted",
                accepted_digest=observation["revision"],
                accepted_attempt=accepted["attempt"],
            )
            graph["observations"].append(
                {
                    "source": "platform_observed",
                    "task_id": accepted["task_id"],
                    "attempt": accepted["attempt"],
                    "artifact_digest": accepted["candidate"]["artifact_digest"],
                    "member_id": accepted["member_id"],
                    "capability": accepted["delivery"]["capability"],
                    "risk": accepted["delivery"]["risk"],
                    "environment": graph["contract"]["environment"],
                    "stratum": "current",
                    "quality_pass": True,
                    "accepted": True,
                    "duration_s": graph["accepted_at"] - accepted["claimed_at"],
                }
            )
        graph["time_to_accepted_s"] = graph["accepted_at"] - graph["started_at"]
        graph.setdefault("time_to_first_accepted_s", graph["time_to_accepted_s"])
        graph.pop("integration_active", None)
        refresh_future_packets(session, graph)
    gate["state"] = "completed"
    graph["events"].append(
        {
            "kind": role + "_completed",
            "node_id": node["id"],
            "at": time.time(),
            "revision": observation["revision"],
        }
    )


def require_promotion_evidence(session, graph: dict, gate: dict) -> None:
    """Recheck current immutable Tasks immediately before and after the canonical CAS."""
    from sqlalchemy import select

    from omnigent.db.db_models import SqlTaskAcceptanceCheck
    from omnigent.orchestration.adaptive_delivery import require

    node = graph["nodes"][gate["source_node_id"]]
    require(bool(graph.get("integration_active")), "Durable integration claim required")
    require(
        gate["member_id"] == graph["contract"]["integration_owner"], "Integration owner changed"
    )
    milestone = next(
        m for m in graph["contract"]["milestones"] if m["id"] == gate["packet"]["milestone"]
    )
    facts = [node.get("qa_evidence", {})]
    for key in milestone["nodes"]:
        source = graph["nodes"][key]
        require(
            source["state"] in {"integrated", "accepted"}, "Milestone still has unintegrated work"
        )
        facts.append(source.get("candidate", {}))
        judges = set(source["delivery"]["reviewers"]) | {
            source["delivery"].get("synthesizer"),
            source["delivery"].get("adversary"),
        }
        for judge in judges - {None}:
            review = source.get("reviews", {}).get(judge, {})
            require(review.get("verdict") == "passed", "Full independent quorum required")
            facts.append(review)
    for fact in facts:
        require(
            bool(fact.get("task_id")) and bool(fact.get("check_id")),
            "Current gate evidence required",
        )
        task = session.get(SqlTask, (current_workspace_id(), fact["task_id"]))
        check = session.scalar(
            select(SqlTaskAcceptanceCheck)
            .where(
                SqlTaskAcceptanceCheck.workspace_id == current_workspace_id(),
                SqlTaskAcceptanceCheck.task_id == fact["task_id"],
            )
            .order_by(SqlTaskAcceptanceCheck.seq.desc())
            .limit(1)
        )
        require(
            task is not None
            and check is not None
            and task.state == "succeeded"
            and check.id == fact["check_id"]
            and check.attempt == task.attempts
            and check.outcome == "passed"
            and check.provenance == "platform_observed",
            "Promotion evidence is stale or unobserved",
        )


def refresh_future_packets(
    session,
    graph: dict,
    *,
    replace_terminal: set[str] | None = None,
    assignments: dict[str, tuple[str, str]] | None = None,
) -> None:
    """Replace unstarted Tasks at a safe checkpoint; old packets remain immutable."""
    from copy import deepcopy

    from omnigent.orchestration.adaptive_delivery import make_packet

    pending = [n for n in graph["nodes"].values() if n["state"] == "queued"]
    if not pending:
        return
    graph["graph_version"] += 1
    for node in pending:
        old = session.get(SqlTask, (current_workspace_id(), node["task_id"]))
        replacement = (
            old is not None
            and old.id in (replace_terminal or ())
            and old.state in {"failed", "succeeded", "abandoned"}
        )
        if old is None or (
            not replacement and (old.state != "ready" or old.attempts or old.conversation_id)
        ):
            raise ValueError("Unstarted delivery Task changed; reconcile required")
        graph.setdefault("task_history", []).append(deepcopy(node))
        if assignments and node["id"] in assignments:
            node["member_id"], node["authority_scope"] = assignments[node["id"]]
        if not replacement:
            from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore

            SqlAlchemyTaskStore("", engine=session.get_bind())._transition_row(
                session, old, "abandoned", terminal_reason="Superseded before dispatch", now=None
            )
        node["acceptance"]["spec"].pop("delivery_packet", None)
        node["task_id"] = uuid4().hex
        session.add(
            SqlTask(
                id=node["task_id"],
                goal=node["input"],
                acceptance_kind=node["acceptance"]["kind"],
                acceptance_spec=json.dumps(node["acceptance"]["spec"]),
                state="ready",
                attempts=0,
                max_attempts=1,
                conversation_id=None,
                parent_task_id=graph["parent_task_id"],
                terminal_reason=None,
                created_at=int(time.time()),
                updated_at=int(time.time()),
                closed_at=None,
                created_by=None,
            )
        )
        session.flush()
        node["packet"] = make_packet(graph, node)
        bind_packet_acceptance(session, node)
