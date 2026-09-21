"""Project DAG and durable task identities share the governance transaction."""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from copy import deepcopy
from uuid import uuid4

from sqlalchemy import select, text

from omnigent.db.db_models import SqlTask, SqlTaskAcceptanceCheck, current_workspace_id
from omnigent.db.project_governance_models import SqlProjectGovernance
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker
from omnigent.orchestration.project_governance import GovernanceError, transition
from omnigent.orchestration.project_work_queue import (
    ACTIVE_STATES,
    QueueError,
    all_queue_nodes,
    compile_graph,
    ready_nodes,
)
from omnigent.stores.project_governance_store import ProjectGovernanceStore
from omnigent.stores.project_monitor import ProjectMonitorStore


def bind_queue_tasks(session, state: dict, storage_location: str) -> None:
    """Attach/start queued Tasks inside the same transaction as verified child binding."""
    from omnigent.stores.project_governance_store import GovernanceConflict
    from omnigent.stores.task_store import TaskRefusal
    from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore

    graph = state["work_queue"]
    for node in all_queue_nodes(graph).values():
        if node["state"] not in {"claimed", "launching", "uncertain"}:
            continue
        reservation = state["reservations"].get(node["reservation_id"], {})
        if reservation.get("status") != "bound":
            continue
        child = reservation.get("session_id")
        if (
            not child
            or reservation.get("task_id") != node["task_id"]
            or reservation.get("queue_id") != graph["id"]
        ):
            raise GovernanceConflict("Queue reservation binding changed")
        task = session.get(SqlTask, (current_workspace_id(), node["task_id"]))
        if task is None or task.state != "ready" or task.conversation_id is not None:
            raise GovernanceConflict("Queue task was already bound or changed")
        task.conversation_id = child
        session.flush()
        try:
            SqlAlchemyTaskStore(storage_location)._transition_row(
                session,
                task,
                "running",
                terminal_reason=None,
                now=None,
            )
        except TaskRefusal as exc:
            raise GovernanceConflict("Queue task admission refused") from exc
        node.update(state="bound", session_id=child, started_at=time.time())


class ProjectWorkQueueStore:
    def __init__(self, storage_location: str) -> None:
        self.governance = ProjectGovernanceStore(storage_location)
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.project_work_queue"
        )

    @contextmanager
    def _locked(self, root: str):
        with self._session("write") as session:
            if self._engine.dialect.name == "sqlite":
                session.execute(text("BEGIN IMMEDIATE"))
            row = session.scalar(
                select(SqlProjectGovernance)
                .where(
                    SqlProjectGovernance.workspace_id == current_workspace_id(),
                    SqlProjectGovernance.root_session_id == root,
                )
                .with_for_update()
            )
            if row is None:
                raise QueueError("Only the project chair may operate its queue")
            yield session, row, json.loads(row.state)

    @staticmethod
    def _save(row, state: dict) -> None:
        from sqlalchemy.orm import object_session

        from omnigent.stores.capability_observations import enrich_observations

        enrich_observations(object_session(row), state)
        row.revision = state["revision"]
        row.state = json.dumps(state, allow_nan=False)

    def read(self, root: str, queue_id: str | None = None) -> dict | None:
        state = self.governance.get_for_session(root)
        if state is None or state["root_session_id"] != root:
            raise QueueError("Only the project chair may read its queue")
        graph = state.get("work_queue")
        if queue_id is None or (graph and graph["id"] == queue_id):
            return graph
        return next((g for g in state.get("queue_history", []) if g["id"] == queue_id), None)

    def propose(self, root: str, contract: dict, nodes: list, *, expected_revision: int) -> dict:
        from omnigent.orchestration.adaptive_delivery import compile_delivery, content_digest

        with self._locked(root) as (_, row, state):
            if type(expected_revision) is not int or expected_revision != state["revision"]:
                raise QueueError("Stale project revision")
            graph = state.get("work_queue")
            if graph and (
                not graph["paused"]
                or any(n["state"] in ACTIVE_STATES for n in all_queue_nodes(graph).values())
            ):
                raise QueueError("Pause and reconcile active work before proposing graph changes")
            compiled = compile_delivery(contract, nodes, state["members"])
            prior = graph or next(iter(reversed(state.get("queue_history", []))), {})
            old_nodes = prior.get("nodes", {})
            fields = ("member_id", "priority", "depends_on", "delivery")
            changes = [
                {
                    "node_id": key,
                    "before": {k: old_nodes.get(key, {}).get(k) for k in fields},
                    "after": {k: compiled["nodes"].get(key, {}).get(k) for k in fields},
                }
                for key in sorted(old_nodes.keys() | compiled["nodes"].keys())
                if any(
                    old_nodes.get(key, {}).get(k) != compiled["nodes"].get(key, {}).get(k)
                    for k in fields
                )
            ]
            proposal = {
                "request_digest": content_digest({"contract": contract, "nodes": nodes}),
                "outcome": contract["outcome"],
                "contract_version": contract["version"],
                "changes": changes,
                "created_at": time.time(),
            }
            if state.get("delivery_proposal"):
                state.setdefault("delivery_proposal_history", []).append(
                    {**state["delivery_proposal"], "status": "superseded"}
                )
            state["delivery_proposal"] = proposal
            state["revision"] += 1
            self._save(row, state)
            return deepcopy(proposal)

    def reject_proposal(self, root: str, *, expected_revision: int) -> None:
        with self._locked(root) as (_, row, state):
            if type(expected_revision) is not int or expected_revision != state["revision"]:
                raise QueueError("Stale project revision")
            proposal = state.pop("delivery_proposal", None)
            if proposal is None:
                raise QueueError("No graph proposal to reject")
            state.setdefault("delivery_proposal_history", []).append(
                {**proposal, "status": "rejected"}
            )
            state["revision"] += 1
            self._save(row, state)

    def repair(self, root: str, node_id: str, instruction: str, *, expected_revision: int) -> dict:
        from omnigent.stores.adaptive_replanning import repair

        with self._locked(root) as (session, row, state):
            if type(expected_revision) is not int or expected_revision != state["revision"]:
                raise QueueError("Stale project revision")
            repair(session, state, node_id, instruction)
            state["revision"] += 1
            self._save(row, state)
            return deepcopy(state["work_queue"])

    def integration_repair(self, root: str, node_id: str, *, expected_revision: int) -> dict:
        from omnigent.stores.adaptive_replanning import integration_repair

        with self._locked(root) as (session, row, state):
            if type(expected_revision) is not int or expected_revision != state["revision"]:
                raise QueueError("Stale project revision")
            integration_repair(session, state, node_id)
            state["revision"] += 1
            self._save(row, state)
            return deepcopy(state["work_queue"])

    def reconcile(self, root: str, node_id: str, *, expected_revision: int) -> dict:
        from omnigent.stores.adaptive_reconciliation import propose

        with self._locked(root) as (session, row, state):
            if type(expected_revision) is not int or expected_revision != state["revision"]:
                raise QueueError("Stale project revision")
            propose(session, state.get("work_queue"), state, node_id)
            state["revision"] += 1
            self._save(row, state)
            return deepcopy(state["work_queue"])

    def publish(
        self, root: str, nodes: list, *, expected_revision: int, contract: dict | None = None
    ) -> dict:
        with self._locked(root) as (session, row, state):
            if type(expected_revision) is not int or expected_revision != state["revision"]:
                raise QueueError("Stale project revision")
            if state["phase"] != "ready":
                raise QueueError("An accepted council decision is required")
            if state.get("work_queue") is not None:
                raise QueueError("Retire the existing queue before publishing a replacement")
            if state.get("delivery_protocol") == 2 and contract is None:
                raise QueueError("New project deliveries require an Outcome Contract and v2 graph")
            proposal = state.get("delivery_proposal")
            if proposal or (state.get("delivery_protocol") == 2 and state.get("queue_history")):
                from omnigent.orchestration.adaptive_delivery import content_digest

                if not proposal or proposal["request_digest"] != content_digest(
                    {"contract": contract, "nodes": nodes}
                ):
                    raise QueueError(
                        "Publish the exact visible graph proposal; "
                        "a rejected proposal cannot be applied"
                    )
            if contract is not None:
                from omnigent.orchestration.adaptive_delivery import compile_delivery
                from omnigent.orchestration.delivery_protocol import (
                    names_production,
                    protocol_failure_detail,
                    validate_delivery_protocol,
                )

                if names_production(contract.get("environment")):
                    # The deploy command and the server access are decided
                    # here or discovered at the end, which is where they
                    # were discovered the time this rule came from.
                    ok, codes, details = validate_delivery_protocol(
                        state.get("passport", {}).get("delivery_protocol")
                    )
                    if not ok:
                        raise QueueError(
                            "A production delivery requires a valid delivery protocol on the "
                            "project passport: " + protocol_failure_detail(codes, details)
                        )
                graph = compile_delivery(contract, nodes, state["members"])
                # Exclusive platform integration is a separate phase; the owner's
                # normal writer scope must remain disjoint from other writers.
                graph["integration_authority_scope"] = "."
            else:
                graph = compile_graph(
                    nodes,
                    {member["id"] for member in state["members"] if member["role"] == "worker"},
                    member_scopes={
                        member["id"]: member.get("scope", "") for member in state["members"]
                    },
                )
            parents = list(
                session.scalars(
                    select(SqlTask.id)
                    .where(
                        SqlTask.workspace_id == current_workspace_id(),
                        SqlTask.conversation_id == root,
                        SqlTask.state == "running",
                    )
                    .limit(2)
                    .with_for_update()
                )
            )
            if contract is not None:
                if parents:
                    from omnigent.stores.adaptive_replanning import inherit_revision

                    inherit_revision(state, graph, parents, root)
                else:
                    from omnigent.stores.adaptive_delivery import freeze_parent

                    parents = [
                        freeze_parent(session, graph, root, self.governance.storage_location)
                    ]
            elif len(parents) != 1:
                raise QueueError("One running project Task is required before queue publication")
            stamp = int(time.time())
            graph.update(id=uuid4().hex, parent_task_id=parents[0])
            if proposal:
                state.setdefault("delivery_proposal_history", []).append(
                    {**proposal, "status": "applied"}
                )
                state.pop("delivery_proposal", None)
            for node in graph["nodes"].values():
                task_id = uuid4().hex
                node["task_id"] = task_id
                # compile_graph applies the same acceptance validator as TaskStore's
                # draft->ready gate. No execution, check or success is asserted here.
                session.add(
                    SqlTask(
                        id=task_id,
                        goal=node["input"],
                        acceptance_kind=node["acceptance"]["kind"],
                        acceptance_spec=json.dumps(node["acceptance"]["spec"], sort_keys=True),
                        state="ready",
                        attempts=0,
                        max_attempts=1,
                        conversation_id=None,
                        parent_task_id=parents[0],
                        terminal_reason=None,
                        created_at=stamp,
                        updated_at=stamp,
                        closed_at=None,
                        created_by=None,
                    )
                )
            if contract is not None:
                from omnigent.stores.adaptive_delivery import freeze_packets

                freeze_packets(graph, session=session)
            state["work_queue"] = graph
            state["revision"] += 1
            state["_write_versions"]["barrier"] = state["revision"]
            self._save(row, state)
            # A published queue is durably observable from this moment, in the
            # same transaction: monitoring must not depend on an owner profile
            # happening to list the project.
            ProjectMonitorStore.upsert_enabled_row(session, root)
            return deepcopy(graph)

    def claim(self, root: str) -> dict | None:
        """Reserve the existing governance seat and queue item together, before launch."""
        with self._locked(root) as (session, row, state):
            graph = state.get("work_queue")
            if graph is None:
                raise QueueError("Project has no queue")
            deadline = state.get("timing", {}).get("deadline_at")
            if graph.get("version") == 2:
                bound = graph["started_at"] + graph["contract"]["budget"]["deadline_seconds"]
                deadline = min(deadline, bound) if deadline is not None else bound
            if deadline is not None and time.time() >= deadline:
                if graph.get("blocked_reason") != "project_deadline_expired":
                    graph["blocked_reason"] = "project_deadline_expired"
                    state["revision"] += 1
                    self._save(row, state)
                return None
            parent = session.get(SqlTask, (current_workspace_id(), graph["parent_task_id"]))
            if parent is None or parent.state != "running":
                raise QueueError("Project Task is no longer running")
            occupied = {
                r["member_id"] for r in state["reservations"].values() if r["status"] != "released"
            }
            previous = deepcopy(graph)
            if graph.get("version") == 2:
                from omnigent.stores.adaptive_delivery import prepare_next_integration

                if not graph["paused"]:
                    from omnigent.orchestration.delivery_scheduler import propose_routes
                    from omnigent.stores.adaptive_delivery import refresh_future_packets

                    choices = propose_routes(
                        graph, state.get("capability_ledger", []), state["members"]
                    )
                    if choices:
                        roster = {m["id"]: m for m in state["members"]}
                        for key, member in choices.items():
                            graph["events"].append(
                                {
                                    "kind": "future_route_selected",
                                    "node_id": key,
                                    "previous_member": graph["nodes"][key]["member_id"],
                                    "member_id": member,
                                    "at": time.time(),
                                }
                            )
                        refresh_future_packets(
                            session,
                            graph,
                            assignments={
                                key: (member, roster[member]["scope"])
                                for key, member in choices.items()
                            },
                        )
                prepare_next_integration(session, graph)
            from omnigent.orchestration.decision_registry import blocking_decisions

            blocked = blocking_decisions(state.get("decisions"))
            candidates = ready_nodes(graph, occupied_members=occupied, blocked_nodes=blocked)
            if graph.get("version") == 2:
                from omnigent.orchestration.delivery_scheduler import schedule

                decision = schedule(
                    graph,
                    state.get("capability_ledger", graph["observations"]),
                    state["members"],
                    occupied_members=occupied,
                )
                graph["forecast"] = decision["forecast"]
                graph["scheduling"] = decision
                stage_ready = [
                    key
                    for key, node in graph.get("gate_tasks", {}).items()
                    if not graph["paused"]
                    and node["state"] == "queued"
                    and node["member_id"] not in occupied
                ]
                candidates = [*stage_ready, *decision["ready"]]
            if blocked:
                # The adaptive scheduler picks from the same graph and knows
                # nothing about external questions; one filter covers both.
                candidates = [key for key in candidates if key not in blocked]
            for key in candidates:
                node = all_queue_nodes(graph)[key]
                if graph.get("version") == 2:
                    from omnigent.orchestration.project_work_queue import queue_assignment

                    queue_assignment(node)
                    node["canary"] = key in graph["scheduling"]["canary"]
                task = session.get(SqlTask, (current_workspace_id(), node["task_id"]))
                if task is None or task.state != "ready" or task.conversation_id is not None:
                    raise QueueError("Queued Task identity or readiness changed")
                reservation_id = uuid4().hex
                try:
                    updated = transition(
                        state,
                        root,
                        "reserve",
                        {
                            "member_id": node["member_id"],
                            "reservation_id": reservation_id,
                        },
                    )
                except GovernanceError as exc:
                    # A full account or overlapping member does not stall an
                    # unrelated ready member. The actual admission kernel decides.
                    node["reason"] = str(exc)[:300]
                    continue
                claimed = all_queue_nodes(updated["work_queue"])[key]
                claimed.pop("reason", None)
                claimed.update(
                    state="claimed", reservation_id=reservation_id, claimed_at=time.time()
                )
                updated["reservations"][reservation_id].update(
                    queue_node_id=key,
                    queue_id=graph["id"],
                    task_id=node["task_id"],
                )
                self._save(row, updated)
                return deepcopy(claimed)
            if graph != previous:
                state["revision"] += 1
                self._save(row, state)
            return None

    def rebind_member(
        self, root: str, node_id: str, *, member_id: str, expected_task_id: str, reason: str
    ) -> dict:
        """Move a still-dispatchable node to another seat, keeping its Task.

        Only a ``queued`` node may move, and only onto a member holding no
        active reservation: a claimed, launched or bound node owns a child
        and a running Task, and reassigning it would strand both. The Task
        identity and the frozen packet are unchanged — this rewrites who
        answers, never what was asked.

        :param root: Project root session.
        :param node_id: Queue node to reassign.
        :param member_id: Roster member taking the assignment.
        :param expected_task_id: The Task the node must still own.
        :param reason: Why the seat moved, recorded on the node.
        :returns: The reassigned node.
        :raises QueueError: When the node, Task or member changed.
        """
        with self._locked(root) as (session, row, state):
            graph = state.get("work_queue")
            if graph is None:
                raise QueueError("Project has no queue")
            node = graph["nodes"].get(node_id)
            if node is None or node["state"] != "queued":
                raise QueueError("Only a queued node may be reassigned")
            if node["task_id"] != expected_task_id:
                raise QueueError("Queued Task identity changed; reconcile before reassignment")
            member = next((m for m in state["members"] if m["id"] == member_id), None)
            if member is None or member["id"] == node["member_id"]:
                raise QueueError("Unknown or unchanged reassignment target")
            if any(
                r["member_id"] == member_id and r["status"] != "released"
                for r in state["reservations"].values()
            ):
                raise QueueError("Reassignment target already holds an active reservation")
            task = session.get(SqlTask, (current_workspace_id(), node["task_id"]))
            if task is None or task.state != "ready" or task.conversation_id is not None:
                raise QueueError("Queued Task is no longer dispatchable")
            node.update(
                member_id=member_id,
                failover_from=node["member_id"],
                failover_reason=reason,
                # Keep the selection pinned to the seat that will answer, so
                # model verification cannot report a mismatch it caused itself.
                model=member.get("model"),
            )
            node.pop("reason", None)
            if graph.get("version") == 2:
                graph["events"].append(
                    {
                        "kind": "quota_failover",
                        "node_id": node_id,
                        "previous_member": node["failover_from"],
                        "member_id": member_id,
                        "reason": reason,
                        "at": time.time(),
                    }
                )
            state["revision"] += 1
            self._save(row, state)
            return deepcopy(node)

    def begin(self, root: str, reservation_id: str) -> dict:
        """Consume a claim once; a retry cannot start another child or replay input."""
        with self._locked(root) as (_, row, state):
            graph = state.get("work_queue")
            if graph is None or graph["paused"]:
                raise QueueError("Queue is absent or paused")
            reservation = state["reservations"].get(reservation_id)
            node = next(
                (
                    n
                    for n in all_queue_nodes(graph).values()
                    if n.get("reservation_id") == reservation_id
                ),
                None,
            )
            if (
                node is None
                or node["state"] != "claimed"
                or reservation is None
                or reservation["status"] != "reserved"
            ):
                raise QueueError("Claim was already consumed or changed; reconcile, do not replay")
            node["state"] = "launching"
            node["launch_started_at"] = time.time()
            state["revision"] += 1
            self._save(row, state)
            return deepcopy(state)

    def pause(self, root: str, paused: bool) -> dict:
        if type(paused) is not bool:
            raise QueueError("paused must be boolean")
        with self._locked(root) as (_, row, state):
            graph = state.get("work_queue")
            if graph is None:
                raise QueueError("Project has no queue")
            if graph["paused"] != paused:
                graph["paused"] = paused
                state["revision"] += 1
                self._save(row, state)
            return deepcopy(graph)

    def submit_review(
        self, root: str, actor: str, node_id: str, *, verdict: str, findings: list
    ) -> dict:
        from omnigent.stores.adaptive_delivery import submit_review

        with self._locked(root) as (session, row, state):
            submit_review(session, state, actor, node_id, verdict=verdict, findings=findings)
            state["revision"] += 1
            self._save(row, state)
            return deepcopy(state["work_queue"])

    def retire(self, root: str) -> dict:
        """Retain the old graph and cancel only tasks which never started."""
        from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore

        with self._locked(root) as (session, row, state):
            graph = state.get("work_queue")
            if graph is None:
                raise QueueError("Project has no queue")
            if graph.get("version") == 2 and graph.get("integration_active"):
                raise QueueError("Reconcile the durable integration claim before retiring")
            if len(state.get("queue_history", [])) >= 16:
                raise QueueError(
                    "Project queue history is full; retain it and start a new project"
                )
            for node in all_queue_nodes(graph).values():
                reservation = state["reservations"].get(node.get("reservation_id"), {})
                if (
                    node["state"] in ACTIVE_STATES
                    or reservation.get("status", "released") != "released"
                ):
                    raise QueueError(
                        "Active or uncertain queue work must be reconciled before retirement"
                    )
                task = session.get(SqlTask, (current_workspace_id(), node["task_id"]))
                if task is None:
                    raise QueueError("Queue Task identity changed")
                if (
                    node["state"] == "queued"
                    and task.state == "ready"
                    and task.conversation_id is None
                ):
                    SqlAlchemyTaskStore(self.governance.storage_location)._transition_row(
                        session,
                        task,
                        "abandoned",
                        now=None,
                        terminal_reason="Unstarted queue task cancelled for explicit replanning",
                    )
                    node.update(state="cancelled", reason="plan_retired")
                elif task.state not in {"succeeded", "failed", "abandoned"}:
                    raise QueueError("Open queue Task must be reconciled before retirement")
            graph.update(paused=True, retired_at=time.time())
            state.setdefault("queue_history", []).append(deepcopy(graph))
            state["work_queue"] = None
            state["revision"] += 1
            state["_write_versions"]["barrier"] = state["revision"]
            self._save(row, state)
            return deepcopy(graph)

    def observe(self, root: str) -> dict:
        """Only server-persisted Task evidence can unlock a dependent node."""
        from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore

        with self._locked(root) as (session, row, state):
            graph = state.get("work_queue")
            if graph is None:
                raise QueueError("Project has no queue")
            previous = deepcopy(graph)
            for node in all_queue_nodes(graph).values():
                if node["state"] not in {"claimed", "launching", "bound", "running", "uncertain"}:
                    continue
                task = session.get(SqlTask, (current_workspace_id(), node["task_id"]))
                node["task_state"] = task.state if task is not None else "missing"
                if task is not None and task.closed_at is not None:
                    node["completed_at"] = task.closed_at
                reservation = state["reservations"].get(node.get("reservation_id"), {})
                if reservation.get("status") != "released":
                    if (
                        node["state"] in {"claimed", "launching"}
                        and time.time() - node.get("claimed_at", time.time()) >= 300
                    ):
                        node.update(
                            state="uncertain", reason="launch_observation_missing_do_not_replay"
                        )
                        if graph.get("version") == 2:
                            from omnigent.stores.adaptive_delivery import (
                                record_unsuccessful_observation,
                            )

                            record_unsuccessful_observation(graph, node, task, "uncertain")
                    continue
                if task is None or task.conversation_id != node.get("session_id"):
                    node.update(state="blocked", reason="task_binding_changed")
                    continue
                if task.state == "succeeded":
                    latest = session.scalar(
                        select(SqlTaskAcceptanceCheck)
                        .where(
                            SqlTaskAcceptanceCheck.workspace_id == current_workspace_id(),
                            SqlTaskAcceptanceCheck.task_id == task.id,
                        )
                        .order_by(SqlTaskAcceptanceCheck.seq.desc())
                        .limit(1)
                    )
                    if (
                        latest is not None
                        and latest.outcome == "passed"
                        and latest.provenance == "platform_observed"
                        and latest.attempt == task.attempts
                        and latest.kind == task.acceptance_kind
                        and task.acceptance_kind == node["acceptance"]["kind"]
                        and json.loads(task.acceptance_spec) == node["acceptance"]["spec"]
                    ):
                        if graph.get("version") == 2:
                            from omnigent.stores.adaptive_delivery import observe_delivery_check

                            observe_delivery_check(session, graph, node, task, latest)
                        else:
                            node.update(state="succeeded", check_id=latest.id)
                    else:
                        node.update(state="blocked", reason="unverified_completion")
                else:
                    if task.state not in {"failed", "abandoned"}:
                        SqlAlchemyTaskStore(self.governance.storage_location)._transition_row(
                            session,
                            task,
                            "abandoned",
                            now=None,
                            terminal_reason="Queue dispatch ended without verified completion",
                        )
                    node.update(state="failed", reason="dispatch_ended_without_success")
                if graph.get("version") == 2 and node["state"] in {"failed", "blocked"}:
                    from omnigent.stores.adaptive_delivery import record_unsuccessful_observation

                    record_unsuccessful_observation(graph, node, task, node["state"])
                    if node.get("role"):
                        graph.update(
                            paused=True,
                            blocked_reason=f"{node['role']}_failed_requires_reconciliation",
                        )
            for node in graph["nodes"].values():
                if node["state"] == "queued" and any(
                    graph["nodes"][key]["state"] in {"failed", "blocked", "cancelled"}
                    for key in node["depends_on"]
                ):
                    node["reason"] = "dependency_failed_replan_required"
            if graph != previous:
                state["revision"] += 1
                self._save(row, state)
            return deepcopy(graph)
