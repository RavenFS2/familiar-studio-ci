"""
FS-WAVE-02 — the runtime seam that makes the wave-admission kernel binding.

:mod:`omnigent.orchestration.wave_admission` decides, purely and fail-closed,
whether a seat may start given what is already running. Until this module it
had no caller outside its tests — ``dev/lint/lint_no_orphan_kernels.py``
flagged it on the 2026-09-10 tip — so the standing rule it encodes ("one
mutating scope has one owner") lived only in prompts. This module is the
call: ``sys_session_send`` consults it before creating a child session.

What counts as a writer here is deliberately narrow. A dispatch is a
**writer seat** only when its ``args.purpose`` is ``implement`` (the vocabulary
the ``headless_subagent_purpose_guard`` policy already requires) *and* the
child's workspace is known — explicitly via ``args.workspace`` or inherited
from the parent. Review, explore and search dispatches, and any dispatch
without a resolvable workspace, are read-only seats: they neither block nor
are blocked. Project-governance dispatches carry no ``purpose`` and are
therefore never blocked by this gate — the governance kernel validates their
roster and scopes itself, with supervisor scopes that legitimately nest their
workers'.

Scopes are workspace paths in the kernel's canonical form (relative,
``/``-separated). Two children dispatched into the same tree, or one into a
subtree of another's, overlap; a sibling worktree does not. No concurrency
ceiling is invented: :class:`~omnigent.orchestration.wave_admission.WaveLimits`
is left undeclared, so only the unconditional rules apply.

The runner keeps the writer registry in memory, alongside the sub-agent work
registry it already holds: a seat is running while its work entry is
``launching``/``running``/``waiting``, and it is forgotten when that entry
ends. A runner restart forgets the registry too — a known limit shared with
the work registry itself, stated here rather than papered over.
"""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Mapping
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from omnigent.orchestration.wave_admission import (
    ADMITTED,
    AdmissionRequest,
    RunningSeat,
    WaveAdmissionDecision,
    admit_seat,
)

_logger = logging.getLogger(__name__)

#: The only purpose that makes a dispatch a writer seat.
WRITER_PURPOSE = "implement"

#: Work statuses during which a child still holds its seat.
_LIVE_WORK_STATUSES: frozenset[str] = frozenset({"launching", "running", "waiting"})

#: child_session_id -> (seat_id, agent_name, provider_family, scopes).
#: Only writer seats are registered; read-only children never enter.
_writer_seats: dict[str, RunningSeat] = {}
_pending_reservations: dict[str, RunningSeat] = {}
_registry_lock = threading.RLock()


def canonical_scope(workspace: str | Path) -> str:
    """Render a workspace path in the kernel's canonical scope form.

    Absolute paths from both hosts become one comparable string: the
    anchor (``C:\\`` or ``/``) is dropped, separators are ``/``, and no
    segment is empty. ``C:\\repo\\wt`` and ``/home/u/repo/wt`` are distinct
    scopes; ``C:\\repo`` and ``C:\\repo\\wt`` overlap, which is the point.

    :param workspace: The child's workspace, as a string or path.
    :returns: A canonical scope, e.g. ``"Users/me/repo/wt"``.
    """
    raw = str(workspace)
    windows = PureWindowsPath(raw)
    pure = windows if windows.drive or "\\" in raw else PurePosixPath(raw)
    parts = [part for part in pure.parts if part not in (pure.anchor, "", ".", "..")]
    parts = [part.replace("\\", "/").strip("/") for part in parts]
    return "/".join(part for part in parts if part)


def dispatch_purpose(args: Mapping[str, Any]) -> str | None:
    """
    :param args: Parsed ``sys_session_send`` arguments.
    :returns: ``args.args.purpose`` when it is a string, else ``None``.
    """
    inner = args.get("args")
    if not isinstance(inner, Mapping):
        return None
    purpose = inner.get("purpose")
    return purpose if isinstance(purpose, str) and purpose else None


def running_writer_seats(live_child_ids: set[str]) -> list[RunningSeat]:
    """Return the registered writer seats whose children are still live.

    Also forgets registrations for children that are no longer live, so
    the registry cannot grow past the work registry it mirrors.

    :param live_child_ids: Child session ids whose work entry is in a live
        status right now.
    :returns: The seats still holding their scopes.
    """
    with _registry_lock:
        for child_id in list(_writer_seats):
            if child_id not in live_child_ids:
                _writer_seats.pop(child_id, None)
        return [*_writer_seats.values(), *_pending_reservations.values()]


def admit_dispatch(
    *,
    seat_id: str,
    agent_name: str,
    provider_family: str,
    purpose: str | None,
    workspace: str | Path | None,
    live_child_ids: set[str],
) -> WaveAdmissionDecision:
    """Decide whether a new child may start, given the runner's live writers.

    :param seat_id: The child's title, e.g. ``"codex:codex-2"``.
    :param agent_name: The sub-agent name.
    :param provider_family: The child's provider family, or a stand-in
        such as its harness id when the family is unknown; only the
        per-family ceiling reads it, and no ceiling is declared here.
    :param purpose: ``args.purpose`` of the dispatch, if any.
    :param workspace: The workspace the child will run in, if known.
    :param live_child_ids: Child session ids with a live work entry.
    :returns: The kernel's decision. Read-only seats are always admitted
        unless the input is malformed.
    """
    scopes: tuple[str, ...] = ()
    if purpose == WRITER_PURPOSE and workspace is not None:
        scope = canonical_scope(workspace)
        if scope:
            scopes = (scope,)
    request = AdmissionRequest(
        seat_id=seat_id,
        agent_name=agent_name,
        provider_family=provider_family or "unknown",
        scopes=scopes,
    )
    decision = admit_seat(request, running_writer_seats(live_child_ids))
    if decision.outcome != ADMITTED:
        _logger.info(
            "wave admission refused %s (%s): %s blocking=%s",
            seat_id,
            agent_name,
            ",".join(decision.reason_codes),
            ",".join(decision.blocking_seats),
        )
    return decision


def register_writer(
    child_session_id: str,
    *,
    seat_id: str,
    agent_name: str,
    provider_family: str,
    purpose: str | None,
    workspace: str | Path | None,
) -> None:
    """Record a just-created child as a writer seat when it is one.

    :param child_session_id: The created child's session id.
    :param seat_id: Its title.
    :param agent_name: The sub-agent name.
    :param provider_family: Its provider family or stand-in.
    :param purpose: ``args.purpose`` of the dispatch.
    :param workspace: The workspace it runs in, if known.
    """
    if purpose != WRITER_PURPOSE or workspace is None:
        return
    scope = canonical_scope(workspace)
    if not scope:
        return
    with _registry_lock:
        _writer_seats[child_session_id] = RunningSeat(
            seat_id=seat_id,
            agent_name=agent_name,
            provider_family=provider_family or "unknown",
            scopes=(scope,),
        )


def reserve_dispatch(
    reservation_id: str,
    *,
    seat_id: str,
    agent_name: str,
    provider_family: str,
    purpose: str | None,
    workspace: str | Path | None,
    live_child_ids: set[str],
) -> WaveAdmissionDecision:
    """Atomically admit and reserve a writer before any asynchronous side effect."""
    with _registry_lock:
        decision = admit_dispatch(
            seat_id=seat_id,
            agent_name=agent_name,
            provider_family=provider_family,
            purpose=purpose,
            workspace=workspace,
            live_child_ids=live_child_ids,
        )
        if decision.outcome == ADMITTED and purpose == WRITER_PURPOSE and workspace is not None:
            scope = canonical_scope(workspace)
            if scope:
                _pending_reservations[reservation_id] = RunningSeat(
                    seat_id=seat_id,
                    agent_name=agent_name,
                    provider_family=provider_family or "unknown",
                    scopes=(scope,),
                )
        return decision


def reserve_from_dispatch(
    reservation_id: str,
    *,
    seat_id: str,
    agent_name: str,
    harness: str | None,
    args: Mapping[str, Any],
    workspace: str | Path | None,
    live_child_ids: set[str],
) -> WaveAdmissionDecision:
    """Resolve provider/purpose metadata and atomically reserve one dispatch."""
    from omnigent.onboarding.provider_config import provider_family_for_harness

    family = provider_family_for_harness(harness) or harness or "unknown"
    return reserve_dispatch(
        reservation_id,
        seat_id=seat_id,
        agent_name=agent_name,
        provider_family=family,
        purpose=dispatch_purpose(args),
        workspace=workspace,
        live_child_ids=live_child_ids,
    )


def reserve_runtime_dispatch(
    prefix: str,
    *,
    conversation_id: str,
    seat_id: str,
    agent_name: str,
    harness: str | None,
    args: Mapping[str, Any],
    persisted_workspace: object = None,
    fallback_workspace: str | Path | None = None,
) -> tuple[str | None, str | None]:
    """Reserve against the runner's live work registry and format any refusal."""
    from omnigent.runner import app as runner_app

    workspace = (
        persisted_workspace
        if isinstance(persisted_workspace, str) and persisted_workspace
        else fallback_workspace
    )
    live_children = {
        entry.child_session_id
        for entry in runner_app.list_subagent_work(conversation_id)
        if entry.status in _LIVE_WORK_STATUSES
    }
    reservation_id = f"{prefix}-{uuid.uuid4().hex}"
    decision = reserve_from_dispatch(
        reservation_id,
        seat_id=seat_id,
        agent_name=agent_name,
        harness=harness,
        args=args,
        workspace=workspace,
        live_child_ids=live_children,
    )
    if decision.outcome != ADMITTED:
        return None, refusal_message(decision, sub_agent_name=agent_name)
    return reservation_id, None


def commit_reservation(reservation_id: str, child_session_id: str) -> None:
    """Convert a pending admission into the live child's writer lease."""
    with _registry_lock:
        seat = _pending_reservations.pop(reservation_id, None)
        if seat is not None:
            _writer_seats[child_session_id] = seat


def release_reservation(reservation_id: str) -> None:
    """Release admission when create/send fails before a child turn starts."""
    with _registry_lock:
        _pending_reservations.pop(reservation_id, None)


def forget_writer(child_session_id: str) -> None:
    """
    :param child_session_id: A child whose work ended; drops its seat.
    """
    with _registry_lock:
        _writer_seats.pop(child_session_id, None)


def refusal_message(decision: WaveAdmissionDecision, *, sub_agent_name: str) -> str:
    """Format a refusal the orchestrator can act on.

    :param decision: A refused decision.
    :param sub_agent_name: The sub-agent that was to be dispatched.
    :returns: An ``Error: ...`` string naming the rule, the codes and the
        seats holding the scope.
    """
    holders = ", ".join(decision.blocking_seats) or "none named"
    return (
        f"Error: sys_session_send refused to start {sub_agent_name!r}: "
        f"{', '.join(decision.reason_codes)}. One mutating scope has one owner; "
        f"seats currently holding it: {holders}. Wait for that work to finish "
        "(sys_task_result / sys_read_inbox), dispatch into a separate worktree via "
        "args.workspace, or send a read-only dispatch (args.purpose review/explore/search)."
    )


def _reset_for_tests() -> None:
    """Clear the writer registry between tests."""
    with _registry_lock:
        _writer_seats.clear()
        _pending_reservations.clear()
