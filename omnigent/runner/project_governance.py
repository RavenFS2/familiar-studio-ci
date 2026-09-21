"""Session-bound project tools, using the existing child-session transport."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from omnigent.orchestration.project_governance import PASSPORT_FIELDS
from omnigent.runtime.project_preflight import preflight_routes
from omnigent.runtime.project_routes import project_routes
from omnigent.runtime.specializations import SpecializationSpecResolver
from omnigent.runtime.ssh_preflight import preflight_ssh
from omnigent.spec import AgentSpec
from omnigent.spec.types import ExecutorSpec, ProviderAuth

_logger = logging.getLogger(__name__)

_READ_SECTIONS = (
    "overview",
    "proposals",
    "discussion",
    "decision",
    "members",
    "reservations",
    "passport",
    "memory",
    "grants",
    "capacity",
    "decisions",
    "protocol",
)
_READ_DECISION_FIELDS = (
    "id",
    "responsible",
    "status",
    "blocks",
    "opened_at",
    "resolved_at",
)
_EMPTY_CAPACITY: dict[str, Any] = {
    "busy": [],
    "free": [],
    "limit": None,
    "plan_width": None,
    "remaining": 0,
}
_READ_TEXT_LIMIT = 6000
_READ_DETAIL_LIMIT = 12000
_READ_PAGE_LIMIT = 20
_READ_LIMIT_FIELDS = (
    "max_active",
    "max_dispatches",
    "max_per_account",
    "time_budget_seconds",
    "council_seat_timeout_seconds",
)
_READ_MEMBER_FIELDS = (
    "id",
    "role",
    "provider_family",
    "route",
    "account_key",
    "supervisor_id",
    "scope",
    "session_id",
    "model",
    "harness",
    "provider",
)
_READ_MEMBER_TEXT_LIMITS = {
    "id": 100,
    "role": 32,
    "provider_family": 256,
    "route": 256,
    "account_key": 256,
    "supervisor_id": 100,
    "scope": 512,
    "session_id": 200,
    "model": 256,
    "harness": 64,
    "provider": 128,
}
_READ_RESERVATION_FIELDS = (
    "member_id",
    "actor_session_id",
    "status",
    "session_id",
    "bound_after_item_id",
    "release_outcome",
    "release_reason",
)
#: What a grant shows when read back. An allowlist, like every other section:
#: a grant record is written by the chair and read by everyone the project
#: dispatches, so a field this projection does not name never reaches a worker's
#: context — whatever a future write adds to the stored shape.
_READ_GRANT_FIELDS = ("id", "repos", "commands", "expires_at", "granted_by", "reason")
_READ_GRANT_REASON_LIMIT = 1000


def _error(message: str, **fields: Any) -> str:
    return json.dumps({"error": message, **fields}, ensure_ascii=False)


def _ssh_preflight_hosts(environment: Any) -> list[str] | None:
    """Read the ``environment.ssh`` preflight request, or refuse a malformed one.

    Route readiness answered only half the preparation question: three SSH
    failures (a missing ``ssh-add``, a key at an unwatched path, an installed but
    stopped agent) were each found by hand, mid-task, after a git-over-SSH command
    had already failed. Asking for them belongs in the same call that asks whether
    the routes are ready.

    Unknown keys are refused rather than ignored: a misspelled ``hosts`` would
    otherwise report a clean SSH environment that nothing actually probed.

    :param environment: The payload's ``environment`` block, or ``None``.
    :returns: The hosts to probe (possibly empty) when SSH facts were asked for,
        ``None`` when they were not.
    :raises ValueError: If the block is present but malformed.
    """
    if environment is None:
        return None
    if not isinstance(environment, dict):
        raise ValueError("preflight environment must be an object")
    unknown = set(environment) - {"ssh"}
    if unknown:
        raise ValueError("Unknown preflight environment check: " + ", ".join(sorted(unknown)))
    request = environment.get("ssh")
    if not isinstance(request, dict):
        raise ValueError("preflight environment.ssh must be an object")
    unknown = set(request) - {"hosts"}
    if unknown:
        raise ValueError("Unknown preflight environment.ssh option: " + ", ".join(sorted(unknown)))
    hosts = request.get("hosts", [])
    if not isinstance(hosts, list) or any(not isinstance(host, str) for host in hosts):
        raise ValueError("preflight environment.ssh hosts must be a list of host strings")
    return hosts


def _reason(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            detail = exc.response.json().get("detail")
        except (ValueError, AttributeError):
            detail = None
        if detail:
            return f"HTTP {exc.response.status_code}: {str(detail)[:2000]}"
    return str(exc)


async def _read(client: httpx.AsyncClient, session: str) -> dict | None:
    response = await client.get(f"/v1/project-governance/{session}", timeout=15)
    response.raise_for_status()
    state = response.json()
    if state is not None and (not isinstance(state, dict) or "root_session_id" not in state):
        raise ValueError("Invalid project state response")
    return state


async def _post(
    client: httpx.AsyncClient, session: str, action: str, payload: dict, revision: int
) -> dict:
    response = await client.post(
        f"/v1/project-governance/{session}",
        json={
            "action": action,
            "payload": payload,
            "expected_revision": revision,
        },
        timeout=20,
    )
    response.raise_for_status()
    state = response.json()
    if not isinstance(state, dict):
        raise ValueError("Invalid project transition response")
    return state


def _bounded_text(value: str, path: str, truncated: dict[str, int], limit: int) -> str:
    if len(value) <= limit:
        return value
    truncated[path] = len(value)
    suffix = f"\n[вЂ¦ truncated; original_chars={len(value)}]"
    return value[: limit - len(suffix)] + suffix


def _read_common(state: dict, conversation_id: str) -> dict[str, Any]:
    actor = next(
        (
            member
            for member in state.get("members", [])
            if member.get("session_id") == conversation_id
        ),
        None,
    )
    return {
        "root_session_id": state.get("root_session_id"),
        "revision": state.get("revision"),
        "phase": state.get("phase"),
        "server_time": state.get("server_time"),
        "timing": state.get("timing"),
        "limits": {
            key: state.get("limits", {}).get(key)
            for key in _READ_LIMIT_FIELDS
            if key in state.get("limits", {})
        },
        "actor": (
            {"id": actor["id"], "role": actor["role"]}
            if actor is not None
            else {"id": "chair", "role": "chair"}
        ),
        "counts": {
            "members": len(state.get("members", [])),
            "proposals": len(state.get("proposals", {})),
            "discussion": len(state.get("discussion", [])),
            "reservations": len(state.get("reservations", {})),
        },
        "decision_present": state.get("decision") is not None,
        "available_sections": list(_READ_SECTIONS),
    }


def _page(payload: dict, total: int) -> tuple[int, int, dict[str, Any]]:
    offset = payload.get("offset", 0)
    limit = payload.get("limit", _READ_PAGE_LIMIT)
    if (
        type(offset) is not int
        or offset < 0
        or type(limit) is not int
        or not 1 <= limit <= _READ_PAGE_LIMIT
    ):
        raise ValueError(f"offset must be nonnegative and limit must be 1..{_READ_PAGE_LIMIT}")
    page = {
        "offset": offset,
        "limit": limit,
        "total": total,
        "has_more": offset + limit < total,
    }
    return offset, limit, page


def _project_read(state: dict, conversation_id: str, payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("read payload must be an object")
    unknown = set(payload) - {"section", "offset", "limit", "key"}
    if unknown:
        raise ValueError("Unknown project read option: " + ", ".join(sorted(unknown)))
    section = payload.get("section", "overview")
    if section not in _READ_SECTIONS:
        raise ValueError("Unknown project read section")

    result = _read_common(state, conversation_id)
    truncated: dict[str, int] = {}
    if section == "overview":
        return result
    if section == "proposals":
        proposals = state.get("proposals", {})
        key = payload.get("key")
        if key is not None:
            if not isinstance(key, str) or key not in proposals:
                raise ValueError("Unknown proposal key")
            proposals = {key: proposals[key]}
            limit = _READ_DETAIL_LIMIT
        else:
            limit = _READ_TEXT_LIMIT
        result["proposals"] = {
            member_id: _bounded_text(text, f"proposals.{member_id}", truncated, limit)
            for member_id, text in proposals.items()
        }
    elif section == "discussion":
        discussion = state.get("discussion", [])
        key = payload.get("key")
        if key is not None:
            if not isinstance(key, str):
                raise ValueError("Unknown discussion key")
            discussion = [
                entry
                for entry in discussion
                if entry.get("id") == key or entry.get("member_id") == key
            ]
            if not discussion:
                raise ValueError("Unknown discussion key")
            limit = _READ_DETAIL_LIMIT
        else:
            limit = _READ_TEXT_LIMIT
        result["discussion"] = []
        for entry in discussion:
            item = {
                key: entry.get(key) for key in ("id", "member_id", "objection") if key in entry
            }
            item["text"] = _bounded_text(
                entry.get("text", ""),
                f"discussion.{entry.get('id', len(result['discussion']))}",
                truncated,
                limit,
            )
            result["discussion"].append(item)
    elif section == "decision":
        decision = state.get("decision")
        if decision is not None:
            result["decision"] = {
                "summary": _bounded_text(
                    decision.get("summary", ""), "decision.summary", truncated, _READ_TEXT_LIMIT
                ),
                "resolutions": {
                    key: _bounded_text(
                        value, f"decision.resolutions.{key}", truncated, _READ_TEXT_LIMIT
                    )
                    for key, value in decision.get("resolutions", {}).items()
                },
            }
        else:
            result["decision"] = None
    elif section == "members":
        members = state.get("members", [])
        offset, limit, page = _page(payload, len(members))
        result["members"] = []
        runtime = state.get("member_runtime", {})
        for member in members[offset : offset + limit]:
            item: dict[str, Any] = {}
            for key in _READ_MEMBER_FIELDS:
                if key not in member:
                    continue
                value = member.get(key)
                item[key] = (
                    _bounded_text(
                        value,
                        f"members.{member.get('id')}.{key}",
                        truncated,
                        _READ_MEMBER_TEXT_LIMITS[key],
                    )
                    if isinstance(value, str)
                    else None
                )
            item["charter"] = _bounded_text(
                member.get("charter", ""), f"members.{member.get('id')}.charter", truncated, 500
            )
            item["memory_count"] = len(member.get("memory", []))
            if isinstance(member.get("specialization"), dict):
                item["specialization"] = {
                    key: member["specialization"].get(key) for key in ("id", "version", "digest")
                }
            member_runtime = runtime.get(member.get("id")) or {}
            item["runtime"] = {
                key: member_runtime.get(key)
                for key in ("session_id", "status")
                if key in member_runtime
            }
            result["members"].append(item)
        result["page"] = page
    elif section == "reservations":
        reservations = list(state.get("reservations", {}).items())
        offset, limit, page = _page(payload, len(reservations))
        result["reservations"] = [
            {
                "reservation_id": reservation_id,
                **{
                    key: reservation.get(key)
                    for key in _READ_RESERVATION_FIELDS
                    if key in reservation
                },
            }
            for reservation_id, reservation in reservations[offset : offset + limit]
        ]
        result["page"] = page
    elif section == "passport":
        passport = state.get("passport", {})
        key = payload.get("key")
        if key is None:
            result["passport_fields"] = {
                name: {
                    "chars": len(passport[name]) if isinstance(passport[name], str) else None,
                    "type": type(passport[name]).__name__,
                }
                for name in PASSPORT_FIELDS
                if name in passport
            }
        elif not isinstance(key, str) or key not in PASSPORT_FIELDS or key not in passport:
            raise ValueError("Unknown passport field")
        elif not isinstance(passport[key], str):
            raise ValueError("Passport field is not text")
        else:
            result["passport"] = {
                key: _bounded_text(passport[key], f"passport.{key}", truncated, _READ_DETAIL_LIMIT)
            }
    elif section == "protocol":
        # Commands verbatim: a truncated deploy command is not a command,
        # and none of this is secret — a repository, a domain, four
        # command lines and the name of whoever owns the infrastructure.
        from omnigent.orchestration.delivery_protocol import (
            PROTOCOL_FIELDS,
            validate_delivery_protocol,
        )

        protocol = state.get("passport", {}).get("delivery_protocol")
        ok, _codes, details = validate_delivery_protocol(protocol)
        result["protocol"] = protocol if isinstance(protocol, dict) else None
        result["production_target"] = state.get("passport", {}).get("production_target") is True
        result["protocol_valid"] = ok
        # A project that declared no protocol still gets the list of what
        # one would need: the question this section answers is "what is
        # missing before this can ship", not "is there an object here".
        missing = details.get("missing") or ([] if ok else list(PROTOCOL_FIELDS))
        if missing:
            result["missing_fields"] = missing
        if details.get("invalid"):
            result["invalid_fields"] = details["invalid"]
    elif section == "decisions":
        # Open questions with an owner, and what each is holding up. A
        # coordinator that cannot list these re-asks them as prose.
        decisions = state.get("decisions")
        result["decisions"] = [
            {
                **{key: item.get(key) for key in _READ_DECISION_FIELDS},
                "question": _bounded_text(
                    item.get("question", ""),
                    f"decisions.{item.get('id')}.question",
                    truncated,
                    _READ_TEXT_LIMIT,
                ),
                "answer": (
                    _bounded_text(
                        item["answer"],
                        f"decisions.{item.get('id')}.answer",
                        truncated,
                        _READ_TEXT_LIMIT,
                    )
                    if isinstance(item.get("answer"), str)
                    else None
                ),
            }
            for item in (decisions.values() if isinstance(decisions, dict) else [])
            if isinstance(item, dict)
        ]
    elif section == "capacity":
        # Server-computed: which members are working, which are free and
        # how many more may start. A coordinator that cannot see this
        # launches one member and waits for it.
        server_capacity = state.get("capacity")
        result["capacity"] = (
            server_capacity if isinstance(server_capacity, dict) else dict(_EMPTY_CAPACITY)
        )
    elif section == "memory":
        actor = next(
            (
                member
                for member in state.get("members", [])
                if member.get("session_id") == conversation_id
            ),
            None,
        )
        result["memory"] = list(actor.get("memory", [])) if actor is not None else []
    elif section == "grants":
        grants = state.get("grants") or {}
        entries = list(grants.values()) if isinstance(grants, dict) else list(grants)
        offset, limit, page = _page(payload, len(entries))
        result["grants"] = [
            {
                key: (
                    _bounded_text(
                        grant[key],
                        f"grants.{grant.get('id')}.{key}",
                        truncated,
                        _READ_GRANT_REASON_LIMIT,
                    )
                    if key == "reason" and isinstance(grant.get(key), str)
                    else grant.get(key)
                )
                for key in _READ_GRANT_FIELDS
                if key in grant
            }
            for grant in entries[offset : offset + limit]
            if isinstance(grant, dict)
        ]
        result["page"] = page
    if truncated:
        result["truncated"] = truncated
    return result


async def execute_manage(
    args: dict,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
    agent_spec: AgentSpec | None = None,
) -> str:
    if server_client is None or conversation_id is None:
        return _error("project_manage requires server access and a session id")
    try:
        action = args.get("action")
        if action == "queue_run":
            from omnigent.runner.project_queue import run_queue

            return json.dumps(await run_queue(server_client, conversation_id, agent_spec))
        if action in {
            "queue_publish",
            "queue_read",
            "queue_pause",
            "queue_retire",
            "queue_review_submit",
            "queue_repair",
            "queue_integration_repair",
            "queue_reconcile",
            "queue_propose",
            "queue_reject_proposal",
            "queue_review_read",
            "queue_schema",
        }:
            return json.dumps(
                await _post(
                    server_client,
                    conversation_id,
                    action,
                    args.get("payload", {}),
                    args.get("expected_revision", 0),
                ),
                ensure_ascii=False,
            )
        if action == "catalog":
            from omnigent.orchestration.specializations import profile_catalog
            from omnigent.runtime.specializations import declared_specialization_routes

            return json.dumps(
                {
                    "routes": project_routes(agent_spec) if agent_spec else {},
                    "specializations": profile_catalog(),
                    "specialization_routes": (
                        declared_specialization_routes(agent_spec) if agent_spec else {}
                    ),
                    "provenance": "configured, not a live quota or availability probe",
                }
            )
        if action == "preflight":
            routes = project_routes(agent_spec) if agent_spec else {}
            payload = args.get("payload", {})
            if not isinstance(payload, dict):
                return _error("preflight payload must be an object")
            unknown = set(payload) - {"routes", "environment"}
            if unknown:
                return _error("Unknown preflight option: " + ", ".join(sorted(unknown)))
            try:
                ssh_hosts = _ssh_preflight_hosts(payload.get("environment"))
            except ValueError as exc:
                return _error(str(exc))
            selected = payload.get("routes", list(routes))
            if (
                not isinstance(selected, list)
                or (not selected and ssh_hosts is None)
                or len(selected) > 100
                or any(not isinstance(name, str) or name not in routes for name in selected)
            ):
                return _error("preflight routes must name declared workers")
            facts = (
                await asyncio.to_thread(
                    preflight_routes, {name: routes[name] for name in selected}
                )
                if selected
                else {}
            )
            result: dict[str, Any] = {
                "routes": facts,
                "provenance": (
                    "Host-local discovery; unknown authentication is not readiness "
                    "or inference proof"
                ),
            }
            if ssh_hosts is not None:
                try:
                    result["environment"] = {
                        "ssh": await asyncio.to_thread(preflight_ssh, ssh_hosts)
                    }
                except ValueError as exc:
                    return _error(f"ssh preflight refused: {exc}")
            return json.dumps(result, ensure_ascii=False)
        if action == "read":
            state = await _read(server_client, conversation_id)
            if state is None:
                return "null"
            try:
                projected = _project_read(state, conversation_id, args.get("payload", {}))
            except ValueError as exc:
                return _error(str(exc), available_sections=list(_READ_SECTIONS))
            return json.dumps(projected, ensure_ascii=False)
        if action not in {
            "start",
            "revise",
            "propose",
            "discuss",
            "decide",
            "remember",
            "release",
            "abandon",
            "grant_add",
            "grant_revoke",
            "advance",
            "replace_seat",
            "decision_open",
            "decision_answer",
            "decision_withdraw",
        }:
            return _error("Unknown project action; launch bindings are platform-owned")
        payload = args.get("payload", {})
        revision = args.get("expected_revision")
        if not isinstance(payload, dict) or type(revision) is not int or revision < 0:
            return _error("payload must be an object and expected_revision a nonnegative integer")
        state = await _post(server_client, conversation_id, action, payload, revision)
        return json.dumps(
            _mutation_reply(action, state, conversation_id, payload), ensure_ascii=False
        )
    except (httpx.HTTPError, ValueError) as exc:
        return _error(f"Project operation refused: {_reason(exc)}")


_MUTATION_ROSTER_FIELDS = (
    "id",
    "role",
    "route",
    "provider_family",
    "harness",
    "supervisor_id",
    "scope",
    "session_id",
)


def _mutation_reply(
    action: str, state: dict, conversation_id: str, payload: dict[str, Any]
) -> dict[str, Any]:
    """Project the state a mutation returned down to what the caller changed.

    Until 2026-09-15 every mutating ``project_manage`` action echoed the full
    governance state — every proposal, the whole discussion, each member's
    charter and memory, the passport — back into the caller's context: p90
    35 KB and up to 137 KB per call in the live store, paid for again on
    every later turn of that session. The caller needs the new revision and
    phase for its next call and a receipt of its own change; everything
    else is one bounded ``read`` away, in the same sections ``read`` already
    serves.

    :param action: The mutating action that was applied.
    :param state: The governance state the server returned.
    :param conversation_id: The caller's session, to name the actor.
    :param payload: The caller's payload, to name the reservation it changed.
    :returns: The bounded overview (revision, phase, counts, actor, limits)
        plus one action-specific receipt.
    """
    reply: dict[str, Any] = {"action": action, "applied": True}
    reply.update(_read_common(state, conversation_id))
    actor_id = reply["actor"]["id"]
    truncated: dict[str, int] = {}
    members = state.get("members", [])
    actor = next((m for m in members if m.get("id") == actor_id), None)
    if action in {"start", "revise"}:
        reply["members"] = [
            {
                key: (
                    _bounded_text(
                        member.get(key), f"members.{member.get('id')}.{key}", truncated, 512
                    )
                    if key == "scope" and isinstance(member.get(key), str)
                    else member.get(key)
                )
                for key in _MUTATION_ROSTER_FIELDS
            }
            for member in members
        ]
        passport = state.get("passport", {})
        reply["passport_fields"] = {
            name: {
                "chars": len(passport[name]) if isinstance(passport[name], str) else None,
                "type": type(passport[name]).__name__,
            }
            for name in PASSPORT_FIELDS
            if name in passport
        }
    elif action == "propose":
        text = state.get("proposals", {}).get(actor_id)
        reply["proposal"] = {
            "member_id": actor_id,
            "chars": len(text) if isinstance(text, str) else None,
        }
    elif action == "discuss":
        entry = next(
            (e for e in state.get("discussion", []) if e.get("member_id") == actor_id), None
        )
        reply["discussion_entry"] = (
            {
                "id": entry.get("id"),
                "member_id": entry.get("member_id"),
                "objection": entry.get("objection"),
                "chars": len(entry.get("text", "")),
            }
            if entry is not None
            else None
        )
    elif action == "decide":
        decision = state.get("decision")
        reply["decision"] = (
            {
                "summary": _bounded_text(
                    decision.get("summary", ""), "decision.summary", truncated, _READ_TEXT_LIMIT
                ),
                "resolution_ids": sorted(decision.get("resolutions", {})),
            }
            if isinstance(decision, dict)
            else None
        )
    elif action == "remember":
        reply["memory_count"] = len(actor.get("memory", [])) if actor is not None else None
    elif action == "advance":
        reply["absent_seats"] = list(state.get("absent_seats", []))
    elif action == "replace_seat":
        seat = next((m for m in members if m.get("id") == payload.get("member_id")), None)
        reply["seat"] = (
            {key: seat.get(key) for key in ("id", "route", "model", "provider_family")}
            if seat is not None
            else None
        )
    elif action in {"release", "abandon"}:
        reservation_id = payload.get("reservation_id")
        reservation = state.get("reservations", {}).get(reservation_id)
        reply["reservation"] = (
            {
                "reservation_id": reservation_id,
                **{
                    key: reservation.get(key)
                    for key in _READ_RESERVATION_FIELDS
                    if key in reservation
                },
            }
            if isinstance(reservation, dict)
            else None
        )
        if action == "release" and isinstance(payload.get("terminal_output"), str):
            # Fail-soft, deliberately. A release is the record that work
            # finished; a badly shaped report is worth telling the author about
            # and never worth destroying the delivery it describes. The verdict
            # rides along so the caller can fix the report and say so, rather
            # than learning at read time that its summary was unusable.
            from omnigent.runtime.report_contract import validate_final_report

            verdict = validate_final_report(payload["terminal_output"])
            reply["report_contract"] = {
                "ok": verdict.ok,
                "missing_sections": list(verdict.missing_sections),
                "out_of_order": list(verdict.out_of_order),
                "empty_sections": list(verdict.empty_sections),
                "reason_codes": list(verdict.reason_codes),
            }
    if truncated:
        reply["truncated"] = truncated
    reply["detail"] = (
        "Mutation applied; this reply carries the overview and this action's own change. "
        "Read proposals, discussion, decision, members, reservations, passport or memory "
        "with project_manage read {section}."
    )
    return reply


def _member_prompt(state: dict, member: dict, request: str) -> str:
    from omnigent.runner.project_member_context import member_prompt

    return member_prompt(state, member, request)


async def execute_delegate(
    args: dict,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
    agent_spec: AgentSpec | None = None,
    specialization_spec_resolver: SpecializationSpecResolver | None = None,
    runner_workspace: Path | None = None,
    publish_event=None,
    session_inbox=None,
) -> str:
    from omnigent.runner.tool_dispatch import _execute_subagent_tool

    if server_client is None or conversation_id is None:
        return _error("project_delegate requires server access and a session id")
    revision = args.get("expected_revision")
    request = args.get("input")
    if (
        type(revision) is not int
        or not isinstance(request, str)
        or not request.strip()
        or len(request) > 16000
    ):
        return _error(
            "A current expected_revision and nonempty input "
            "of at most 16000 characters are required"
        )
    queue_reservation_id = args.get("queue_reservation_id")
    queued: dict = {}
    if queue_reservation_id is not None and (
        not isinstance(queue_reservation_id, str) or not queue_reservation_id
    ):
        return _error("Invalid queue reservation")
    reservation_id = queue_reservation_id or uuid4().hex
    bound = False
    governance_reserved = False
    launch_succeeded = False
    try:
        before = await _read(server_client, conversation_id)
        if before is None:
            return _error("Session has no project organization")
        candidate = next((m for m in before["members"] if m["id"] == args.get("member_id")), None)
        if candidate is None:
            return _error("Unknown project member")
        if queue_reservation_id is not None:
            from omnigent.orchestration.project_work_queue import all_queue_nodes, queue_assignment

            queue_nodes = all_queue_nodes(before["work_queue"]) if before.get("work_queue") else {}
            queued = next(
                (
                    node
                    for node in queue_nodes.values()
                    if node.get("reservation_id") == queue_reservation_id
                ),
                {},
            )
            if (
                not queued
                or queued["member_id"] != candidate["id"]
                or queued["state"] != "claimed"
                or request != queue_assignment(queued)
            ):
                return _error("Queue assignment changed or was already consumed; do not replay")
        if candidate.get("specialization") is not None:
            from omnigent.runtime.specializations import require_specialization_tools

            if specialization_spec_resolver is not None:
                agent_spec = await specialization_spec_resolver(before["root_session_id"])
            worker = (
                next((s for s in agent_spec.sub_agents if s.name == candidate["route"]), None)
                if agent_spec is not None
                else None
            )
            if worker is None:
                return _error(
                    "missing_dependency: specialization worker spec unavailable", bound=False
                )
            await asyncio.to_thread(
                require_specialization_tools, worker, candidate["specialization"]
            )
        readiness = await asyncio.to_thread(preflight_routes, {candidate["route"]: candidate})
        if readiness[candidate["route"]]["readiness"]["status"] == "unavailable":
            return _error(
                "Worker route unavailable on this host; revise before dispatch",
                member_id=candidate["id"],
                readiness=readiness[candidate["route"]]["readiness"],
                bound=False,
                budget_consumed=False,
            )
        state = await _post(
            server_client,
            conversation_id,
            "queue_begin" if queue_reservation_id is not None else "reserve",
            {"reservation_id": reservation_id}
            if queue_reservation_id is not None
            else {
                "member_id": args.get("member_id"),
                "reservation_id": reservation_id,
            },
            revision,
        )
        governance_reserved = True
        member = state.get("dispatch_target") or next(
            m for m in state["members"] if m["id"] == args["member_id"]
        )
        # These route facts came from the server-loaded root bundle at admission.
        route = member
        if not route.get("harness"):
            return _error("Accepted route has no resolved harness", reservation_id=reservation_id)
        executor = ExecutorSpec(
            model=route.get("model") or None, config={"harness": route["harness"]}
        )
        if queue_reservation_id is not None and queued.get("packet"):
            budget = queued["packet"]["budget"]
            executor.timeout = budget["deadline_seconds"]
            executor.max_iterations = budget["max_turns"]
            executor.config["max_turns"] = budget["max_turns"]
        if route.get("provider"):
            executor.auth = ProviderAuth(name=route["provider"])
        proxy = AgentSpec(
            spec_version=1,
            sub_agents=[
                AgentSpec(spec_version=1, name=member["route"], executor=executor),
            ],
        )
        current_revision = state["revision"]

        async def bind_before_send(child_session_id: str) -> None:
            nonlocal current_revision, bound
            if queue_reservation_id is not None and queued.get("packet"):
                from omnigent.runner.adaptive_delivery import prepare_workspace

                await asyncio.to_thread(prepare_workspace, queued["packet"])
            # A racing council submission may advance the revision. Re-read once;
            # a failed CAS leaves an idle child and an explicit reservation.
            latest = await _read(server_client, conversation_id)
            if latest is None:
                raise ValueError("Organization disappeared before launch")
            result = await _post(
                server_client,
                conversation_id,
                "bind",
                {
                    "reservation_id": reservation_id,
                    "session_id": child_session_id,
                },
                latest["revision"],
            )
            current_revision = result["revision"]
            bound = True

        dispatch_args: dict[str, Any] = {
            "agent": member["route"],
            "title": f"project-{member['id']}-{reservation_id}",
            "args": {
                "input": _member_prompt(state, member, request),
                "purpose": "implement",
            },
        }
        root_response = await server_client.get(
            f"/v1/sessions/{state['root_session_id']}", timeout=15
        )
        root_response.raise_for_status()
        root_workspace = root_response.json().get("workspace")
        if not isinstance(root_workspace, str) or not root_workspace:
            return _error("Project root has no workspace", reservation_id=reservation_id)
        project_root = Path(root_workspace).resolve(strict=True)
        target_workspace = (project_root / (member.get("scope") or ".")).resolve()
        adaptive_packet = queued.get("packet") if queue_reservation_id is not None else None
        if adaptive_packet:
            from omnigent.orchestration.adaptive_delivery import packet_paths

            if Path(adaptive_packet["canonical_workspace"]).resolve() != project_root:
                return _error("Canonical workspace binding changed", reservation_id=reservation_id)
            target_workspace = Path(packet_paths(adaptive_packet)["workspace"])
            dispatch_args["args"]["purpose"] = (
                "implement"
                if adaptive_packet["role"]
                in {"implementer", "integrator", "promoter", "integration_repair"}
                else "review"
            )
        else:
            if not target_workspace.is_relative_to(project_root):
                return _error(
                    "Member workspace escapes project root", reservation_id=reservation_id
                )
            target_workspace.mkdir(parents=True, exist_ok=True)
            if not target_workspace.resolve(strict=True).is_relative_to(project_root):
                return _error(
                    "Member workspace escapes project root", reservation_id=reservation_id
                )
        reuse = False
        if member.get("session_id") and not adaptive_packet:
            child_response = await server_client.get(
                f"/v1/sessions/{member['session_id']}", timeout=15
            )
            child_response.raise_for_status()
            child = child_response.json()
            from omnigent.session_lifecycle import is_session_closed

            transport_recoverable = child.get("runner_online") is True or (
                isinstance(child.get("host_id"), str)
                and bool(child["host_id"])
                and child.get("host_online") is True
            )
            reuse = (
                child.get("parent_session_id") == conversation_id
                and not is_session_closed(child.get("labels"), child.get("title"))
                and transport_recoverable
            )
            if reuse:
                if (
                    not child.get("workspace")
                    or Path(child["workspace"]).resolve() != target_workspace
                ):
                    return _error(
                        "Existing member workspace differs from accepted scope",
                        reservation_id=reservation_id,
                    )
                dispatch_args = {
                    "session_id": member["session_id"],
                    "args": {
                        "input": _member_prompt(state, member, request),
                        "purpose": "implement",
                    },
                }
        if not reuse:
            dispatch_args["args"]["workspace"] = str(target_workspace)
        if session_inbox is None:
            # Project members can become supervisors in later hierarchy levels.
            # A reused coordinator may be woken through MCP without the ordinary
            # runner start path that allocates its completion inbox. Create it
            # before dispatch so child completion still has a durable local
            # delivery target; _execute_subagent_tool registers this queue.
            session_inbox = asyncio.Queue()
        result = await _execute_subagent_tool(
            dispatch_args,
            server_client=server_client,
            conversation_id=conversation_id,
            agent_spec=proxy,
            publish_event=publish_event,
            session_inbox=session_inbox,
            runner_workspace=runner_workspace,
            before_send=bind_before_send,
            admission_provider_family=member.get("provider_family"),
            admission_provider_account=member.get("account_key"),
            admission_provider_limit=state["limits"].get("max_per_account"),
        )
        try:
            handle = json.loads(result)
        except ValueError:
            return _error(
                result,
                reservation_id=reservation_id,
                bound=bound,
                recovery="Inspect the existing child; do not replay an uncertain launch",
            )
        if not isinstance(handle, dict):
            return _error("Invalid launch response", reservation_id=reservation_id)
        if handle.get("status") != "launching":
            return _error(
                handle.get("error") or "Project member launch was not admitted",
                reservation_id=reservation_id,
                bound=bound,
                recovery="Inspect project state and child history before any retry",
            )
        handle.update(
            reservation_id=reservation_id, member_id=member["id"], revision=current_revision
        )
        launch_succeeded = True
        return json.dumps(handle, ensure_ascii=False)
    except (httpx.HTTPError, ValueError, KeyError, StopIteration, OSError) as exc:
        return _error(
            f"Project delegation stopped: {_reason(exc)}",
            reservation_id=reservation_id,
            bound=bound,
            recovery="Inspect project state and child history before any retry",
        )
    finally:
        if governance_reserved and not launch_succeeded:
            try:
                latest = await _read(server_client, conversation_id)
                if latest is not None:
                    await _post(
                        server_client,
                        conversation_id,
                        "release",
                        {"reservation_id": reservation_id},
                        latest["revision"],
                    )
            except (httpx.HTTPError, ValueError, KeyError, OSError):
                _logger.warning(
                    "project reservation release remains uncertain after failed dispatch: %s",
                    reservation_id,
                    exc_info=True,
                )
