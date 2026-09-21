"""Versioned, JSON-only project organization transitions for chat tools."""

from __future__ import annotations

import time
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
#: How many bounded pre-approvals one project may hold at once. A grant widens
#: what runs without asking, so the set stays small enough for its owner to read
#: in one sitting; replacing an existing id is always possible at the ceiling.
GRANT_LIMIT = 32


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


def _require_delivery_protocol(passport: dict) -> None:
    """Require the production protocol before development, not after it.

    A project once built what it was asked for and could not ship it:
    no deploy command existed and nobody had server access. Both facts
    were true from the first minute and surfaced in the last, because
    the passport's eight fields are free prose and nothing ever asked.

    The flag is opt-in, so every existing project keeps its passport
    unchanged. A protocol that is supplied is validated whether or not
    the flag is set — an unchecked protocol is the free text this rule
    replaces.
    """
    from omnigent.orchestration.delivery_protocol import (
        PROTOCOL_FIELDS,
        protocol_failure_detail,
        validate_delivery_protocol,
    )

    target = passport.get("production_target")
    if "production_target" in passport:
        _require(type(target) is bool, "invalid production_target; expected true or false")
    protocol = passport.get("delivery_protocol")
    if protocol is None:
        _require(
            not target,
            "production_target requires a delivery_protocol naming " + ", ".join(PROTOCOL_FIELDS),
        )
        return
    ok, codes, details = validate_delivery_protocol(protocol)
    _require(ok, "invalid delivery_protocol: " + protocol_failure_detail(codes, details))


def _council_seat_ids(state: dict) -> list[str]:
    """Council seat ids in roster order; the roster defines the quorum."""
    return [member["id"] for member in state["members"] if member["role"] in COUNCIL_ROLES]


def _seat_timeout(state: dict) -> int:
    from omnigent.orchestration.council_quorum import DEFAULT_SEAT_TIMEOUT_SECONDS

    timeout = state.get("limits", {}).get("council_seat_timeout_seconds")
    return timeout if type(timeout) is int else DEFAULT_SEAT_TIMEOUT_SECONDS


def _round_verdict(state: dict, phase: str, now: float) -> Any:
    """Ask the quorum kernel whether the open round may close.

    One seat that never submitted used to hold a whole wave: the phase
    advanced only on a unanimous round, and the declared time budget
    was reported and never enforced. The kernel needs the round's own
    opening timestamp, which ``transition`` stamps into ``timing``
    from the same server clock the budget is anchored to.
    """
    from omnigent.orchestration.council_quorum import evaluate_quorum

    seats = _council_seat_ids(state)
    if phase == "blind":
        submitted = [seat for seat in seats if seat in state["proposals"]]
        opened_at = state.get("timing", {}).get("blind_opened_at")
    else:
        spoken = {entry["member_id"] for entry in state["discussion"]}
        submitted = [seat for seat in seats if seat in spoken]
        opened_at = state.get("timing", {}).get("debate_opened_at")
    return evaluate_quorum(seats, submitted, opened_at, now, seat_timeout_s=_seat_timeout(state))


def _record_absence(result: dict, phase: str, absent: tuple[str, ...], timeout: int) -> str:
    """Write non-participation into the record instead of forgetting it.

    A round that closed without a seat and says nothing about it is
    indistinguishable from a unanimous one. The absence is kept as a
    dissent entry, which is what the council contract already calls a
    minority position a decision must not erase.
    """
    detail = f"no submission within {timeout}s"
    result["absent_seats"] = list(absent)
    dissents = result.setdefault("dissents", [])
    for seat in absent:
        entry = {
            "id": "absent-" + seat,
            "member_id": seat,
            "phase": phase,
            "kind": "absent",
            "detail": detail,
        }
        if entry not in dissents:
            dissents.append(entry)
    return detail


def _open_debate(result: dict, verdict: Any, now: float) -> None:
    """Close the blind round, stamping when the debate became available."""
    result["phase"] = "debate"
    result.setdefault("timing", {})["debate_opened_at"] = now
    if verdict.absent:
        _record_absence(result, "blind", verdict.absent, _seat_timeout(result))


def _apply_decision(
    result: dict, action: str, payload: dict, actor: dict | None, root: bool, now: float
) -> None:
    """Open, answer or withdraw one external question.

    Prices, QA judgements and publication methods are decisions nobody
    on the team is allowed to take, and they used to live as prose in a
    task assignment. The only mechanism that actually waited for a
    person halted the entire mission, so a question about checkout also
    stopped the documentation. Here a question names the nodes it
    blocks and nothing else waits.
    """
    from omnigent.orchestration.decision_registry import (
        DecisionError,
        answer_decision,
        open_decision,
        withdraw_decision,
    )

    decisions = result.setdefault("decisions", {})
    try:
        if action == "decision_open":
            _require(
                root or (actor is not None and actor["role"] in COUNCIL_ROLES | {"manager"}),
                "only root or a manager may open a decision",
            )
            blocks = payload.get("blocks", [])
            graph = result.get("work_queue")
            if isinstance(graph, dict) and isinstance(blocks, list):
                # A published plan is the authority on what a node id
                # means. Before publication there is nothing to check
                # against, and refusing the question then would push it
                # back into prose.
                from omnigent.orchestration.project_work_queue import all_queue_nodes

                known = all_queue_nodes(graph)
                unknown = sorted(str(node) for node in blocks if node not in known)
                _require(not unknown, "unknown queue node: " + ", ".join(unknown))
            decision_id, item = open_decision(
                decisions,
                question=payload.get("question"),
                responsible=payload.get("responsible"),
                opened_at=now,
                blocks=blocks,
                draft_message=payload.get("draft_message"),
                decision_id=payload.get("decision_id"),
            )
            decisions[decision_id] = item
            return
        _require(root, f"only root may {action.removeprefix('decision_')} a decision")
        decision_id = payload.get("decision_id")
        if action == "decision_answer":
            item = answer_decision(decisions, decision_id, payload.get("answer"), resolved_at=now)
        else:
            item = withdraw_decision(decisions, decision_id, resolved_at=now)
        decisions[item["id"]] = item
    except DecisionError as exc:
        raise GovernanceError(str(exc)) from exc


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
    _require_delivery_protocol(passport)
    _require(isinstance(limits, dict), "invalid limits")
    for field in ("max_active", "max_dispatches", "max_per_account"):
        _require(
            type(limits.get(field)) is int and 1 <= limits[field] <= 10000, f"invalid {field}"
        )
    for field in ("time_budget_seconds", "council_seat_timeout_seconds"):
        if field in limits:
            value = limits[field]
            _require(type(value) is int and 1 <= value <= 86400, f"invalid {field}")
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


def transition(
    state: dict, actor_session_id: str, action: str, payload: dict, *, now: float | None = None
) -> dict:
    """Apply one authorized operation without mutating the input state.

    :param now: Server time for round timing, from the same clock the
        route anchors ``timing`` to. Defaults to the current time so
        every existing caller keeps its behaviour.
    """
    _require(isinstance(payload, dict), "invalid payload")
    now = time.time() if now is None else now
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
        verdict = _round_verdict(result, "blind", now)
        if verdict.advance:
            _open_debate(result, verdict, now)
    elif action == "advance":
        # The chair's explicit escape from a stalled round. A seat that
        # never answers cannot be waited on forever, and until this
        # existed the only recovery was editing the stored state.
        _require(root, "only root may advance a council round")
        _require(
            result["phase"] == "blind",
            f"advance closes the blind round; this project is in phase {result['phase']}",
        )
        verdict = _round_verdict(result, "blind", now)
        _require(
            verdict.advance,
            "the blind round cannot close yet: " + ", ".join(verdict.reason_codes),
        )
        _open_debate(result, verdict, now)
    elif action == "replace_seat":
        _require(root, "only root may replace a council seat")
        _require(
            result["phase"] != "ready",
            "replace a council seat before the decision is recorded",
        )
        seat = next((m for m in result["members"] if m["id"] == payload.get("member_id")), None)
        _require(
            seat is not None and seat["role"] in COUNCIL_ROLES, "replace_seat names a council seat"
        )
        assert seat is not None
        _require(
            not any(
                reservation["member_id"] == seat["id"]
                for reservation in result["reservations"].values()
                if reservation["status"] != "released"
            ),
            "member is active; release its dispatch before replacing the seat",
        )
        previous = {
            key: seat.get(key) for key in ("route", "model", "provider_family", "session_id")
        }
        for field in ("route", "provider_family", "account_key"):
            if field in payload:
                seat[field] = _text(payload[field], field, 4000)
        for field in ("model", "harness", "provider"):
            # A route legitimately resolves no explicit provider or model;
            # the route facts carry that as None and it is not a defect.
            if field in payload:
                value = payload[field]
                _require(
                    value is None or (isinstance(value, str) and len(value) <= 4000),
                    f"invalid {field}",
                )
                seat[field] = value
        # The replacement seat starts unbound: its predecessor's session
        # holds the old model's context and must not answer as the new one.
        seat["session_id"] = None
        council = [m for m in result["members"] if m["role"] in COUNCIL_ROLES]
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
        result["proposals"].pop(seat["id"], None)
        result["discussion"] = [
            entry for entry in result["discussion"] if entry["member_id"] != seat["id"]
        ]
        result.setdefault("seat_replacements", []).append(
            {"member_id": seat["id"], "at": now, "previous": previous}
        )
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
        verdict = _round_verdict(result, "debate", now)
        _require(
            verdict.advance, "the debate cannot close yet: " + ", ".join(verdict.reason_codes)
        )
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
        accepted = deepcopy(resolutions)
        if verdict.absent:
            # A seat that never spoke is a recorded non-participation, not
            # a silent assent: the decision carries it like any dissent.
            detail = _record_absence(result, "debate", verdict.absent, _seat_timeout(result))
            for seat_id in verdict.absent:
                accepted["absent-" + seat_id] = f"absent: {detail}"
        result["decision"] = {"summary": summary, "resolutions": accepted}
        result["phase"] = "ready"
    elif action in ("decision_open", "decision_answer", "decision_withdraw"):
        _apply_decision(result, action, payload, actor, root, now)
    elif action == "remember":
        _require(actor is not None, "member memory requires bound member")
        assert actor is not None
        text = _text(payload.get("text"), "memory", 2000)
        _require(
            len(actor["memory"]) < 32 and sum(map(len, actor["memory"])) + len(text) <= 16000,
            "member memory limit reached",
        )
        actor["memory"].append(text)
    elif action in ("grant_add", "grant_revoke"):
        # A grant is the chair's bounded pre-approval of named commands on named
        # repos — the durable answer to a project that kept parking on approval
        # for work its owner had already authorized. Chair-only, because it
        # widens what the platform runs without asking; the ceiling on what a
        # grant may say (mandatory bounded expiry, named repos, never an
        # irreversible form) lives in :mod:`omnigent.runtime.project_grants` and
        # is code rather than payload.
        from omnigent.runtime.project_grants import GrantError, normalize_grant

        _require(root, "only root may manage project grants")
        grants = result.setdefault("grants", {})
        if action == "grant_add":
            try:
                grant = normalize_grant(payload.get("grant"), granted_by=actor_session_id)
            except GrantError as exc:
                raise GovernanceError(str(exc)) from exc
            _require(
                grant["id"] in grants or len(grants) < GRANT_LIMIT,
                f"project grant budget exhausted ({GRANT_LIMIT})",
            )
            grants[grant["id"]] = grant
        else:
            grant_id = _text(payload.get("grant_id"), "grant_id", 100)
            _require(grant_id in grants, "unknown grant")
            del grants[grant_id]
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
    if action in ("revise", "replace_seat") or result["phase"] != state["phase"]:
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
