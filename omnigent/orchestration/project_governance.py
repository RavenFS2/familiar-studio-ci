"""Versioned, JSON-only project organization transitions for chat tools."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, cast

COUNCIL_ROLES = frozenset({"product", "technical", "delivery"})
MEMBER_SUBMISSIONS = frozenset({"propose", "discuss", "remember"})
DISPATCH_ACTIONS = frozenset({"reserve", "bind", "release", "abandon"})
PASSPORT_FIELDS = (
    "goal",
    "outcome",
    "scope_in",
    "scope_out",
    "acceptance",
    "tools",
    "environment",
    "first_milestone",
)
COUNCIL_SUBMISSION_LIMIT = 6000


class GovernanceError(ValueError):
    """A project operation violates its organization contract."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise GovernanceError(message)


def _require_runnable_graph(state: dict) -> None:
    """Require a plan once a project runs a second writer at the same time.

    Publishing a graph was an option the coordinator could decline, and it
    declined every time: across all nine projects this platform has run,
    ``work_queue`` is ``None`` and ``queue_publish`` was never called
    once. The parallel execution path existed and was never entered.

    The load-bearing moment is the *second* concurrent worker, not the
    first. One writer at a time needs no statement about independence —
    there is nothing for it to be independent of — and hierarchical
    delegation (council decides, a manager organises, one worker
    implements, each released before the next) is a legitimate shape this
    platform actually ships; an earlier revision of this rule refused it
    outright, which was a cure worse than the disease. The moment two
    writers run together, something has to say they could have run
    together, and today that statement exists only as a published graph.
    This is the twin of the scope-overlap check immediately below, which
    already treats concurrent writers as the case worth deciding.

    Only one measured shape is refused: independent nodes addressed to
    the same member, which the plan could have run together and cannot.
    A genuinely sequential chain is not a defect. A narrow roster and a
    low width are reported on the graph for the planner and the UI, not
    enforced here; they describe a plan that is small, not one that is
    wrong.

    A graph whose shape cannot be measured is not refused either. The
    queue compiler already validated it, and inventing a refusal out of
    an unknown would block work without naming a defect.

    The rule is "the project has a runnable plan", not "this member is
    in it". A member the queue owns is already dispatched by the queue
    rather than by ``reserve``, so requiring graph membership here would
    only ban the ad-hoc helper seat, which is a legitimate shape; the
    plan still has to exist before writers run in parallel.
    """
    from omnigent.orchestration.plan_parallelism import (
        INDEPENDENCE_COLLAPSED_ONTO_ONE_MEMBER,
        assess_plan,
    )

    graph = state.get("work_queue")
    _require(
        isinstance(graph, dict) and bool(graph.get("nodes")),
        "a second concurrent worker requires a published work graph; "
        "publish one with queue_publish or run this writer alone",
    )
    assert isinstance(graph, dict)
    verdict = assess_plan(graph["nodes"])
    if INDEPENDENCE_COLLAPSED_ONTO_ONE_MEMBER not in verdict.reason_codes:
        return
    blocking = ", ".join(verdict.blocking_nodes)
    _require(
        False,
        f"work graph runs sequentially: {verdict.detail}"
        + (f"; give distinct members to {blocking}" if blocking else ""),
    )


def _text(value: Any, field: str, limit: int = 12000) -> str:
    _require(
        isinstance(value, str) and bool(value.strip()) and len(value) <= limit, f"invalid {field}"
    )
    return value


def _scope(value: Any) -> str:
    _require(isinstance(value, str), "invalid scope")
    if value in ("", "."):
        return value
    _require(
        not any(c in value for c in "\\:\x00") and not value.startswith("/"),
        "scope must be workspace relative",
    )
    _require(all(p and p not in (".", "..") for p in value.split("/")), "invalid scope")
    return value


def _contains(parent: str, child: str) -> bool:
    # Conservative across Windows and Unix hosts: a case-insensitive host must
    # never receive two writers for aliases of the same directory.
    parent, child = parent.casefold(), child.casefold()
    return parent == "." or child == parent or child.startswith(parent + "/")


def initial_state(root_session_id: str, passport: dict, members: list, limits: dict) -> dict:
    """Validate trusted routes and construct an unstarted organization."""
    _text(root_session_id, "root_session_id", 200)
    _require(isinstance(passport, dict), "invalid passport")
    for field in PASSPORT_FIELDS:
        _text(passport.get(field), field)
    _require(isinstance(limits, dict), "invalid limits")
    for field in ("max_active", "max_dispatches", "max_per_account"):
        _require(
            type(limits.get(field)) is int and 1 <= limits[field] <= 10000, f"invalid {field}"
        )
    if "time_budget_seconds" in limits:
        budget = limits["time_budget_seconds"]
        _require(type(budget) is int and 1 <= budget <= 86400, "invalid time_budget_seconds")
    _require(isinstance(members, list) and 3 <= len(members) <= 100, "invalid roster size")
    roster = deepcopy(members)
    index: dict[str, dict] = {}
    sessions = {root_session_id}
    for member in roster:
        _require(isinstance(member, dict), "invalid member")
        member_id = _text(member.get("id"), "member id", 100)
        _require(member_id not in index, "duplicate member")
        index[member_id] = member
        _require(
            isinstance(member.get("role"), str)
            and member["role"] in COUNCIL_ROLES | {"manager", "worker"},
            "invalid role",
        )
        for field in ("provider_family", "route", "account_key", "charter"):
            _text(member.get(field), field, 4000)
        _scope(member.get("scope", ""))
        member.setdefault("scope", "")
        member.setdefault("session_id", None)
        member["memory"] = []
        if member["session_id"] is not None:
            _text(member["session_id"], "session_id", 200)
            _require(member["session_id"] not in sessions, "duplicate session")
            sessions.add(member["session_id"])
    council = [m for m in roster if m["role"] in COUNCIL_ROLES]
    _require(
        len(council) == 3 and {m["role"] for m in council} == COUNCIL_ROLES,
        "exactly three council roles required",
    )
    _require(
        len({m["provider_family"].strip().lower() for m in council}) == 3,
        "three distinct council families required",
    )
    _require(
        all(
            m["provider_family"].strip().lower() not in {"unknown", "unspecified", "auto"}
            for m in council
        ),
        "council provider family must be resolved",
    )
    for member in roster:
        superior = member.get("supervisor_id")
        if member["role"] in COUNCIL_ROLES:
            _require(superior is None, "council reports to root")
            continue
        _require(isinstance(superior, str) and superior in index, "unknown supervisor")
        parent = index[superior]
        allowed = COUNCIL_ROLES if member["role"] == "manager" else COUNCIL_ROLES | {"manager"}
        _require(parent["role"] in allowed, "invalid reporting edge")
        _require(bool(member["scope"]), "subordinate scope required")
        if parent["scope"]:
            _require(_contains(parent["scope"], member["scope"]), "scope exceeds supervisor")
    workers = [m for m in roster if m["role"] == "worker"]
    for i, left in enumerate(workers):
        for right in workers[i + 1 :]:
            if left["scope"] == "." or right["scope"] == ".":
                # Explicit project-wide integration seats run exclusively;
                # reservation admission below prevents concurrent writers.
                continue
            _require(
                not (
                    _contains(left["scope"], right["scope"])
                    or _contains(right["scope"], left["scope"])
                ),
                "worker scopes overlap",
            )
    return {
        "root_session_id": root_session_id,
        "revision": 0,
        "phase": "blind",
        "passport": deepcopy(passport),
        "members": roster,
        "limits": deepcopy(limits),
        "proposals": {},
        "discussion": [],
        "decision": None,
        "reservations": {},
        "_write_versions": {"barrier": 0, "dispatch_barrier": 0, "members": {}},
    }


def _actor(state: dict, session_id: str) -> dict | None:
    if session_id == state["root_session_id"]:
        return None
    for member in state["members"]:
        if member["session_id"] == session_id:
            return member
    raise GovernanceError("session is outside this organization")


def transition(state: dict, actor_session_id: str, action: str, payload: dict) -> dict:
    """Apply one authorized operation without mutating the input state."""
    _require(isinstance(payload, dict), "invalid payload")
    result = deepcopy(state)
    actor = _actor(result, actor_session_id)
    root = actor is None
    council = actor is not None and actor["role"] in COUNCIL_ROLES
    if action == "revise":
        _require(root, "only root may revise")
        _require(
            not result.get("work_queue"), "retire the project queue before revising its roster"
        )
        _require(
            not any(r["status"] != "released" for r in result["reservations"].values()),
            "active reservations prevent revision",
        )
        replacement = initial_state(
            result["root_session_id"],
            cast(dict, payload.get("passport", result["passport"])),
            cast(list, payload.get("members", result["members"])),
            cast(dict, payload.get("limits", result["limits"])),
        )
        old_members = {m["id"]: m for m in result["members"]}
        for member in replacement["members"]:
            if member["id"] in old_members:
                member["memory"] = old_members[member["id"]]["memory"]
        replacement["reservations"] = result["reservations"]
        if "queue_history" in result:
            replacement["queue_history"] = result["queue_history"]
        for field in (
            "delivery_protocol",
            "capability_ledger",
            "delivery_proposal",
            "delivery_proposal_history",
        ):
            if field in result:
                replacement[field] = result[field]
        result = replacement
    elif action == "propose":
        _require(council and result["phase"] == "blind", "blind council proposal required")
        assert actor is not None
        _require(actor["id"] not in result["proposals"], "proposal already submitted")
        result["proposals"][actor["id"]] = _text(
            payload.get("text"), "proposal", COUNCIL_SUBMISSION_LIMIT
        )
        if len(result["proposals"]) == 3:
            result["phase"] = "debate"
    elif action == "discuss":
        _require(council and result["phase"] == "debate", "debate council member required")
        assert actor is not None
        _require(
            not any(d["member_id"] == actor["id"] for d in result["discussion"]),
            "discussion already submitted",
        )
        _require(type(payload.get("objection", False)) is bool, "invalid objection")
        result["discussion"].append(
            {
                "id": "discussion-" + actor["id"],
                "member_id": actor["id"],
                "text": _text(payload.get("text"), "discussion", COUNCIL_SUBMISSION_LIMIT),
                "objection": payload.get("objection", False),
            }
        )
    elif action == "decide":
        _require(root and result["phase"] == "debate", "root debate decision required")
        _require(len(result["discussion"]) == 3, "all council discussion required")
        summary = _text(payload.get("summary"), "decision summary")
        resolutions = payload.get("resolutions", {})
        _require(isinstance(resolutions, dict), "invalid resolutions")
        objections = {d["id"] for d in result["discussion"] if d["objection"]}
        extra = set(resolutions) - objections
        _require(not extra, "unknown resolution keys: " + ", ".join(sorted(map(str, extra))))
        missing = objections - set(resolutions)
        _require(
            not missing,
            "every objection needs a disposition; missing: " + ", ".join(sorted(missing)),
        )
        for text in resolutions.values():
            _text(text, "disposition")
        result["decision"] = {"summary": summary, "resolutions": deepcopy(resolutions)}
        result["phase"] = "ready"
    elif action == "remember":
        _require(actor is not None, "member memory requires bound member")
        assert actor is not None
        text = _text(payload.get("text"), "memory", 2000)
        _require(
            len(actor["memory"]) < 32 and sum(map(len, actor["memory"])) + len(text) <= 16000,
            "member memory limit reached",
        )
        actor["memory"].append(text)
    elif action == "reserve":
        target = next((m for m in result["members"] if m["id"] == payload.get("member_id")), None)
        _require(target is not None, "unknown member")
        assert target is not None
        _require(
            root or (actor is not None and target.get("supervisor_id") == actor["id"]),
            "wrong supervisor",
        )
        _require(
            target["role"] in COUNCIL_ROLES or result["phase"] == "ready", "project not ready"
        )
        reservation_id = _text(payload.get("reservation_id"), "reservation_id", 200)
        reservations = result["reservations"]
        _require(reservation_id not in reservations, "reservation already exists")
        active = [r for r in reservations.values() if r["status"] != "released"]
        _require(not any(r["member_id"] == target["id"] for r in active), "member already active")
        if target["role"] == "worker":
            members_by_id = {member["id"]: member for member in result["members"]}
            if any(
                members_by_id[reservation["member_id"]]["role"] == "worker"
                for reservation in active
            ):
                _require_runnable_graph(result)
            for reservation in active:
                other = members_by_id[reservation["member_id"]]
                if other["role"] == "worker":
                    _require(
                        not (
                            _contains(target["scope"], other["scope"])
                            or _contains(other["scope"], target["scope"])
                        ),
                        "active worker scope overlaps requested dispatch",
                    )
        limits = result["limits"]
        _require(len(reservations) < limits["max_dispatches"], "dispatch budget exhausted")
        _require(len(active) < limits["max_active"], "concurrency exhausted")
        member_accounts = {m["id"]: m["account_key"] for m in result["members"]}
        account_count = sum(
            member_accounts.get(r["member_id"]) == target["account_key"] for r in active
        )
        _require(account_count < limits["max_per_account"], "account concurrency exhausted")
        reservations[reservation_id] = {
            "member_id": target["id"],
            "actor_session_id": actor_session_id,
            "status": "reserved",
            "session_id": None,
        }
        if target.get("specialization") is not None:
            from omnigent.orchestration.specializations import validate_snapshot

            reservations[reservation_id]["specialization"] = validate_snapshot(
                target["specialization"]
            )
    elif action in ("bind", "release", "abandon"):
        reservation_id = _text(payload.get("reservation_id"), "reservation_id", 200)
        reservation = result["reservations"].get(reservation_id)
        _require(reservation is not None, "unknown reservation")
        _require(
            root or reservation["actor_session_id"] == actor_session_id, "wrong reservation owner"
        )
        _require(reservation["status"] != "released", "reservation already released")
        if action == "bind":
            _require(reservation["status"] == "reserved", "reservation already bound")
            session_id = _text(payload.get("session_id"), "session_id", 200)
            _require(session_id != result["root_session_id"], "cannot bind root")
            _require(
                not any(
                    m["session_id"] == session_id and m["id"] != reservation["member_id"]
                    for m in result["members"]
                ),
                "session already bound",
            )
            member = next(m for m in result["members"] if m["id"] == reservation["member_id"])
            member["session_id"] = session_id
            reservation.update(status="bound", session_id=session_id)
        elif action == "release":
            reservation["status"] = "released"
        else:
            _require(reservation["status"] == "bound", "reservation must be bound before abandon")
            reason = _text(payload.get("reason"), "release reason", 1000)
            reservation.update(
                status="released",
                release_outcome="abandoned",
                release_reason=reason,
            )
    else:
        raise GovernanceError("unknown action")
    result["revision"] = state["revision"] + 1
    versions = result.setdefault("_write_versions", {"barrier": state["revision"], "members": {}})
    # Older snapshots did not track reserve/release changes. Require a fresh
    # snapshot once before permitting parallel dispatch against their history.
    versions.setdefault("dispatch_barrier", result["revision"])
    if action == "revise" or result["phase"] != state["phase"]:
        versions["barrier"] = result["revision"]
    if action in MEMBER_SUBMISSIONS:
        assert actor is not None
        versions["members"].setdefault(actor["id"], {})[action] = result["revision"]
    if action == "bind":
        member_id = result["reservations"][payload["reservation_id"]]["member_id"]
        versions["members"].setdefault(member_id, {})["binding"] = result["revision"]
    if action in DISPATCH_ACTIONS:
        member_id = result["reservations"][payload["reservation_id"]]["member_id"]
        versions["members"].setdefault(member_id, {})["dispatch"] = result["revision"]
    return result


def dispatch_revision_compatible(
    state: dict, actor_session_id: str, action: str, payload: dict, expected_revision: int
) -> bool:
    """Allow independent launches, never a stale target, supervisor or project phase."""
    if type(expected_revision) is not int or not 0 <= expected_revision <= state["revision"]:
        return False
    if action not in DISPATCH_ACTIONS:
        return False
    if expected_revision == state["revision"]:
        return True
    versions = state.get("_write_versions")
    if versions is None or "dispatch_barrier" not in versions:
        return False
    actor = _actor(state, actor_session_id)
    actor_binding = versions["members"].get(actor["id"], {}).get("binding", 0) if actor else 0
    target_id = payload.get("member_id")
    if action != "reserve":
        reservation = state["reservations"].get(payload.get("reservation_id"))
        if reservation is None:
            return False
        target_id = reservation["member_id"]
    target = versions["members"].get(target_id, {})
    return expected_revision >= max(
        versions["barrier"],
        versions["dispatch_barrier"],
        actor_binding,
        target.get("dispatch", 0),
        target.get("binding", 0),
    )


def submission_revision_compatible(
    state: dict, actor_session_id: str, action: str, expected_revision: int
) -> bool:
    """Permit independent writes only within the same authority and phase."""
    if expected_revision == state["revision"]:
        return True
    if expected_revision > state["revision"] or action not in MEMBER_SUBMISSIONS:
        return False
    versions = state.get("_write_versions")
    if versions is None:
        # Legacy snapshots have no proof of intervening authority changes.
        return False
    actor = _actor(state, actor_session_id)
    if actor is None:
        return False
    own = versions["members"].get(actor["id"], {})
    return expected_revision >= max(versions["barrier"], own.get("binding", 0), own.get(action, 0))


def view(state: dict, actor_session_id: str) -> dict:
    """Return an authorized snapshot; blind proposals and personal memory are private."""
    actor = _actor(state, actor_session_id)
    result = deepcopy(state)
    result.pop("_write_versions", None)
    result.pop("queue_history", None)
    if actor is not None:
        result.pop("work_queue", None)
        result.pop("capability_ledger", None)
        result.pop("delivery_proposal", None)
        result.pop("delivery_proposal_history", None)
        if result["phase"] == "blind":
            result["proposals"] = {
                k: v for k, v in result["proposals"].items() if k == actor["id"]
            }
        for member in result["members"]:
            if member["id"] != actor["id"]:
                member["memory"] = []
    return result
