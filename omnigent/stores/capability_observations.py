"""Enrich ledger observations exclusively from durable server-owned execution records."""

import json

from sqlalchemy import select

from omnigent.db.db_models import (
    SqlAdmissionReservation,
    SqlConversation,
    SqlConversationMetadata,
    SqlTask,
    current_workspace_id,
)
from omnigent.orchestration.capability_ledger import route_stratum


def enrich_observations(session, state):
    graph = state.get("work_queue")
    if not graph or graph.get("version") != 2:
        return
    ledger = state.setdefault("capability_ledger", [])
    known = {(o["task_id"], o["attempt"], o.get("terminal_state"), o["accepted"]) for o in ledger}
    members = {m["id"]: m for m in state["members"]}
    for event in graph["observations"]:
        if event.get("execution_recorded"):
            continue
        task = session.get(SqlTask, (current_workspace_id(), event["task_id"]))
        child = task.conversation_id if task is not None else None
        conversation = (
            session.get(SqlConversation, (current_workspace_id(), child)) if child else None
        )
        metadata = (
            session.get(SqlConversationMetadata, (current_workspace_id(), child))
            if child
            else None
        )
        lease = (
            session.scalar(
                select(SqlAdmissionReservation)
                .where(
                    SqlAdmissionReservation.workspace_id == current_workspace_id(),
                    SqlAdmissionReservation.child_session_id == child,
                )
                .order_by(SqlAdmissionReservation.created_at.desc())
                .limit(1)
            )
            if child
            else None
        )
        selection = json.loads(conversation.session_overrides or "{}") if conversation else {}
        usage = json.loads(metadata.session_usage or "{}") if metadata else {}
        member = members.get(event["member_id"], {})
        model = selection.get("reported_model")
        event.update(
            execution_recorded=True,
            observed_model=model,
            model_observation_source=selection.get("model_observation_source"),
            route=lease.agent_name if lease else None,
            provider_family=lease.provider_family if lease else None,
            account_identity_available=lease is not None,
            harness=member.get("harness"),
            cost_usd=usage.get("total_cost_usd"),
            tokens=usage.get("total_tokens"),
            stratum=route_stratum(model, member.get("harness"), graph["contract"]["environment"]),
        )
        for node in graph["nodes"].values():
            if node["task_id"] == event["task_id"]:
                node.update(route=event["route"], observed_model=model)
        key = (event["task_id"], event["attempt"], event.get("terminal_state"), event["accepted"])
        if key not in known:
            ledger.append(dict(event))
            known.add(key)
