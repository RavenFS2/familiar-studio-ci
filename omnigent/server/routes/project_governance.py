"""Session-authorized project organization and chat presentation state."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from omnigent.orchestration.project_governance import DISPATCH_ACTIONS, MEMBER_SUBMISSIONS
from omnigent.server.auth import AuthProvider
from omnigent.server.routes._auth_helpers import require_access_and_level, require_user
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.project_governance_store import GovernanceConflict, ProjectGovernanceStore
from omnigent.stores.provider_quota import ProviderQuotaStore

_logger = logging.getLogger(__name__)


class GovernanceRequest(BaseModel):
    """One bounded optimistic transition from the calling session."""

    model_config = ConfigDict(extra="forbid")
    action: str = Field(min_length=1, max_length=32)
    payload: dict[str, Any] = Field(default_factory=dict)
    expected_revision: StrictInt = Field(ge=0)


def _enrich_members(
    payload: dict[str, Any], spec: Any, cooldown_map: Any = None
) -> dict[str, Any]:
    """Replace caller identity claims with pinned root-agent route facts.

    ``cooldown_map`` keeps automatic route selection off a provider lane the
    platform has observed to be rate-limited or quota-exhausted; an explicitly
    pinned route is still honoured.
    """
    from omnigent.orchestration.specializations import SpecializationError
    from omnigent.runtime.project_routes import project_routes
    from omnigent.runtime.specializations import enrich_specialized_member

    routes = project_routes(spec)
    if not routes:
        raise HTTPException(403, "Root agent has no declared worker routes")
    members = payload.get("members")
    if not isinstance(members, list):
        raise HTTPException(422, "members must be a list")
    enriched = []
    for member in members:
        if not isinstance(member, dict):
            raise HTTPException(422, "Invalid project member")
        try:
            member = enrich_specialized_member(member, spec, cooldown_map)
        except SpecializationError as exc:
            raise HTTPException(422, str(exc)) from exc
        if (
            not isinstance(member, dict)
            or not isinstance(member.get("route"), str)
            or member["route"] not in routes
        ):
            raise HTTPException(422, "Unknown root worker route")
        facts = routes[member["route"]]
        enriched.append({**member, **facts})
    return {**payload, "members": enriched}


def _workspace_targets(root: Any, members: list[dict]) -> dict[str, str]:
    """Check local realpath aliases or foreign-host lexical ownership paths."""
    from omnigent.runtime.project_authority import lexical_workspace_target

    workspace = getattr(root, "workspace", None)
    if not isinstance(workspace, str) or not workspace:
        raise HTTPException(422, "Project root needs a workspace before organization starts")
    local = Path(workspace).is_absolute()
    paths = {}
    workers = []
    try:
        root_path = Path(workspace).resolve() if local else None
        for member in members:
            scope = member.get("scope") or "."
            if not isinstance(scope, str) or not isinstance(member.get("id"), str):
                raise ValueError("Invalid member workspace scope")
            target = lexical_workspace_target(workspace, scope)
            if local:
                assert root_path is not None
                resolved = Path(target).resolve()
                if not resolved.is_relative_to(root_path):
                    raise ValueError("Member workspace resolves outside project")
                target = str(resolved)
                if member.get("role") == "worker":
                    if any(
                        scope != "."
                        and old_scope != "."
                        and (resolved.is_relative_to(old) or old.is_relative_to(resolved))
                        for old, old_scope in workers
                    ):
                        raise ValueError("Resolved worker workspace scopes overlap")
                    workers.append((resolved, scope))
            paths[member["id"]] = target
    except (OSError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return paths


def _set_server_timing(updated: dict[str, Any], previous: dict[str, Any] | None = None) -> None:
    """Keep the time budget anchored to its first server-owned timestamp."""
    previous_timing = (previous or {}).get("timing", {})
    now = time.time()
    started_at = previous_timing.get("started_at", now)
    budget = updated["limits"].get("time_budget_seconds")
    updated["timing"] = {
        "started_at": started_at,
        "deadline_at": started_at + budget if budget is not None else None,
        # A new roster reopens the blind round, so the per-seat clock the
        # quorum kernel reads starts now, while the project's own budget
        # keeps the anchor it was given the first time.
        "blind_opened_at": now,
    }


def _capacity_block(state: dict[str, Any]) -> dict[str, Any]:
    """Report free seats from the authoritative state, not the caller's view.

    A member cannot see the work graph — ``view`` strips it — but it is
    exactly the member deciding whether to wait, so the counts are
    computed before filtering and attached afterwards.
    """
    from omnigent.orchestration.scope_parallelism import capacity

    return capacity(state, state.get("work_queue"))


def create_project_governance_router(
    store: ProjectGovernanceStore,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    is_jarvis_project: Callable[[str], bool] | None = None,
    notify_project_event: Callable[[str, str, str, str], Any] | None = None,
) -> APIRouter:
    """Build governance endpoints using the existing session ACL boundary."""
    router = APIRouter()

    async def authorized(request: Request, session_id: str, level: int) -> Any:
        user = require_user(request, auth_provider)
        access = await require_access_and_level(
            user, session_id, level, permission_store, conversation_store
        )
        conv = access.conversation or await asyncio.to_thread(
            conversation_store.get_conversation, session_id
        )
        if conv is None:
            raise HTTPException(404, "Session not found")
        return conv

    def filtered(state: dict[str, Any], actor: str) -> dict[str, Any]:
        from omnigent.orchestration.project_governance import GovernanceError, view

        try:
            return view(state, actor)
        except GovernanceError as exc:
            raise HTTPException(403, str(exc)) from exc

    async def managed_state(conv: Any) -> dict[str, Any] | None:
        state = await asyncio.to_thread(store.get_for_session, conv.id)
        if state is None and conv.root_conversation_id != conv.id:
            state = await asyncio.to_thread(store.get_for_session, conv.root_conversation_id)
        if state is not None:
            # Unbound and retired descendants never revert to unmanaged access.
            filtered(state, conv.id)
        return state

    @router.get("/project-governance/{session_id}")
    async def get_state(request: Request, session_id: str) -> dict[str, Any] | None:
        conv = await authorized(request, session_id, 1)
        state = await managed_state(conv)
        if state is None:
            return None
        result = filtered(state, conv.id)
        ids = [member["session_id"] for member in result["members"] if member.get("session_id")]
        conversations = await asyncio.to_thread(conversation_store.get_conversations, ids)
        result["server_time"] = time.time()
        result["capacity"] = _capacity_block(state)
        result["member_runtime"] = {
            member["id"]: {
                "session_id": member.get("session_id"),
                "status": getattr(conversations.get(member.get("session_id")), "live_status", None)
                or "unknown",
            }
            for member in result["members"]
        }
        return result

    @router.post("/project-governance/{session_id}")
    async def manage(request: Request, session_id: str, body: GovernanceRequest) -> dict[str, Any]:
        conv = await authorized(request, session_id, 2)
        if len(json.dumps(body.payload)) > 256_000:
            raise HTTPException(422, "Governance payload too large")
        state = await managed_state(conv)
        action, payload = body.action, dict(body.payload)
        if action.startswith("monitor_"):
            from omnigent.server.project_monitor_control import manage_monitor

            return await manage_monitor(store, conversation_store, conv, state, action, payload)
        if action.startswith("queue_"):
            from omnigent.server.emergency_stop import EmergencyStopError, require_tree_running
            from omnigent.server.project_work_queue import manage_queue

            if action == "queue_publish" and isinstance(payload.get("contract"), dict):
                from omnigent.runtime.project_authority import lexical_workspace_target

                try:
                    actual = lexical_workspace_target(conv.workspace, ".")
                    proposed = lexical_workspace_target(
                        payload["contract"].get("canonical_workspace", ""), "."
                    )
                except (ValueError, TypeError) as exc:
                    raise HTTPException(422, "Invalid canonical workspace") from exc
                if actual != proposed:
                    raise HTTPException(
                        403, "Outcome Contract canonical workspace differs from project"
                    )

            if action in {
                "queue_publish",
                "queue_claim",
                "queue_begin",
                "queue_execution_context",
            }:
                try:
                    await asyncio.to_thread(require_tree_running, conversation_store, conv.id)
                except EmergencyStopError as exc:
                    raise HTTPException(409, "Project is stopped") from exc

            return await manage_queue(
                store, conv.id, state, action, payload, body.expected_revision
            )
        if action == "reserve" and state and state.get("work_queue"):
            if any(
                n["member_id"] == payload.get("member_id")
                and n["state"]
                in {"queued", "claimed", "launching", "bound", "running", "uncertain"}
                for n in state["work_queue"]["nodes"].values()
            ):
                raise HTTPException(409, "This member is assigned by the project queue")
        if action in {"reserve", "bind", "release", "abandon"}:
            reservation_id = payload.get("reservation_id")
            if not isinstance(reservation_id, str) or not reservation_id:
                raise HTTPException(422, "reservation_id must be a nonempty string")
        if action == "bind" and not isinstance(payload.get("session_id"), str):
            raise HTTPException(422, "session_id must be a string")
        if action == "start" and conv.parent_conversation_id is not None:
            raise HTTPException(403, "Only a root chat can start a project")
        if action == "start" and (state is not None or body.expected_revision != 0):
            raise HTTPException(409, "Project already exists or initial revision is stale")
        if action != "start" and state is None:
            raise HTTPException(404, "Session has no project organization")
        if (
            state is not None
            and state["revision"] != body.expected_revision
            and action not in MEMBER_SUBMISSIONS | DISPATCH_ACTIONS
        ):
            # Name the revision the caller needs: the store already holds it,
            # and a bare "refresh" cost the caller one more turn to learn one
            # integer (20 such refusals in the live store, 2026-09-08..14).
            raise HTTPException(
                409,
                f"Stale project revision: expected_revision {body.expected_revision}, but the "
                f"project is at revision {state['revision']} (phase {state['phase']}); read "
                f"the current state, then retry with expected_revision={state['revision']}",
            )
        root_id = state["root_session_id"] if state else conv.id
        jarvis_managed = is_jarvis_project is not None and await asyncio.to_thread(
            is_jarvis_project, root_id
        )
        root = await asyncio.to_thread(conversation_store.get_conversation, root_id)
        if root is None:
            raise HTTPException(404, "Project root session not found")
        council_catalog: set[str] | None = None
        if jarvis_managed:
            # A pinned council seat that stops answering has to be
            # replaceable, so the rule is "three independent seats drawn
            # from the routes this root declares", not one fixed map.
            from omnigent.jarvis_spec import validate_council
            from omnigent.runtime.project_routes import project_routes
            from omnigent.server.routes._sessions.helpers import _load_agent_spec_for_session_impl

            council_spec = await asyncio.to_thread(
                _load_agent_spec_for_session_impl, root, agent_store
            )
            council_catalog = {
                facts["model"]
                for facts in (project_routes(council_spec) if council_spec else {}).values()
                if facts.get("model")
            }
            if state is not None:
                try:
                    validate_council(state["members"], council_catalog)
                except ValueError as exc:
                    raise HTTPException(409, str(exc)) from exc
        if action == "replace_seat":
            if conv.id != root_id:
                raise HTTPException(403, "Only the project chair may replace a council seat")
            from omnigent.runtime.project_routes import project_routes
            from omnigent.server.routes._sessions.helpers import _load_agent_spec_for_session_impl

            spec = await asyncio.to_thread(_load_agent_spec_for_session_impl, root, agent_store)
            routes = project_routes(spec) if spec is not None else {}
            route = payload.get("route")
            if not isinstance(route, str) or route not in routes:
                raise HTTPException(422, "Unknown root worker route")
            # The replacement's identity comes from the pinned root bundle,
            # exactly as it does for an initial roster: a caller that could
            # name its own model could re-seat a council onto one family.
            payload = {**payload, **routes[route], "route": route}
        if action in {"start", "revise"}:
            if conv.id != root_id:
                raise HTTPException(403, "Only the project chair can revise the organization")
            from omnigent.server.routes._sessions.helpers import _load_agent_spec_for_session_impl

            spec = await asyncio.to_thread(_load_agent_spec_for_session_impl, root, agent_store)
            if spec is None:
                raise HTTPException(409, "Root agent specification unavailable")
            if action == "revise" and "members" not in payload:
                assert state is not None
                payload["members"] = state["members"]
            cooldown_map = await asyncio.to_thread(
                ProviderQuotaStore(store.storage_location).cooldown_map
            )
            payload = _enrich_members(payload, spec, cooldown_map)
            if jarvis_managed:
                from omnigent.jarvis_spec import validate_council

                try:
                    validate_council(payload["members"], council_catalog)
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
            _workspace_targets(root, payload["members"])
            # Initial rosters cannot attach arbitrary existing conversations.
            # Revisions may preserve only the same member's already bound id.
            previous = {member["id"]: member for member in state["members"]} if state else {}
            for member in payload["members"]:
                bound = member.get("session_id")
                old = previous.get(member.get("id")) if isinstance(member.get("id"), str) else None
                if bound is not None:
                    if old is None or bound != old.get("session_id"):
                        raise HTTPException(403, "Use a dispatch reservation to bind a session")
                    if any(
                        member.get(key) != old.get(key)
                        for key in (
                            "route",
                            "role",
                            "supervisor_id",
                            "scope",
                            "model",
                            "provider_family",
                            "account_key",
                            "specialization",
                        )
                    ):
                        raise HTTPException(
                            403, "Changed member authority requires a fresh session binding"
                        )
        boundary: str | None = None
        target_workspaces: dict[str, str] = {}
        if action in {"reserve", "bind"} and state is not None:
            from omnigent.runtime.project_routes import project_routes
            from omnigent.server.routes._sessions.helpers import _load_agent_spec_for_session_impl

            spec = await asyncio.to_thread(_load_agent_spec_for_session_impl, root, agent_store)
            facts = project_routes(spec) if spec is not None else {}
            target_id = payload.get("member_id")
            if action == "bind":
                pending = state["reservations"].get(payload["reservation_id"])
                target_id = pending["member_id"] if pending else None
            target = next(
                (member for member in state["members"] if member["id"] == target_id), None
            )
            if target is None:
                raise HTTPException(422, "Unknown reserved member")
            if (
                state.get("delivery_protocol") == 2
                and state["phase"] == "ready"
                and target.get("scope")
                and not state.get("work_queue")
            ):
                raise HTTPException(
                    409, "Publish the Outcome Contract and delivery graph before writer dispatch"
                )
            from omnigent.orchestration.specializations import SpecializationError
            from omnigent.runtime.specializations import recheck_specialized_member

            try:
                if target.get("specialization") is not None:
                    if spec is None:
                        raise SpecializationError("missing_dependency: root spec unavailable")
                    recheck_specialized_member(target, spec)
            except SpecializationError as exc:
                raise HTTPException(409, str(exc)) from exc
            target_workspaces = _workspace_targets(root, state["members"])
            actual = facts.get(target["route"])
            if actual is None or any(
                target.get(key) != actual.get(key)
                for key in ("model", "provider_family", "account_key", "harness", "provider")
            ):
                raise HTTPException(
                    409, "Worker route changed; revise the project before dispatch"
                )
        if action == "bind" and state is not None:
            reservation = state["reservations"].get(payload.get("reservation_id"))
            if reservation is None:
                raise HTTPException(422, "Unknown dispatch reservation")
            child = await asyncio.to_thread(
                conversation_store.get_conversation, payload.get("session_id", "")
            )
            target = next(
                member for member in state["members"] if member["id"] == reservation["member_id"]
            )
            if (
                child is None
                or child.parent_conversation_id != reservation["actor_session_id"]
                or child.root_conversation_id != root_id
                or child.agent_id != root.agent_id
                or child.sub_agent_name != target["route"]
                or child.project_id != root.project_id
                or getattr(child, "model_override", None) is not None
                or getattr(child, "harness_override", None) is not None
            ):
                raise HTTPException(403, "Session does not match the reserved project dispatch")
            actual_workspace = getattr(child, "workspace", None)
            expected_workspace = target_workspaces[target["id"]]
            if (state.get("work_queue") or {}).get("version") == 2:
                from omnigent.orchestration.adaptive_delivery import packet_paths
                from omnigent.orchestration.project_work_queue import all_queue_nodes

                assigned = all_queue_nodes(state["work_queue"]).get(
                    reservation.get("queue_node_id")
                )
                if assigned is None or assigned.get("reservation_id") != payload["reservation_id"]:
                    raise HTTPException(403, "Delivery requires its immutable queue assignment")
                expected_workspace = packet_paths(assigned["packet"])["workspace"]
                if Path(expected_workspace).is_absolute():
                    expected_workspace = str(Path(expected_workspace).resolve())
            if not isinstance(actual_workspace, str):
                raise HTTPException(403, "Child workspace binding is missing")
            from omnigent.runtime.project_authority import lexical_workspace_target

            try:
                actual_workspace = (
                    str(Path(actual_workspace).resolve())
                    if Path(expected_workspace).is_absolute()
                    else lexical_workspace_target(actual_workspace, ".")
                )
            except (OSError, ValueError) as exc:
                raise HTTPException(403, "Child workspace binding is invalid") from exc
            if actual_workspace != expected_workspace:
                raise HTTPException(403, "Child workspace does not match reserved member scope")
            payload["session_id"] = child.id
            latest = await asyncio.to_thread(
                conversation_store.list_items, child.id, limit=1, order="desc"
            )
            boundary = latest.data[0].id if latest.data else None
        if action in {"release", "abandon"} and state is not None:
            reservation = state["reservations"].get(payload.get("reservation_id"))
            if reservation and reservation.get("session_id"):
                child = await asyncio.to_thread(
                    conversation_store.get_conversation, reservation["session_id"]
                )
                if child is None or child.live_status not in {"idle", "failed", "completed"}:
                    raise HTTPException(
                        409, "Dispatch is still active or its completion is unconfirmed"
                    )
                if "bound_after_item_id" not in reservation:
                    raise HTTPException(409, "Dispatch completion boundary is unavailable")
                # Distinguish a completed dispatch from a terminal child with no
                # result. Normal release proves output; abandon explicitly audits
                # the latter and cannot bypass an available result.
                terminal_output = False
                history_truncated = False
                for item_type in ("message", "error"):
                    items = await asyncio.to_thread(
                        conversation_store.list_items,
                        child.id,
                        after=reservation["bound_after_item_id"],
                        order="asc",
                        type=item_type,
                        limit=1000,
                    )
                    terminal_output = terminal_output or any(
                        item.status == "completed"
                        and (
                            item.type == "error" or getattr(item.data, "role", None) == "assistant"
                        )
                        for item in items.data
                    )
                    history_truncated = history_truncated or bool(
                        getattr(items, "has_more", False)
                    )
                if action == "release" and not terminal_output:
                    raise HTTPException(409, "No completed dispatch output after binding")
                if action == "abandon" and terminal_output:
                    raise HTTPException(409, "Dispatch has completed output; use release")
                if action == "abandon" and history_truncated:
                    raise HTTPException(
                        409,
                        "Dispatch output history exceeds bounded proof; cannot abandon",
                    )
        if action in {"propose", "discuss"} and state is not None:
            from omnigent.runtime.project_routes import configured_model_family

            member = next((m for m in state["members"] if m.get("session_id") == conv.id), None)
            if member is not None:
                for field in ("reported_model", "model_override"):
                    model = getattr(conv, field, None)
                    if isinstance(model, str) and model:
                        if jarvis_managed and model.removesuffix("[1m]") != member[
                            "model"
                        ].removesuffix("[1m]"):
                            raise HTTPException(
                                409, "Jarvis council model changed; restore the pinned model"
                            )
                        family = configured_model_family(model)
                        if family != "unknown" and family != member["provider_family"]:
                            raise HTTPException(
                                409, "Council model family changed; revise the project roster"
                            )
        from omnigent.orchestration.project_governance import (
            GovernanceError,
            initial_state,
            transition,
        )

        try:
            if action == "start":
                updated = initial_state(
                    conv.id,
                    payload.get("passport", {}),
                    payload["members"],
                    payload.get("limits", {}),
                )
                _set_server_timing(updated)
                updated["delivery_protocol"] = 2
                await asyncio.to_thread(store.create, updated)
            elif action in MEMBER_SUBMISSIONS:
                updated = await asyncio.to_thread(
                    store.submit_member,
                    conv.id,
                    action,
                    payload,
                    expected_revision=body.expected_revision,
                )
            elif action in DISPATCH_ACTIONS:
                updated = await asyncio.to_thread(
                    store.dispatch_member,
                    conv.id,
                    action,
                    payload,
                    expected_revision=body.expected_revision,
                    bound_after_item_id=boundary,
                )
            else:
                assert state is not None
                updated = transition(state, conv.id, action, payload)
                if action == "revise":
                    _set_server_timing(updated, state)
                await asyncio.to_thread(
                    store.save, updated, expected_revision=body.expected_revision
                )
        except GovernanceConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except GovernanceError as exc:
            raise HTTPException(422, str(exc)) from exc
        if action in {"grant_add", "grant_revoke"}:
            # A grant only changes behaviour once the policy engine can see it,
            # and a function policy sees only the event. Publish the live set
            # onto the project root's policy session_state now that the durable
            # record is committed — after the save, so a mirror can never
            # describe a grant the store refused.
            from omnigent.runtime.project_grants import mirror_grants_to_session_state

            await asyncio.to_thread(mirror_grants_to_session_state, conversation_store, updated)
        if action == "decision_open" and notify_project_event is not None:
            # Best-effort: the question is already durable. A wake that
            # fails leaves a recorded question someone can still ask,
            # while failing the transition would lose it entirely.
            opened = max(updated["decisions"].values(), key=lambda item: item["opened_at"])
            try:
                await asyncio.to_thread(
                    notify_project_event,
                    root_id,
                    f"decision:{opened['id']}",
                    "decision",
                    opened.get("draft_message") or opened["question"],
                )
            except Exception:
                _logger.warning(
                    "project decision %s was recorded but its wake is uncertain",
                    opened["id"],
                    exc_info=True,
                )
        response = filtered(updated, conv.id)
        response["capacity"] = _capacity_block(updated)
        if action == "reserve":
            response["dispatch_target"] = next(
                member for member in updated["members"] if member["id"] == payload["member_id"]
            )
        return response

    return router
