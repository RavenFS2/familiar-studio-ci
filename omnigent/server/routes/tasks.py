"""REST API routes for tasks (``/v1/tasks``).

FS-TASK-ENTITY-01. A task is the durable unit of work: declared before
anything runs, carrying a machine-checkable definition of done, and
closed with a verdict and a reason. These endpoints are the production
path that the platform's previous ``tasks`` table never had — upstream
dropped that one in ``b9c1d2e3f4a5`` precisely because nothing created
rows in it.

Every refusal comes from
:mod:`omnigent.orchestration.task_acceptance` by way of
:class:`~omnigent.stores.task_store.TaskStore`, never from a rule
re-implemented here: this module maps HTTP to the store and back. A
refused transition is a ``400`` whose message names the reason codes,
and nothing is written.

Attribution, not ownership: ``created_by`` records who declared a task
or recorded a check. Tasks are not owner-private the way projects are —
work is handed between agents, sessions, and people, and a task that
only its declarer could read would break the handover it exists to
support.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from omnigent.entities import Task, TaskAcceptanceCheck
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.orchestration.task_acceptance import DRAFT, READY, RUNNING, STATES
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server.auth import AuthProvider
from omnigent.server.routes._auth_helpers import attribution_user, require_user
from omnigent.stores.task_store import (
    PLATFORM_OBSERVATION_RUNNER_REQUIRED,
    TaskRefusal,
    TaskStore,
)

#: Module-level singleton so the repeatable ``state`` filter keeps its
#: FastAPI semantics without a call in an argument default.
_STATE_FILTER = Query(default=None)


def _task_response(task: Task) -> dict[str, Any]:
    """Convert a :class:`Task` entity to its API response shape.

    :param task: The entity to convert.
    :returns: Dict describing the task, including the derived
        ``machine_checkable`` flag so a caller can tell work closed by a
        check apart from work closed by a person's word.
    """
    return {
        "id": task.id,
        "object": "task",
        "goal": task.goal,
        "acceptance": {"kind": task.acceptance_kind, "spec": dict(task.acceptance_spec)},
        "machine_checkable": task.is_machine_checkable,
        "state": task.state,
        "closed": task.is_closed,
        "attempts": task.attempts,
        "max_attempts": task.max_attempts,
        "conversation_id": task.conversation_id,
        "parent_task_id": task.parent_task_id,
        "terminal_reason": task.terminal_reason,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "closed_at": task.closed_at,
        "created_by": task.created_by,
    }


def _check_response(check: TaskAcceptanceCheck) -> dict[str, Any]:
    """Convert a :class:`TaskAcceptanceCheck` to its API response shape.

    :param check: The entity to convert.
    :returns: Dict describing the check.
    """
    return {
        "id": check.id,
        "object": "task_acceptance_check",
        "task_id": check.task_id,
        "seq": check.seq,
        "attempt": check.attempt,
        "kind": check.kind,
        "outcome": check.outcome,
        "provenance": check.provenance,
        "detail": dict(check.detail),
        "evidence": check.evidence,
        "created_at": check.created_at,
        "created_by": check.created_by,
    }


def _refused(error: TaskRefusal) -> OmnigentError:
    """Map a store refusal to the HTTP error that reports it.

    The reason codes are the actionable part of a refusal, so they go in
    the message: a caller that cannot start a task needs to know it was
    the acceptance criterion, not the attempt budget. The details go in
    too when the refusal has them — a bare
    ``TRANSITION_ACCEPTANCE_INVALID`` does not say which field of the
    criterion is wrong, and the orchestrator answered that by re-sending
    the same malformed criterion 25 times in 36 hours (2026-09-07).

    :param error: The refusal raised by the store.
    :returns: An :class:`OmnigentError` with ``invalid_input``.
    """
    message = f"{error}. Reason codes: {', '.join(error.reason_codes)}"
    if error.details:
        message = f"{message}. {'; '.join(error.details)}"
    return OmnigentError(message, code=ErrorCode.INVALID_INPUT)


def _not_found(task_id: str) -> OmnigentError:
    """Build the 404 for an unknown task.

    :param task_id: The id that was not found.
    :returns: An :class:`OmnigentError` with ``not_found``.
    """
    return OmnigentError(f"Task {task_id} not found", code=ErrorCode.NOT_FOUND)


def create_tasks_router(
    task_store: TaskStore,
    auth_provider: AuthProvider | None = None,
) -> APIRouter:
    """Build the tasks router (``/v1/tasks``).

    :param task_store: The store backing task persistence and, with it,
        the lifecycle gate.
    :param auth_provider: Auth provider used to identify the requesting
        user. ``None`` in single-user mode (attribution is ``None``).
    :returns: A configured :class:`APIRouter`.
    """
    router = APIRouter()

    async def _load(task_id: str) -> Task:
        """Load a task or raise the 404.

        :param task_id: The task to load.
        :returns: The task.
        :raises OmnigentError: 404 when it does not exist.
        """
        task = await asyncio.to_thread(task_store.get, task_id)
        if task is None:
            raise _not_found(task_id)
        return task

    @router.post("/tasks/reconciliation")
    async def reconcile_tasks(request: Request, body: dict[str, Any]) -> dict[str, Any]:
        """Dry-run by default. Applying requires exact preview records, never client decisions."""
        user_id = require_user(request, auth_provider)
        dry_run = body.get("dry_run", True)
        expected = body.get("expected")
        fields = {
            "task_id",
            "before_state",
            "expected_updated_at",
            "last_check_seq",
            "action",
            "reason",
            "after_state",
        }
        if type(dry_run) is not bool or set(body) - {"dry_run", "expected"}:
            raise HTTPException(422, "Invalid reconciliation request")
        if (not dry_run and not expected) or (
            expected is not None
            and (
                not isinstance(expected, list)
                or len(expected) > 500
                or any(
                    not isinstance(item, dict)
                    or set(item) != fields
                    or not isinstance(item.get("task_id"), str)
                    or len(item["task_id"]) != 32
                    or any(c not in "0123456789abcdef" for c in item["task_id"])
                    or type(item.get("expected_updated_at")) is not int
                    or type(item.get("last_check_seq")) is not int
                    for item in expected
                )
            )
        ):
            raise HTTPException(422, "Explicit preview records required")
        try:
            data = await asyncio.to_thread(
                task_store.reconcile_tasks,
                expected=expected,
                dry_run=dry_run,
                actor=attribution_user(user_id),
            )
        except TaskRefusal as exc:
            raise HTTPException(409, {"code": "reconciliation_conflict"}) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"dry_run": dry_run, "data": data}

    @router.post("/tasks")
    async def create_task(request: Request, body: dict[str, Any]) -> dict[str, Any]:
        """Declare a task, optionally starting it immediately.

        The task is always persisted in ``draft`` first; ``start`` then
        asks for the ``ready`` transition, which is where an unusable
        acceptance criterion is refused. Declaring and starting are kept
        as two steps on purpose — a draft with a broken criterion is a
        thing you can fix, not a request you have to resubmit.

        :param request: The incoming request, used for attribution.
        :param body: ``goal`` and ``acceptance`` are required;
            ``max_attempts``, ``conversation_id``, ``parent_task_id``
            and ``start`` are optional.
        :returns: The persisted task.
        :raises OmnigentError: 401 in multi-user mode without identity;
            ``invalid_input`` for a malformed body or a refused start.
        """
        user_id = require_user(request, auth_provider)
        acceptance = body.get("acceptance")
        if not isinstance(acceptance, dict):
            raise OmnigentError(
                "acceptance must be an object with 'kind' and 'spec'",
                code=ErrorCode.INVALID_INPUT,
            )
        spec = acceptance.get("spec") or {}
        if not isinstance(spec, dict):
            # ``Task.__post_init__`` calls ``dict(acceptance_spec)``, which
            # raises ValueError for a string or a list — the same unhandled
            # 500 ("dictionary update sequence element #0 has length 1; 2 is
            # required") that the acceptance-check ``detail`` used to give.
            raise OmnigentError(
                "acceptance.spec must be an object of kind-specific fields, "
                'e.g. {"command": "pytest -q"}; got '
                f"{type(spec).__name__}",
                code=ErrorCode.INVALID_INPUT,
            )
        max_attempts = body.get("max_attempts", 1)
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int):
            # ``int(...)`` on a string or a list raises out of the route as a
            # 500 whose message names neither the field nor the expectation.
            raise OmnigentError(
                "max_attempts must be an integer of at least 1; got "
                f"{type(max_attempts).__name__}",
                code=ErrorCode.INVALID_INPUT,
            )
        try:
            task = await asyncio.to_thread(
                lambda: task_store.create(
                    goal=str(body.get("goal", "")),
                    acceptance_kind=str(acceptance.get("kind", "")),
                    acceptance_spec=spec,
                    max_attempts=max_attempts,
                    conversation_id=body.get("conversation_id"),
                    parent_task_id=body.get("parent_task_id"),
                    created_by=attribution_user(user_id),
                )
            )
        except TaskRefusal as error:
            raise _refused(error) from error
        if body.get("start"):
            try:
                task = await asyncio.to_thread(task_store.transition, task.id, "ready")
            except TaskRefusal as error:
                raise _refused(error) from error
        return _task_response(task)

    @router.get("/tasks")
    async def list_tasks(
        request: Request,
        conversation_id: str | None = None,
        parent_task_id: str | None = None,
        state: list[str] | None = _STATE_FILTER,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """List tasks, newest first.

        :param request: The incoming request, used for auth only.
        :param conversation_id: Restrict to tasks bound to this session.
        :param parent_task_id: Restrict to children of this task.
        :param state: Restrict to these lifecycle states; repeatable.
        :param limit: Maximum rows to return (1–500).
        :param offset: Rows to skip.
        :returns: ``{"object": "list", "data": [...]}``.
        :raises OmnigentError: 401 in multi-user mode without identity;
            ``invalid_input`` for an unknown state filter.
        """
        require_user(request, auth_provider)
        unknown = [item for item in (state or []) if item not in STATES]
        if unknown:
            raise OmnigentError(
                f"Unknown task state filter: {', '.join(unknown)}",
                code=ErrorCode.INVALID_INPUT,
            )
        tasks = await asyncio.to_thread(
            lambda: task_store.list_tasks(
                conversation_id=conversation_id,
                parent_task_id=parent_task_id,
                states=state,
                limit=max(1, min(limit, 500)),
                offset=max(0, offset),
            )
        )
        return {"object": "list", "data": [_task_response(task) for task in tasks]}

    @router.post("/tasks/{task_id}/cancelled-attempt", include_in_schema=False)
    async def cancelled_attempt(
        request: Request, task_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Accept cancellation receipts only from the task session's bound runner."""
        require_user(request, auth_provider)
        token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
        if not token:
            raise OmnigentError("Bound runner receipt required", code=ErrorCode.FORBIDDEN)
        conversation_id = body.get("conversation_id")
        attempts = body.get("attempts")
        if (
            not isinstance(conversation_id, str)
            or not isinstance(attempts, int)
            or isinstance(attempts, bool)
        ):
            raise OmnigentError("Cancellation snapshot required", code=ErrorCode.INVALID_INPUT)
        changed = await asyncio.to_thread(
            task_store.abandon_cancelled_attempt,
            task_id,
            conversation_id=conversation_id,
            attempts=attempts,
            runner_id=token_bound_runner_id(token),
        )
        current = changed or await _load(task_id)
        return {"changed": changed is not None, "task": _task_response(current)}

    @router.get("/tasks/metrics")
    async def task_metrics(
        request: Request,
        days: float | None = Query(default=7, gt=0),
        limit: int = Query(default=10_000, ge=1, le=100_000),
        stalled_after_hours: float = Query(default=6, gt=0),
    ) -> dict[str, Any]:
        """Report windowed completion and all-time open backlog.

        The same pure report the ``python -m omnigent.task_metrics`` CLI
        prints, served by the running server so the number is readable
        where the work happens instead of by opening the database by hand.
        ``verified_rate`` is the one to read: a high completion rate over a
        low verified rate describes a system that agrees with itself.
        Backlog fields (stalled counts, oldest idle and attention_required)
        cover all open tasks, independently of days and limit.

        :param request: The incoming request, used for auth only.
        :param days: Window length in days, counted back from now;
            ``0`` is not allowed (use a large value for "all time").
        :param limit: Maximum tasks read for the window.
        :param stalled_after_hours: Idle hours after which an open task is
            counted as stalled. ``stalled_open`` answers the question the
            completion rate cannot: how much open work is nobody moving.
        :returns: The report as a JSON object plus the window it covers.
        :raises OmnigentError: 401 without identity.
        """
        from omnigent.task_metrics.report import build_report, to_dict

        require_user(request, auth_provider)
        since = None if days is None else int(time.time() - days * 86_400)
        outcomes = await asyncio.to_thread(lambda: task_store.outcomes(since=since, limit=limit))
        body = to_dict(build_report(outcomes, stalled_after_s=int(stalled_after_hours * 3600)))
        body.update(
            await asyncio.to_thread(
                task_store.backlog_metrics,
                now=int(time.time()),
                stalled_after_s=int(stalled_after_hours * 3600),
            )
        )
        body["window_days"] = days
        body["since"] = since
        return body

    @router.get("/tasks/recovery")
    async def recovery_queue(
        request: Request,
        limit: int = Query(default=100, ge=1, le=500),
        stalled_after_hours: float = Query(default=6, gt=0),
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """List safe recovery actions without launching or replaying work.

        ``resume_check`` tells a caller to run a fresh acceptance observation;
        it is never a command to rerun an agent turn.  All other stale or
        ambiguous work is explicitly attention-required.
        """
        from omnigent.task_metrics.recovery import build_recovery_queue

        require_user(request, auth_provider)

        def _read_candidates() -> list[tuple[Task, list[TaskAcceptanceCheck]]]:
            if task_id is not None:
                task = task_store.get(task_id)
                return [(task, task_store.list_checks(task.id))] if task is not None else []
            tasks = task_store.list_tasks(states=[DRAFT, READY, RUNNING], limit=limit, offset=0)
            return [(task, task_store.list_checks(task.id)) for task in tasks]

        candidates = await asyncio.to_thread(
            lambda: build_recovery_queue(
                _read_candidates(), stalled_after_s=int(stalled_after_hours * 3600)
            )
        )
        return {
            "object": "list",
            "data": [
                {
                    "object": "task_recovery_candidate",
                    "task": _task_response(candidate.task),
                    "reason": candidate.reason,
                    "action": candidate.action,
                    "interruption": None
                    if candidate.interruption is None
                    else dict(candidate.interruption),
                }
                for candidate in candidates
            ],
            "limit": limit,
            "stalled_after_s": int(stalled_after_hours * 3600),
        }

    @router.get("/tasks/{task_id}")
    async def get_task(request: Request, task_id: str) -> dict[str, Any]:
        """Fetch one task.

        :param request: The incoming request, used for auth only.
        :param task_id: The task to fetch.
        :returns: The task.
        :raises OmnigentError: 401 without identity; 404 when unknown.
        """
        require_user(request, auth_provider)
        return _task_response(await _load(task_id))

    @router.put("/tasks/{task_id}/acceptance")
    async def set_acceptance(
        request: Request, task_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Re-declare a draft task's acceptance criterion.

        :param request: The incoming request, used for auth only.
        :param task_id: The task to amend.
        :param body: ``kind`` and ``spec``.
        :returns: The updated task.
        :raises OmnigentError: 401 without identity; 404 when unknown;
            ``invalid_input`` when the task has left ``draft`` or the
            criterion is unusable.
        """
        require_user(request, auth_provider)
        await _load(task_id)
        try:
            task = await asyncio.to_thread(
                lambda: task_store.set_acceptance(
                    task_id,
                    acceptance_kind=str(body.get("kind", "")),
                    acceptance_spec=body.get("spec") or {},
                )
            )
        except TaskRefusal as error:
            raise _refused(error) from error
        return _task_response(task)

    @router.put("/tasks/{task_id}/conversation")
    async def bind_conversation(
        request: Request, task_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Point an open task at the session currently carrying it.

        :param request: The incoming request, used for auth only.
        :param task_id: The task to bind.
        :param body: ``conversation_id``, or ``null`` to unbind.
        :returns: The updated task.
        :raises OmnigentError: 401 without identity; 404 when unknown;
            ``invalid_input`` when the task is closed.
        """
        require_user(request, auth_provider)
        await _load(task_id)
        try:
            task = await asyncio.to_thread(
                task_store.bind_conversation, task_id, body.get("conversation_id")
            )
        except TaskRefusal as error:
            raise _refused(error) from error
        return _task_response(task)

    @router.post("/tasks/{task_id}/transitions")
    async def transition_task(
        request: Request, task_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Ask for one lifecycle change.

        The only way a task's state ever moves. The store evaluates the
        edge against the task's own row and its recorded checks; a
        refusal writes nothing and names its reason codes.

        :param request: The incoming request, used for auth only.
        :param task_id: The task to transition.
        :param body: ``target_state`` and, for a closing transition,
            ``terminal_reason``.
        :returns: The updated task.
        :raises OmnigentError: 401 without identity; 404 when unknown;
            ``invalid_input`` when the transition is refused.
        """
        require_user(request, auth_provider)
        await _load(task_id)
        try:
            if "recovery" in body:
                token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
                if not token:
                    raise OmnigentError("Bound runner required", code=ErrorCode.FORBIDDEN)
                recovery = body["recovery"]
                if (
                    not isinstance(recovery, dict)
                    or type(recovery.get("expected_attempt")) is not int
                ):
                    raise OmnigentError("Recovery snapshot required", code=ErrorCode.INVALID_INPUT)
                task = await asyncio.to_thread(
                    task_store.transition_recovery,
                    task_id,
                    str(body.get("target_state", "")),
                    runner_id=token_bound_runner_id(token),
                    expected_attempt=recovery["expected_attempt"],
                    check_id=recovery.get("check_id"),
                )
                return _task_response(task)
            task = await asyncio.to_thread(
                lambda: task_store.transition(
                    task_id,
                    str(body.get("target_state", "")),
                    terminal_reason=body.get("terminal_reason"),
                )
            )
        except TaskRefusal as error:
            if error.reason_codes == (PLATFORM_OBSERVATION_RUNNER_REQUIRED,):
                raise OmnigentError(str(error), code=ErrorCode.FORBIDDEN) from error
            raise _refused(error) from error
        return _task_response(task)

    @router.post("/tasks/{task_id}/acceptance-checks")
    async def record_check(request: Request, task_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """Record one evaluation of the task's acceptance criterion.

        The attempt number and criterion kind are stamped by the store
        from the task's own row; a caller cannot claim a check belongs
        to an attempt other than the running one.

        :param request: The incoming request, used for attribution.
        :param task_id: The task the check was performed for.
        :param body: ``outcome`` and ``provenance`` are required;
            ``detail`` and ``evidence`` are optional.
        :returns: The persisted check.
        :raises OmnigentError: 401 without identity; 404 when unknown;
            ``invalid_input`` for an unknown outcome or tier, a closed task,
            or a ``detail`` that is not a JSON object.
        """
        user_id = require_user(request, auth_provider)
        await _load(task_id)
        detail = body.get("detail") or {}
        if not isinstance(detail, dict):
            # ``TaskAcceptanceCheck.__post_init__`` calls ``dict(detail)``, which
            # raises ValueError for a list or a string and surfaced as an
            # unhandled 500 ("dictionary update sequence element #0 has length
            # 1; 2 is required"). The agent then retried the same shape five
            # times in a row with no idea which field was wrong (2026-09-07).
            raise OmnigentError(
                "detail must be an object of kind-specific facts, e.g. "
                '{"exit_code": 0}; got '
                f"{type(detail).__name__}",
                code=ErrorCode.INVALID_INPUT,
            )
        provenance = str(body.get("provenance", ""))
        try:
            if provenance == "platform_observed":
                token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
                if not token:
                    raise OmnigentError(
                        "Bound runner receipt required for platform-observed acceptance",
                        code=ErrorCode.FORBIDDEN,
                    )
                check = await asyncio.to_thread(
                    lambda: task_store.record_platform_check_for_runner(
                        task_id,
                        runner_id=token_bound_runner_id(token),
                        outcome=str(body.get("outcome", "")),
                        detail=detail,
                        evidence=body.get("evidence"),
                        created_by=attribution_user(user_id),
                    )
                )
            else:
                check = await asyncio.to_thread(
                    lambda: task_store.record_check(
                        task_id,
                        outcome=str(body.get("outcome", "")),
                        provenance=provenance,
                        detail=detail,
                        evidence=body.get("evidence"),
                        created_by=attribution_user(user_id),
                    )
                )
        except TaskRefusal as error:
            if error.reason_codes == (PLATFORM_OBSERVATION_RUNNER_REQUIRED,):
                raise OmnigentError(str(error), code=ErrorCode.FORBIDDEN) from error
            raise _refused(error) from error
        return _check_response(check)

    @router.get("/tasks/{task_id}/acceptance-checks")
    async def list_checks(request: Request, task_id: str) -> dict[str, Any]:
        """List every acceptance check recorded for a task.

        Failed checks are listed alongside passing ones: the record of
        what was tried is the point, not only the outcome that closed
        the work.

        :param request: The incoming request, used for auth only.
        :param task_id: The task to read.
        :returns: ``{"object": "list", "data": [...]}``.
        :raises OmnigentError: 401 without identity; 404 when unknown.
        """
        require_user(request, auth_provider)
        await _load(task_id)
        checks = await asyncio.to_thread(task_store.list_checks, task_id)
        return {"object": "list", "data": [_check_response(check) for check in checks]}

    return router
