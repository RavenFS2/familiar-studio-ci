"""Zenith-as-idea: mission kernel against premature completion.

Not the Intelligent-Internet Zenith CLI. Encodes the control mechanisms
their report isolated: contract coverage, work/validate/gate, a blocking
attention queue, structured plan patches, and refuse-to-close while work
is runnable. Persistence and LLM calls stay outside.

WHOCPA holes this kernel makes illegal:
- close while validate/gate still pending (blind council analogue)
- ignore a failed worker (open attention)
- declare done with uncovered assertions (partial M1)
- rewrite the plan as prose instead of patch/supersede
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Literal

AssertionId = str
TaskType = Literal["work", "validate", "gate"]
TaskStatus = Literal["pending", "running", "cleared", "failed", "superseded"]
Phase = Literal[
    "empty",
    "planning",
    "running",
    "attention_needed",
    "done",
    "failed",
    "aborted",
]
CommandKind = Literal[
    "start",
    "add_assertion",
    "submit_plan",
    "start_task",
    "end_task",
    "raise_attention",
    "decide",
    "patch",
    "submit_terminal_review",
    "end_mission",
    "abort",
]

ASSERTION_ID_RE = re.compile(r"^[A-Z][A-Z0-9-]*$")
TASK_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_SUCCESSFUL_DEPENDENCY: frozenset[str] = frozenset({"cleared"})
_TERMINAL_MISSION: frozenset[str] = frozenset({"done", "failed", "aborted"})
_MAX_ID = 64
_MAX_TEXT = 4000

# WHOCPA hole: workers must not carry orchestrator spawn/close tools.
WORKER_FORBIDDEN_TOOLS: frozenset[str] = frozenset(
    {
        "sys_session_send",
        "sys_session_spawn",
        "sys_session_create",
        "sys_session_close",
        "project_delegate",
        "mission_run",
        "durable_run",
        "knowledge_library",
        "team_learning",
        "sys_council_send",
        "sys_council_stage",
        "sys_emergency_stop",
        "sys_emergency_restart",
    }
)

__all__ = [
    "ASSERTION_ID_RE",
    "TASK_ID_RE",
    "WORKER_FORBIDDEN_TOOLS",
    "AttentionItem",
    "CommandKind",
    "MissionCommand",
    "MissionDecision",
    "MissionEvent",
    "MissionSnapshot",
    "MissionTask",
    "Phase",
    "apply_command",
    "close_blocked_reason",
    "empty_snapshot",
    "replay",
    "runnable_task_ids",
    "validate_plan",
    "worker_tool_forbidden",
]


@dataclass(frozen=True)
class MissionTask:
    """One work, validate, or gate node."""

    id: str
    type: TaskType
    body: str = ""
    targets: tuple[str, ...] = ()
    skill: str | None = None
    depends_on: tuple[str, ...] = ()


@dataclass(frozen=True)
class AttentionItem:
    """Blocking item the orchestrator must decide before advancing."""

    id: str
    kind: str
    task_id: str | None
    report: str


@dataclass(frozen=True)
class MissionEvent:
    seq: int
    kind: str
    payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class MissionSnapshot:
    mission_id: str = ""
    goal: str = ""
    phase: Phase = "empty"
    history: tuple[MissionEvent, ...] = ()
    assertions: tuple[str, ...] = ()
    assertion_status: Mapping[str, str] = field(default_factory=dict)
    tasks: tuple[MissionTask, ...] = ()
    task_status: Mapping[str, TaskStatus] = field(default_factory=dict)
    attention: tuple[AttentionItem, ...] = ()
    terminal_review_done: bool | None = None
    last_error: str | None = None


@dataclass(frozen=True)
class MissionCommand:
    kind: CommandKind
    payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class MissionDecision:
    accepted: bool
    snapshot: MissionSnapshot
    reason: str | None = None
    details: tuple[str, ...] = ()


def empty_snapshot() -> MissionSnapshot:
    """Pre-start state."""
    return MissionSnapshot()


def replay(events: tuple[MissionEvent, ...] | list[MissionEvent]) -> MissionSnapshot:
    """Fold history. Order is the only clock."""
    snap = empty_snapshot()
    for event in events:
        snap = _fold(snap, event)
    return snap


def worker_tool_forbidden(tool_name: str) -> bool:
    """True if a mission worker must not see this orchestrator tool (WHOCPA)."""
    return tool_name in WORKER_FORBIDDEN_TOOLS


def validate_plan(
    assertions: tuple[str, ...] | list[str],
    tasks: tuple[MissionTask, ...] | list[MissionTask],
) -> list[str]:
    """Submit-time checks. Empty contract is illegal (WHOCPA backlog-as-prose)."""
    errors: list[str] = []
    assertion_set = set(assertions)
    if not assertion_set:
        return ["empty_contract"]
    if not tasks:
        return ["empty_task_list"]
    seen: set[str] = set()
    ids = {t.id for t in tasks}
    for task in tasks:
        if not TASK_ID_RE.fullmatch(task.id):
            errors.append(f"invalid_task_id:{task.id}")
        if task.id in seen:
            errors.append(f"duplicate_task_id:{task.id}")
        seen.add(task.id)
        if task.type == "gate":
            if task.skill is not None:
                errors.append(f"gate_with_skill:{task.id}")
            if task.body.strip():
                errors.append(f"gate_with_body:{task.id}")
            if not task.targets:
                errors.append(f"empty_targets:{task.id}")
        else:
            if not task.skill:
                errors.append(f"non_gate_without_skill:{task.id}")
            if not task.body.strip():
                errors.append(f"missing_body:{task.id}")
            if task.type == "validate" and not task.targets:
                errors.append(f"empty_targets:{task.id}")
        for dep in task.depends_on:
            if dep == task.id:
                errors.append(f"self_loop:{task.id}")
            elif dep not in ids:
                errors.append(f"dep_unknown:{task.id}->{dep}")
        for tgt in task.targets:
            if tgt not in assertion_set:
                errors.append(f"unknown_assertion:{task.id}->{tgt}")
    if _cyclic(tasks):
        errors.append("cycle_detected")
    coverers: dict[str, list[str]] = {a: [] for a in assertion_set}
    for task in tasks:
        if task.type == "work":
            for tgt in task.targets:
                if tgt in coverers:
                    coverers[tgt].append(task.id)
    for assertion, owners in coverers.items():
        if not owners:
            errors.append(f"uncovered_assertion:{assertion}")
        elif len(owners) > 1:
            errors.append(f"over_covered_assertion:{assertion}")
    return errors


def runnable_task_ids(snapshot: MissionSnapshot) -> tuple[str, ...]:
    """Tasks whose dependencies all completed successfully and are pending."""
    status = dict(snapshot.task_status)
    by_id = {t.id: t for t in snapshot.tasks}
    out: list[str] = []
    for task in snapshot.tasks:
        if status.get(task.id, "pending") != "pending":
            continue
        deps_ok = all(
            status.get(dep, "pending") in _SUCCESSFUL_DEPENDENCY for dep in task.depends_on
        )
        if deps_ok and task.id in by_id:
            out.append(task.id)
    return tuple(out)


def close_blocked_reason(snapshot: MissionSnapshot) -> str | None:
    """WHOCPA premature-close analogue. None means end_mission may proceed."""
    if snapshot.phase not in {"running", "attention_needed"}:
        return "not_running"
    if snapshot.attention:
        return "open_attention"
    if runnable_task_ids(snapshot):
        return "runnable_work_remains"
    for task in snapshot.tasks:
        st = snapshot.task_status.get(task.id, "pending")
        if st == "failed":
            return "tasks_failed"
        if st in {"pending", "running"}:
            return "tasks_not_terminal"
    for assertion in snapshot.assertions:
        if snapshot.assertion_status.get(assertion, "pending") != "passed":
            return "assertions_unpassed"
    if snapshot.terminal_review_done is not True:
        return "terminal_review_required"
    return None


def apply_command(snapshot: MissionSnapshot, command: MissionCommand) -> MissionDecision:
    """Accept one command or refuse without mutating history."""
    refusal, details = _refuse(snapshot, command)
    if refusal is not None:
        return MissionDecision(accepted=False, snapshot=snapshot, reason=refusal, details=details)
    event = MissionEvent(
        seq=len(snapshot.history) + 1,
        kind=command.kind,
        payload=dict(command.payload),
    )
    return MissionDecision(accepted=True, snapshot=_fold(snapshot, event), reason=None)


def _cyclic(tasks: tuple[MissionTask, ...] | list[MissionTask]) -> bool:
    indeg: dict[str, int] = {t.id: 0 for t in tasks}
    adj: dict[str, list[str]] = {t.id: [] for t in tasks}
    for task in tasks:
        for dep in task.depends_on:
            if dep in indeg:
                indeg[task.id] += 1
                adj[dep].append(task.id)
    queue = [tid for tid, d in indeg.items() if d == 0]
    seen = 0
    while queue:
        cur = queue.pop(0)
        seen += 1
        for nxt in adj[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                queue.append(nxt)
    return seen != len(tasks)


def _id(value: Any) -> str | None:
    if not isinstance(value, str) or not value or len(value) > _MAX_ID:
        return None
    if any(ch.isspace() for ch in value):
        return None
    return value


def _parse_tasks(raw: Any, *, allow_empty: bool = False) -> tuple[MissionTask, ...] | None:
    if not isinstance(raw, list):
        return None
    if not raw and not allow_empty:
        return None
    tasks: list[MissionTask] = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        tid = item.get("id")
        typ = item.get("type")
        if not isinstance(tid, str) or typ not in {"work", "validate", "gate"}:
            return None
        targets = item.get("targets") or []
        deps = item.get("depends_on") or []
        if not isinstance(targets, list) or not isinstance(deps, list):
            return None
        if not all(isinstance(x, str) for x in targets) or not all(
            isinstance(x, str) for x in deps
        ):
            return None
        skill = item.get("skill")
        if skill is not None and not isinstance(skill, str):
            return None
        body = item.get("body") or ""
        if not isinstance(body, str) or len(body) > _MAX_TEXT:
            return None
        tasks.append(
            MissionTask(
                id=tid,
                type=typ,
                body=body,
                targets=tuple(targets),
                skill=skill,
                depends_on=tuple(deps),
            )
        )
    return tuple(tasks)


def _refuse(
    snapshot: MissionSnapshot, command: MissionCommand
) -> tuple[str | None, tuple[str, ...]]:
    kind = command.kind
    payload = command.payload
    if snapshot.phase in _TERMINAL_MISSION:
        return "mission_terminal", ()
    if kind == "start":
        if snapshot.phase != "empty":
            return "already_started", ()
        if _id(payload.get("mission_id")) is None:
            return "invalid_mission_id", ()
        goal = payload.get("goal")
        if not isinstance(goal, str) or not goal.strip() or len(goal) > _MAX_TEXT:
            return "invalid_goal", ()
        return None, ()
    if snapshot.phase == "empty":
        return "not_started", ()
    if kind == "add_assertion":
        if snapshot.phase != "planning":
            return "not_planning", ()
        aid = payload.get("id")
        if not isinstance(aid, str) or not ASSERTION_ID_RE.fullmatch(aid):
            return "invalid_assertion_id", ()
        if aid in snapshot.assertions:
            return "duplicate_assertion", ()
        return None, ()
    if kind == "submit_plan":
        if snapshot.phase != "planning":
            return "not_planning", ()
        tasks = _parse_tasks(payload.get("tasks"))
        if tasks is None:
            return "invalid_tasks", ()
        errors = validate_plan(snapshot.assertions, tasks)
        if errors:
            return "invalid_plan", tuple(errors)
        return None, ()
    if kind == "start_task":
        if snapshot.attention or snapshot.phase == "attention_needed":
            return "open_attention", ()
        if snapshot.phase != "running":
            return "not_running", ()
        tid = payload.get("task_id")
        if tid not in runnable_task_ids(snapshot):
            return "task_not_runnable", ()
        return None, ()
    if kind == "end_task":
        if snapshot.phase != "running":
            return "not_running", ()
        tid = payload.get("task_id")
        if not isinstance(tid, str):
            return "invalid_task_id", ()
        if snapshot.task_status.get(tid) != "running":
            return "task_not_running", ()
        if not isinstance(payload.get("done"), bool):
            return "invalid_done", ()
        task = next((item for item in snapshot.tasks if item.id == tid), None)
        if task is not None and task.type == "validate" and payload.get("done") is True:
            items = payload.get("items")
            if not isinstance(items, list):
                return "invalid_validation_results", ()
            results: dict[str, bool] = {}
            for item in items:
                if (
                    not isinstance(item, dict)
                    or not isinstance(item.get("item_id"), str)
                    or not isinstance(item.get("passed"), bool)
                    or item["item_id"] in results
                ):
                    return "invalid_validation_results", ()
                results[item["item_id"]] = item["passed"]
            if set(results) != set(task.targets):
                return "invalid_validation_results", ()
        return None, ()
    if kind == "raise_attention":
        if snapshot.phase not in {"running", "attention_needed"}:
            return "not_running", ()
        kind_a = payload.get("kind")
        if kind_a not in {"node_failed", "node_attention", "gate_failed", "terminal_review"}:
            return "invalid_attention_kind", ()
        report = payload.get("report")
        if not isinstance(report, str) or not report.strip() or len(report) > _MAX_TEXT:
            return "invalid_report", ()
        return None, ()
    if kind == "decide":
        if snapshot.phase != "attention_needed":
            return "no_attention", ()
        item_id = payload.get("item_id")
        if not any(a.id == item_id for a in snapshot.attention):
            return "unknown_attention", ()
        action = payload.get("action")
        if action not in {"continue", "retry", "abort_item"}:
            return "invalid_decision", ()
        return None, ()
    if kind == "patch":
        if snapshot.phase not in {"running", "attention_needed"}:
            return "not_patchable", ()
        next_tasks, err = _patched_tasks(snapshot, payload)
        if err:
            return err, ()
        assert next_tasks is not None
        errors = validate_plan(snapshot.assertions, next_tasks)
        if errors:
            return "invalid_plan", tuple(errors)
        return None, ()
    if kind == "submit_terminal_review":
        if snapshot.phase != "running":
            return "not_running", ()
        if snapshot.attention:
            return "open_attention", ()
        if runnable_task_ids(snapshot):
            return "runnable_work_remains", ()
        if any(snapshot.task_status.get(task.id) == "failed" for task in snapshot.tasks):
            return "tasks_failed", ()
        if any(
            snapshot.task_status.get(task.id, "pending") in {"pending", "running"}
            for task in snapshot.tasks
        ):
            return "tasks_not_terminal", ()
        if any(snapshot.assertion_status.get(item) != "passed" for item in snapshot.assertions):
            return "assertions_unpassed", ()
        if not isinstance(payload.get("done"), bool):
            return "invalid_done", ()
        return None, ()
    if kind == "end_mission":
        blocked = close_blocked_reason(snapshot)
        if blocked:
            return blocked, ()
        return None, ()
    if kind == "abort":
        reason = payload.get("reason")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > _MAX_TEXT:
            return "invalid_reason", ()
        return None, ()
    return "unknown_command", ()


def _fold(snapshot: MissionSnapshot, event: MissionEvent) -> MissionSnapshot:
    kind = event.kind
    payload = dict(event.payload)
    history = (*snapshot.history, event)
    if kind == "start":
        return replace(
            snapshot,
            mission_id=str(payload["mission_id"]),
            goal=str(payload["goal"]),
            phase="planning",
            history=history,
        )
    if kind == "add_assertion":
        aid = str(payload["id"])
        statuses = dict(snapshot.assertion_status)
        statuses[aid] = "pending"
        return replace(
            snapshot,
            assertions=(*snapshot.assertions, aid),
            assertion_status=statuses,
            history=history,
        )
    if kind == "submit_plan":
        tasks = _parse_tasks(payload.get("tasks")) or ()
        tstatus: dict[str, TaskStatus] = {t.id: "pending" for t in tasks}
        return replace(
            snapshot,
            phase="running",
            tasks=tasks,
            task_status=tstatus,
            history=history,
        )
    if kind == "start_task":
        tstatus = dict(snapshot.task_status)
        tstatus[str(payload["task_id"])] = "running"
        return replace(snapshot, task_status=tstatus, history=history)
    if kind == "end_task":
        tid = str(payload["task_id"])
        done = bool(payload.get("done"))
        tstatus = dict(snapshot.task_status)
        tstatus[tid] = "cleared" if done else "failed"
        astatus = dict(snapshot.assertion_status)
        task = next((t for t in snapshot.tasks if t.id == tid), None)
        attention = snapshot.attention
        phase = snapshot.phase
        if task and task.type == "validate" and done:
            for item in payload["items"]:
                astatus[item["item_id"]] = "passed" if item["passed"] else "failed"
        if task and task.type == "gate" and done:
            for tgt in task.targets:
                if astatus.get(tgt) == "passed":
                    continue
                tstatus[tid] = "failed"
                done = False
                break
        if (not done) or payload.get("request_attention"):
            att_kind = "node_failed" if not done else "node_attention"
            item = AttentionItem(
                id=f"att-{tid}-{len(history)}",
                kind=att_kind,
                task_id=tid,
                report=str(payload.get("report") or att_kind),
            )
            attention = (*attention, item)
            phase = "attention_needed"
        return replace(
            snapshot,
            task_status=tstatus,
            assertion_status=astatus,
            attention=attention,
            phase=phase,
            history=history,
        )
    if kind == "raise_attention":
        item = AttentionItem(
            id=str(payload.get("id") or f"att-{len(history)}"),
            kind=str(payload["kind"]),
            task_id=payload.get("task_id") if isinstance(payload.get("task_id"), str) else None,
            report=str(payload["report"]),
        )
        return replace(
            snapshot,
            attention=(*snapshot.attention, item),
            phase="attention_needed",
            history=history,
        )
    if kind == "decide":
        item_id = str(payload["item_id"])
        action = str(payload["action"])
        remaining = tuple(a for a in snapshot.attention if a.id != item_id)
        tstatus = dict(snapshot.task_status)
        decided = next((a for a in snapshot.attention if a.id == item_id), None)
        if action == "retry" and decided and decided.task_id:
            tstatus[decided.task_id] = "pending"
        if action == "abort_item" and decided and decided.task_id:
            tstatus[decided.task_id] = "failed"
        phase: Phase = "running" if not remaining else "attention_needed"
        return replace(
            snapshot,
            attention=remaining,
            task_status=tstatus,
            phase=phase,
            history=history,
        )
    if kind == "submit_terminal_review":
        done = bool(payload["done"])
        if done:
            return replace(snapshot, terminal_review_done=True, history=history)
        item = AttentionItem(
            id=f"att-terminal-{len(history)}",
            kind="terminal_review",
            task_id=None,
            report=str(payload.get("report") or "terminal_review_failed"),
        )
        return replace(
            snapshot,
            terminal_review_done=False,
            attention=(*snapshot.attention, item),
            phase="attention_needed",
            history=history,
        )
    if kind == "end_mission":
        return replace(snapshot, phase="done", history=history)
    if kind == "abort":
        return replace(
            snapshot,
            phase="aborted",
            last_error=str(payload["reason"]),
            history=history,
        )
    if kind == "patch":
        next_tasks, _err = _patched_tasks(snapshot, payload)
        tstatus = dict(snapshot.task_status)
        cancel = payload.get("cancel") or []
        supersede = payload.get("supersede") or {}
        if isinstance(cancel, list):
            for tid in cancel:
                if isinstance(tid, str):
                    tstatus[tid] = "superseded"
        if isinstance(supersede, dict):
            for old in supersede:
                if isinstance(old, str):
                    tstatus[old] = "superseded"
        if next_tasks:
            for task in next_tasks:
                tstatus.setdefault(task.id, "pending")
                if task.type in {"validate", "gate"}:
                    tstatus[task.id] = "pending"
            return replace(
                snapshot,
                tasks=next_tasks,
                task_status=tstatus,
                assertion_status=dict.fromkeys(snapshot.assertions, "pending"),
                terminal_review_done=None,
                history=history,
            )
        return replace(snapshot, history=history)
    return replace(snapshot, history=history)


def _patched_tasks(
    snapshot: MissionSnapshot, payload: Mapping[str, Any]
) -> tuple[tuple[MissionTask, ...] | None, str | None]:
    cancel = payload.get("cancel") or []
    supersede = payload.get("supersede") or {}
    add_raw = payload.get("add") if "add" in payload else []
    added = _parse_tasks(add_raw, allow_empty=True)
    if added is None:
        return None, "invalid_tasks"
    if not isinstance(cancel, list) or not all(isinstance(x, str) for x in cancel):
        return None, "invalid_cancel"
    if not isinstance(supersede, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in supersede.items()
    ):
        return None, "invalid_supersede"
    cancel_set = set(cancel)
    mapping = dict(supersede)
    kept: list[MissionTask] = []
    for task in snapshot.tasks:
        if task.id in cancel_set or task.id in mapping:
            continue
        deps = tuple(mapping.get(d, d) for d in task.depends_on)
        kept.append(
            MissionTask(
                id=task.id,
                type=task.type,
                body=task.body,
                targets=task.targets,
                skill=task.skill,
                depends_on=deps,
            )
        )
    return (*kept, *added), None
