"""
FS-TASK-VERIFY-01 — the platform evaluates machine-checkable acceptance itself.

Until this module, every acceptance check in the live store carried the
``agent_reported`` tier: 405 of 405 on 2026-09-10. The task vertical could
*count* asserted successes apart from observed ones, but nothing ever
produced an observed one, so the split it exists for was a column of zeros.
``task_check`` used to forward whatever outcome the agent typed; now, for a
``command`` or ``artifact`` criterion, the runner performs the check and
records what it saw.

Two rules make the record trustworthy:

- **The agent's claimed outcome is never the recorded outcome** for a
  platform-checkable kind. It is kept in ``detail.agent_claimed`` so a
  disagreement is visible, but the tier is ``platform_observed`` and the
  outcome is what the runner measured.
- **An acceptance command is a shell command the agent declared**, so it
  passes the same TOOL_CALL policy gate a ``sys_os_shell`` call would —
  evaluated server-side through ``POST /sessions/{id}/policies/evaluate``
  — before it runs. A DENY, an unanswered ASK, or an unreachable policy
  service records ``not_evaluated`` with the reason instead of executing.
  A check the policy layer cannot vouch for is not a check.

The bounded repair loop lives here too. The task kernel has had the retry
edge (``running -> ready``) and the attempt budget since FS-TASK-ENTITY-01,
but nothing drove it: of 461 tasks, none reached a second attempt while 108
declared ``max_attempts=3``. After a failed observation this module spends
one attempt from the budget and tells the agent so; when the budget is gone
it closes the task ``failed`` with the observation as the reason. A task
left ``ready`` by a lost runner (see ``task_store.fail_running_tasks_for_runner``)
is started again here before its check is recorded, so an interrupted task
resumes on the attempt it is checked on.

Deliberate non-goals: ``judge`` and ``manual`` criteria stay agent-reported
and human-attested respectively — a judge verdict belongs to another
session and a person cannot be replaced by a shell.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from omnigent.orchestration.task_acceptance import (
    ACCEPTANCE_ARTIFACT,
    ACCEPTANCE_COMMAND,
    CHECK_FAILED,
    CHECK_NOT_EVALUATED,
    CHECK_PASSED,
    PROVENANCE_AGENT_REPORTED,
    PROVENANCE_PLATFORM_OBSERVED,
    READY,
    RUNNING,
    TERMINAL_STATES,
)

if TYPE_CHECKING:
    from omnigent.inner.os_env import OSEnvironment

_logger = logging.getLogger(__name__)

#: Criterion kinds the runner can decide by itself.
PLATFORM_CHECKABLE_KINDS: frozenset[str] = frozenset({ACCEPTANCE_COMMAND, ACCEPTANCE_ARTIFACT})

#: Wall-clock cap for an acceptance command that names no ``timeout_seconds``.
#: A verification that runs longer than this is another task, not a check.
DEFAULT_COMMAND_TIMEOUT_S = 600

#: How much of each output stream is kept in the recorded detail.
_OUTPUT_TAIL_CHARS = 2000

#: Read budget for the policy gate. A TOOL_CALL ASK parks server-side until
#: a human answers; an acceptance check will not wait a day for that.
_POLICY_GATE_TIMEOUT = httpx.Timeout(connect=5.0, read=300.0, write=10.0, pool=5.0)

#: The tool an acceptance command is gated as. It IS a shell command the
#: agent declared, so the policies that govern ``sys_os_shell`` govern it.
_GATED_AS_TOOL = "sys_os_shell"

_HASH_CHUNK = 1 << 20


@dataclass(frozen=True, slots=True)
class AcceptanceObservation:
    """What the runner saw when it evaluated a criterion.

    :param outcome: One of the check outcomes; ``not_evaluated`` when the
        runner could not perform the check (policy refusal, no workspace,
        unreadable spec).
    :param detail: Kind-specific facts, JSON-serialisable.
    :param evidence: Where the outcome can be re-read, or ``None``.
    """

    outcome: str
    detail: dict[str, Any] = field(default_factory=dict)
    evidence: str | None = None

    @property
    def summary(self) -> str:
        """
        :returns: One line naming the outcome and its first-order cause.
        """
        reason = self.detail.get("reason")
        if isinstance(reason, str) and reason:
            return f"{self.outcome}: {reason}"
        exit_code = self.detail.get("exit_code")
        if exit_code is not None:
            return f"{self.outcome}: exit {exit_code}"
        return self.outcome


def _tail(text: object) -> str:
    """
    :param text: Stream content from the shell result, any type.
    :returns: The last :data:`_OUTPUT_TAIL_CHARS` characters as text.
    """
    if not isinstance(text, str):
        return ""
    return text[-_OUTPUT_TAIL_CHARS:]


async def evaluate_command_gate(
    server_client: httpx.AsyncClient,
    conversation_id: str,
    command: str,
) -> str | None:
    """Ask the server whether this session may run *command* as a shell call.

    Mirrors the runner's policy relay (``omnigent.runner.app``): the same
    wire form, the same endpoint, and the same fail-closed default for a
    tool-call phase — the acceptance command is the one place where the
    platform itself is about to execute something the agent wrote.

    :param server_client: HTTP client bound to the Omnigent server.
    :param conversation_id: The calling session.
    :param command: The acceptance command.
    :returns: ``None`` when the command may run; otherwise the reason it
        may not (denied, approval not granted, evaluation unavailable).
    """
    event = {
        "type": "PHASE_TOOL_CALL",
        "data": {"name": _GATED_AS_TOOL, "arguments": {"command": command}},
    }
    try:
        response = await server_client.post(
            f"/v1/sessions/{conversation_id}/policies/evaluate",
            json={"event": event},
            timeout=_POLICY_GATE_TIMEOUT,
        )
    except httpx.TimeoutException:
        return "policy approval was not granted within the check's wait budget"
    except Exception as exc:  # noqa: BLE001 — any transport failure fails closed
        return f"policy evaluation unavailable: {type(exc).__name__}"
    if response.status_code != 200:
        return f"policy evaluation returned {response.status_code}"
    try:
        verdict = response.json()
    except ValueError:
        return "policy evaluation returned an unreadable verdict"
    action = verdict.get("result") if isinstance(verdict, dict) else None
    if action in ("POLICY_ACTION_ALLOW", "POLICY_ACTION_UNSPECIFIED"):
        return None
    reason = verdict.get("reason") if isinstance(verdict, dict) else None
    label = "denied by policy" if action == "POLICY_ACTION_DENY" else "approval not granted"
    return f"{label}: {reason}" if isinstance(reason, str) and reason else label


async def observe_command(
    spec: Mapping[str, Any],
    *,
    os_env: OSEnvironment,
    conversation_id: str,
) -> AcceptanceObservation:
    """Run a ``command`` criterion and compare its exit code to the expectation.

    :param spec: The validated criterion spec (``command``, optional
        ``expected_exit_code``, optional ``timeout_seconds``).
    :param os_env: The session's OS environment; the command runs in its cwd.
    :param conversation_id: The calling session, for the shell lifecycle
        (stop/uncertainty bookkeeping shared with ``sys_os_shell``).
    :returns: The observation. A timeout is a failed check, not an error.
    """
    from omnigent.runner.os_shell_lifecycle import shell_lifecycle

    command = str(spec.get("command", ""))
    expected = spec.get("expected_exit_code", 0)
    expected_exit = expected if isinstance(expected, int) and not isinstance(expected, bool) else 0
    timeout = spec.get("timeout_seconds")
    timeout_s = (
        timeout
        if isinstance(timeout, int) and not isinstance(timeout, bool) and timeout > 0
        else DEFAULT_COMMAND_TIMEOUT_S
    )
    try:
        result = await shell_lifecycle.run(
            conversation_id,
            lambda: os_env.shell(command=command, timeout=timeout_s),
        )
    except Exception as exc:  # noqa: BLE001 — the failure IS the observation
        return AcceptanceObservation(
            outcome=CHECK_NOT_EVALUATED,
            detail={
                "command": command,
                "reason": f"shell execution failed: {type(exc).__name__}: {exc}",
            },
        )
    exit_code = result.get("exit_code")
    timed_out = bool(result.get("timed_out"))
    detail: dict[str, Any] = {
        "command": command,
        "expected_exit_code": expected_exit,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "timeout_seconds": timeout_s,
        "cwd": result.get("cwd"),
        "stdout_tail": _tail(result.get("stdout")),
        "stderr_tail": _tail(result.get("stderr")),
    }
    if timed_out:
        detail["reason"] = f"command timed out after {timeout_s}s"
        return AcceptanceObservation(outcome=CHECK_FAILED, detail=detail)
    if not isinstance(exit_code, int):
        error = result.get("error")
        detail["reason"] = str(error) if error else "command produced no exit code"
        return AcceptanceObservation(outcome=CHECK_NOT_EVALUATED, detail=detail)
    if exit_code != expected_exit:
        detail["reason"] = f"exit {exit_code}, expected {expected_exit}"
        return AcceptanceObservation(outcome=CHECK_FAILED, detail=detail)
    return AcceptanceObservation(outcome=CHECK_PASSED, detail=detail)


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def observe_artifact(spec: Mapping[str, Any], *, workspace: Path | None) -> AcceptanceObservation:
    """Check that an ``artifact`` criterion's file exists with the declared shape.

    :param spec: The validated criterion spec (``path``, optional
        ``min_size_bytes``, optional ``sha256``).
    :param workspace: Base for a relative ``path``; ``None`` when the
        session has no workspace, in which case a relative path cannot
        be resolved and the check is ``not_evaluated``.
    :returns: The observation, including the observed size and digest so
        the record stands on its own.
    """
    raw_path = str(spec.get("path", ""))
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        if workspace is None:
            return AcceptanceObservation(
                outcome=CHECK_NOT_EVALUATED,
                detail={"path": raw_path, "reason": "relative path with no session workspace"},
            )
        candidate = workspace / candidate
    detail: dict[str, Any] = {"path": raw_path, "resolved_path": str(candidate)}
    if not candidate.is_file():
        detail["exists"] = False
        detail["reason"] = "artifact does not exist"
        return AcceptanceObservation(outcome=CHECK_FAILED, detail=detail)
    detail["exists"] = True
    try:
        size = candidate.stat().st_size
        digest = _sha256_of(candidate)
    except OSError as exc:
        detail["reason"] = f"artifact unreadable: {exc}"
        return AcceptanceObservation(outcome=CHECK_NOT_EVALUATED, detail=detail)
    detail["size_bytes"] = size
    detail["sha256"] = digest
    min_size = spec.get("min_size_bytes", 0)
    min_size_bytes = (
        min_size if isinstance(min_size, int) and not isinstance(min_size, bool) else 0
    )
    if size < min_size_bytes:
        detail["reason"] = f"size {size} < min_size_bytes {min_size_bytes}"
        return AcceptanceObservation(outcome=CHECK_FAILED, detail=detail, evidence=str(candidate))
    expected_digest = spec.get("sha256")
    if isinstance(expected_digest, str) and expected_digest and digest != expected_digest:
        detail["reason"] = "sha256 mismatch"
        detail["expected_sha256"] = expected_digest
        return AcceptanceObservation(outcome=CHECK_FAILED, detail=detail, evidence=str(candidate))
    return AcceptanceObservation(outcome=CHECK_PASSED, detail=detail, evidence=str(candidate))


def _error(tool_name: str, response: httpx.Response) -> str:
    return f"Error: {tool_name} returned {response.status_code}: {response.text[:500]}"


async def run_task_check(
    args: Mapping[str, Any],
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    os_env_factory: Any,
    workspace: Path | None,
) -> str:
    """Perform ``task_check``: observe, record, then spend or close the budget.

    :param args: The tool arguments (``task_id``, agent-claimed ``outcome``,
        optional ``detail`` / ``evidence``).
    :param server_client: HTTP client bound to the Omnigent server.
    :param conversation_id: The calling session.
    :param os_env_factory: Zero-argument callable returning the session's
        :class:`OSEnvironment` (or ``None``); called only for a ``command``
        criterion, and the environment is closed afterwards.
    :param workspace: The session's effective workspace, for ``artifact``
        paths.
    :returns: JSON: the recorded check plus ``observation`` and, when the
        check failed, either ``retry`` (a new attempt was started) or
        ``closed`` (the budget was exhausted and the task failed).
    """
    task_id = args.get("task_id")
    if not task_id:
        return "Error: task_check requires task_id"

    loaded = await server_client.get(f"/v1/tasks/{task_id}", timeout=30.0)
    if loaded.status_code >= 400:
        return _error("task_check", loaded)
    task = loaded.json()
    state = task.get("state")
    if state in TERMINAL_STATES:
        return f"Error: task_check refused: task {task_id} is already closed ({state})"
    acceptance = task.get("acceptance") if isinstance(task.get("acceptance"), dict) else {}
    kind = acceptance.get("kind")
    spec = acceptance.get("spec") if isinstance(acceptance.get("spec"), dict) else {}

    async def _transition(target: str, reason: str | None = None) -> httpx.Response:
        body: dict[str, Any] = {"target_state": target}
        if reason is not None:
            body["terminal_reason"] = reason
        return await server_client.post(
            f"/v1/tasks/{task_id}/transitions", json=body, timeout=30.0
        )

    claimed_outcome = args.get("outcome")
    raw_detail = args.get("detail")
    agent_detail: dict[str, Any] = dict(raw_detail) if isinstance(raw_detail, Mapping) else {}
    evidence = args.get("evidence") if isinstance(args.get("evidence"), str) else None

    if kind in PLATFORM_CHECKABLE_KINDS:
        if kind == ACCEPTANCE_COMMAND:
            denial = await evaluate_command_gate(
                server_client, conversation_id, str(spec.get("command", ""))
            )
            if denial is not None:
                observation = AcceptanceObservation(
                    outcome=CHECK_NOT_EVALUATED,
                    detail={"command": spec.get("command"), "reason": denial},
                )
            else:
                os_env = os_env_factory()
                if os_env is None:
                    observation = AcceptanceObservation(
                        outcome=CHECK_NOT_EVALUATED,
                        detail={"command": spec.get("command"), "reason": "no OS environment"},
                    )
                else:
                    try:
                        observation = await observe_command(
                            spec, os_env=os_env, conversation_id=conversation_id
                        )
                    finally:
                        os_env.close()
        else:
            observation = await asyncio.to_thread(observe_artifact, spec, workspace=workspace)
        provenance = PROVENANCE_PLATFORM_OBSERVED
        detail: dict[str, Any] = dict(observation.detail)
        detail["agent_claimed"] = {"outcome": claimed_outcome, **agent_detail}
        payload: dict[str, Any] = {
            "outcome": observation.outcome,
            "provenance": provenance,
            "detail": detail,
        }
        if observation.evidence or evidence:
            payload["evidence"] = observation.evidence or evidence
    else:
        # ``judge`` and ``manual``: nothing here can observe the verdict.
        observation = AcceptanceObservation(
            outcome=str(claimed_outcome or CHECK_NOT_EVALUATED), detail=dict(agent_detail)
        )
        payload = {"outcome": claimed_outcome, "provenance": PROVENANCE_AGENT_REPORTED}
        if agent_detail:
            payload["detail"] = agent_detail
        if evidence is not None:
            payload["evidence"] = evidence

    resumed = False
    if state == READY and observation.outcome != CHECK_NOT_EVALUATED:
        # A recovered task starts a new attempt only after the platform has
        # proved it can actually evaluate the criterion. Policy refusal or a
        # missing environment leaves both READY and its retry budget intact.
        started = await _transition(RUNNING)
        if started.status_code >= 400:
            return _error("task_check", started)
        task = started.json()
        resumed = True

    recorded = await server_client.post(
        f"/v1/tasks/{task_id}/acceptance-checks", json=payload, timeout=30.0
    )
    if recorded.status_code >= 400:
        return _error("task_check", recorded)
    result: dict[str, Any] = dict(recorded.json())
    result["observation"] = {
        "kind": kind,
        "provenance": payload["provenance"],
        "outcome": payload["outcome"],
        "summary": observation.summary,
    }
    if resumed:
        result["resumed_attempt"] = task.get("attempts")

    if (
        payload["provenance"] != PROVENANCE_PLATFORM_OBSERVED
        or observation.outcome == CHECK_PASSED
    ):
        return json.dumps(result)
    if observation.outcome == CHECK_NOT_EVALUATED:
        # Not the agent's failure: a policy refusal or a missing workspace.
        # Recorded so it is visible, but it spends no attempt — retrying the
        # same refusal would only burn the budget the work still needs.
        result["warning"] = f"acceptance not evaluated: {observation.detail.get('reason')}"
        return json.dumps(result)

    # The platform saw the criterion fail. Spend the budget the declarer
    # granted, or close the task when it is gone.
    attempts = task.get("attempts") if isinstance(task.get("attempts"), int) else 0
    max_attempts = task.get("max_attempts") if isinstance(task.get("max_attempts"), int) else 1
    if attempts < max_attempts:
        back = await _transition(READY)
        if back.status_code < 400:
            again = await _transition(RUNNING)
            if again.status_code < 400:
                restarted = again.json()
                result["retry"] = {
                    "attempt": restarted.get("attempts"),
                    "max_attempts": max_attempts,
                    "message": (
                        f"Acceptance {observation.summary}. Attempt "
                        f"{restarted.get('attempts')} of {max_attempts} started: fix the "
                        "cause, then call task_check again."
                    ),
                }
            else:
                result["warning"] = f"retry not started ({again.status_code}): {again.text[:300]}"
        else:
            result["warning"] = f"retry edge refused ({back.status_code}): {back.text[:300]}"
        return json.dumps(result)

    reason = (
        f"acceptance {observation.summary} on attempt {attempts} of {max_attempts}; budget spent"
    )[:256]
    closed = await _transition("failed", reason)
    if closed.status_code < 400:
        result["closed"] = closed.json()
    else:
        result["warning"] = f"close refused ({closed.status_code}): {closed.text[:300]}"
    return json.dumps(result)
