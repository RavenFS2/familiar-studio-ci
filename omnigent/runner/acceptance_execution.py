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

from omnigent.orchestration.failure_signature import (
    CAUSE_UNCHANGED_AFTER_FIX,
    RepeatVerdict,
    evaluate_repeat,
    failed_signatures,
    signature_of,
)
from omnigent.orchestration.failure_taxonomy import classify_failure
from omnigent.orchestration.task_acceptance import (
    ACCEPTANCE_ARTIFACT,
    ACCEPTANCE_COMMAND,
    ACCEPTANCE_DEPLOYMENT,
    CHECK_BLOCKED,
    CHECK_FAILED,
    CHECK_NOT_EVALUATED,
    CHECK_PASSED,
    PROVENANCE_AGENT_REPORTED,
    PROVENANCE_PLATFORM_OBSERVED,
    READY,
    RUNNING,
    TERMINAL_STATES,
    WAITING_STATES,
)
from omnigent.orchestration.task_blocking import detect_blocker, resume_message
from omnigent.runner.artifact_observation import observe_file

if TYPE_CHECKING:
    from omnigent.inner.os_env import OSEnvironment

_logger = logging.getLogger(__name__)

#: Criterion kinds the runner can decide by itself.
PLATFORM_CHECKABLE_KINDS: frozenset[str] = frozenset(
    {ACCEPTANCE_COMMAND, ACCEPTANCE_ARTIFACT, ACCEPTANCE_DEPLOYMENT}
)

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


def _stream_detail(name: str, value: object) -> dict[str, Any]:
    """Retain the first diagnostic as well as the summary without storing a whole log."""
    text = value if isinstance(value, str) else ""
    head = text[:_OUTPUT_TAIL_CHARS] if len(text) > _OUTPUT_TAIL_CHARS else ""
    tail = _tail(text)
    return {
        f"{name}_head": head,
        f"{name}_tail": tail,
        f"{name}_chars": len(text),
        f"{name}_omitted_chars": max(0, len(text) - len(head) - len(tail)),
        f"{name}_sha256": hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest(),
    }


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
        **_stream_detail("stdout", result.get("stdout")),
        **_stream_detail("stderr", result.get("stderr")),
    }
    if result.get("cleanup_failed"):
        detail["cleanup_failed"] = True
        detail["reason"] = "command cleanup is not confirmed"
        return AcceptanceObservation(outcome=CHECK_NOT_EVALUATED, detail=detail)
    # The OS environment also uses `error` to describe ordinary nonzero exits;
    # those remain valid observations, including an explicitly expected nonzero.
    if result.get("error") and exit_code == 0:
        detail["reason"] = f"shell execution failed: {result['error']}"[:2000]
        return AcceptanceObservation(outcome=CHECK_NOT_EVALUATED, detail=detail)
    if timed_out:
        detail["reason"] = f"command timed out after {timeout_s}s"
        return AcceptanceObservation(outcome=CHECK_FAILED, detail=detail)
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        error = result.get("error")
        detail["reason"] = str(error) if error else "command produced no exit code"
        return AcceptanceObservation(outcome=CHECK_NOT_EVALUATED, detail=detail)
    if exit_code != expected_exit:
        detail["reason"] = f"exit {exit_code}, expected {expected_exit}"
        return AcceptanceObservation(outcome=CHECK_FAILED, detail=detail)
    return AcceptanceObservation(outcome=CHECK_PASSED, detail=detail)


async def observe_deployment(
    spec: Mapping[str, Any],
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    os_env_factory: Any,
    attempt: int | None,
) -> AcceptanceObservation:
    """Run a ``deployment`` criterion as one transaction.

    The verdict is the transaction's, not the deploy command's: a deploy
    that exits 0 while the route answers 404 fails here, which is the
    whole reason this kind exists. A policy refusal on any step is
    ``not_evaluated`` — nothing ran, so nothing is proven either way and
    no attempt is spent.

    :param spec: The validated deployment criterion spec.
    :param server_client: HTTP client bound to the Omnigent server.
    :param conversation_id: The calling session.
    :param os_env_factory: Zero-argument callable returning the session's
        OS environment, or ``None``.
    :param attempt: The running attempt, recorded in the diagnostics.
    :returns: The observation, carrying the whole receipt in its detail.
    """
    from omnigent.runner.deployment_execution import GateRefused, run_deployment

    os_env = os_env_factory()
    if os_env is None:
        return AcceptanceObservation(
            outcome=CHECK_NOT_EVALUATED, detail={"step": "deploy", "reason": "no OS environment"}
        )
    try:
        outcome = await run_deployment(
            spec,
            server_client=server_client,
            conversation_id=conversation_id,
            os_env=os_env,
            attempt=attempt,
        )
    finally:
        os_env.close()
    if isinstance(outcome, GateRefused):
        return AcceptanceObservation(
            outcome=CHECK_NOT_EVALUATED,
            detail={"step": outcome.step, "reason": outcome.reason},
        )
    return AcceptanceObservation(
        outcome=CHECK_PASSED if outcome.passed else CHECK_FAILED,
        detail={"step": outcome.failed_step or "deployment", **outcome.as_detail()},
    )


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
        size, digest = observe_file(candidate)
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


async def _evaluate_repeat_gate(
    server_client: httpx.AsyncClient,
    task_id: str,
    task: Mapping[str, Any],
    *,
    detail: Mapping[str, Any],
) -> RepeatVerdict:
    """Require a repeat to name the failure it is answering.

    Reads the task's recorded checks only when the task is past its first
    attempt, so the ordinary first check costs no extra round trip. A
    store that cannot be read yields "allowed": this gate exists to stop
    a wasted repeat, not to become a new way for checks to fail.

    :param server_client: HTTP client bound to the Omnigent server.
    :param task_id: The task being checked.
    :param task: The task row already fetched by the caller.
    :param detail: The caller's ``detail`` argument.
    :returns: The verdict; ``signature`` carries the cause on record.
    """
    attempts = task.get("attempts")
    if not isinstance(attempts, int) or attempts <= 1:
        return RepeatVerdict(allowed=True)
    try:
        response = await server_client.get(f"/v1/tasks/{task_id}/acceptance-checks", timeout=30.0)
        checks = response.json().get("data") if response.status_code < 400 else None
    except Exception:  # noqa: BLE001 — an unreadable log must not block the check
        checks = None
    if not isinstance(checks, list):
        return RepeatVerdict(allowed=True)
    signatures = failed_signatures(checks, before_attempt=attempts)
    if not signatures:
        return RepeatVerdict(allowed=True)
    last_failed = next(
        (
            check
            for check in reversed(checks)
            if check.get("outcome") == CHECK_FAILED
            and isinstance(check.get("attempt"), int)
            and check["attempt"] < attempts
        ),
        None,
    )
    summary = None
    if isinstance(last_failed, Mapping) and isinstance(last_failed.get("detail"), Mapping):
        reason = last_failed["detail"].get("reason")
        summary = str(reason)[:300] if isinstance(reason, str) else None
    return evaluate_repeat(
        previous_signature=signatures[-1], previous_summary=summary, detail=detail
    )


async def run_task_check(
    args: Mapping[str, Any],
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    os_env_factory: Any,
    workspace: Path | None,
    recovery_only: bool = False,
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
    delivery_packet = spec.get("delivery_packet")
    if delivery_packet is not None:
        context = await server_client.post(
            f"/v1/project-governance/{conversation_id}",
            json={
                "action": "queue_execution_context",
                "payload": {"task_id": task_id},
                "expected_revision": 0,
            },
            timeout=30.0,
        )
        if context.status_code >= 400:
            return _error("delivery Task Packet verification", context)
        if context.json().get("packet") != delivery_packet:
            return "Error: delivery Task Packet differs from authoritative execution context"
    if recovery_only:
        if (
            state != READY
            or kind != ACCEPTANCE_ARTIFACT
            or task.get("conversation_id") != conversation_id
        ):
            return json.dumps({"status": "attention_required", "reason": "recovery_state_changed"})
        raw_path = spec.get("path")
        if (
            workspace is None
            or not isinstance(raw_path, str)
            or not (workspace / raw_path).resolve().is_relative_to(workspace.resolve())
        ):
            return json.dumps(
                {"status": "attention_required", "reason": "artifact_outside_workspace"}
            )

    async def _transition(target: str, reason: str | None = None) -> httpx.Response:
        body: dict[str, Any] = {"target_state": target}
        if recovery_only:
            body["recovery"] = {"expected_attempt": task["attempts"]}
        if reason is not None:
            body["terminal_reason"] = reason
        return await server_client.post(
            f"/v1/tasks/{task_id}/transitions", json=body, timeout=30.0
        )

    claimed_outcome = args.get("outcome")
    raw_detail = args.get("detail")
    agent_detail: dict[str, Any] = dict(raw_detail) if isinstance(raw_detail, Mapping) else {}
    evidence = args.get("evidence") if isinstance(args.get("evidence"), str) else None

    # A repeat must name the cause it answers, and it is asked BEFORE
    # anything runs: the incident this closes spent a whole deploy and one
    # of two attempts on a change that could not address the observed
    # failure (see omnigent.orchestration.failure_signature).
    if not recovery_only and kind in PLATFORM_CHECKABLE_KINDS:
        repeat = await _evaluate_repeat_gate(server_client, task_id, task, detail=agent_detail)
        if not repeat.allowed:
            return json.dumps(
                {
                    "error": "cause_linkage_required",
                    "reason_code": repeat.reason_code,
                    "failure_signature": repeat.signature,
                    "message": repeat.message,
                }
            )
        prior_signature = repeat.signature
    else:
        prior_signature = None

    if kind in PLATFORM_CHECKABLE_KINDS:
        if delivery_packet is not None:
            from omnigent.runner.adaptive_checks import observe_delivery

            observation = await observe_delivery(
                delivery_packet,
                server_client=server_client,
                conversation_id=conversation_id,
                os_env_factory=os_env_factory,
                workspace=workspace,
            )
        elif kind == ACCEPTANCE_DEPLOYMENT:
            observation = await observe_deployment(
                spec,
                server_client=server_client,
                conversation_id=conversation_id,
                os_env_factory=os_env_factory,
                attempt=task.get("attempts") if isinstance(task.get("attempts"), int) else None,
            )
        elif kind == ACCEPTANCE_COMMAND:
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
                        if observation.outcome == CHECK_PASSED and "artifacts" in spec:
                            from omnigent.runner.delivery_receipt_prep import prepare_artifacts

                            paths = spec["artifacts"]
                            try:
                                if (
                                    not isinstance(paths, list)
                                    or not 1 <= len(paths) <= 1024
                                    or any(not isinstance(path, str) for path in paths)
                                ):
                                    raise ValueError("artifacts must be a nonempty list of paths")
                                observed_files = await asyncio.to_thread(
                                    prepare_artifacts,
                                    [{"path": path} for path in paths],
                                    workspace=workspace,
                                )
                                observation.detail["artifacts"] = observed_files
                            except (ValueError, OSError) as exc:
                                observation = AcceptanceObservation(
                                    outcome=CHECK_NOT_EVALUATED,
                                    detail={**observation.detail, "reason": str(exc)},
                                )
                    finally:
                        os_env.close()
        else:
            observation = await asyncio.to_thread(observe_artifact, spec, workspace=workspace)
        provenance = PROVENANCE_PLATFORM_OBSERVED
        detail: dict[str, Any] = dict(observation.detail)
        if observation.outcome == CHECK_FAILED:
            # Say whose failure this is next to the evidence it came from.
            # Without it a missing interpreter, an ENOENT on a file this
            # checkout never had, and a genuinely failing test were all
            # recorded identically, and work was re-planned on the strength
            # of the wrong one (see omnigent.orchestration.failure_taxonomy).
            detail["failure_class"] = classify_failure(observation.detail).as_detail()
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
    if recovery_only and observation.outcome != CHECK_PASSED:
        return json.dumps({"status": "attention_required", "reason": observation.summary})

    blocker = detect_blocker(
        claimed_outcome=claimed_outcome,
        claimed_detail=agent_detail,
        observation_outcome=observation.outcome,
        observation_detail=observation.detail,
    )
    if blocker is not None and state in (RUNNING, *WAITING_STATES):
        # A blocked attempt is paused, not retried and not failed: the
        # check is recorded with the blocker, the Task moves to the waiting
        # state, and the attempt counter stays where it is (see
        # omnigent.orchestration.task_blocking).
        blocked_detail: dict[str, Any] = dict(observation.detail)
        blocked_detail["blocker"] = blocker.as_detail()
        blocked_detail["agent_claimed"] = {"outcome": claimed_outcome, **agent_detail}
        blocked_payload: dict[str, Any] = {
            "outcome": CHECK_BLOCKED,
            "provenance": blocker.provenance,
            "detail": blocked_detail,
        }
        if observation.evidence or evidence:
            blocked_payload["evidence"] = observation.evidence or evidence
        recorded = await server_client.post(
            f"/v1/tasks/{task_id}/acceptance-checks", json=blocked_payload, timeout=30.0
        )
        if recorded.status_code >= 400:
            return _error("task_check", recorded)
        result = dict(recorded.json())
        if state == RUNNING:
            paused = await _transition(blocker.waiting_state)
            if paused.status_code >= 400:
                return _error("task_check", paused)
            task = paused.json()
        result["paused"] = {
            "state": task.get("state"),
            "attempt": task.get("attempts"),
            "blocker": blocker.as_detail(),
            "message": resume_message(blocker.kind, task.get("attempts")),
        }
        return json.dumps(result)
    if state in WAITING_STATES and observation.outcome in (CHECK_PASSED, CHECK_FAILED):
        # The blocker cleared and the platform could evaluate the criterion:
        # resume the SAME attempt before recording what it saw.
        resumed_from = state
        back = await _transition(RUNNING)
        if back.status_code >= 400:
            return _error("task_check", back)
        task = back.json()
        state = RUNNING
    else:
        resumed_from = None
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
    if resumed_from is not None:
        result["resumed_from"] = {"state": resumed_from, "attempt": task.get("attempts")}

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
    if prior_signature is not None and signature_of(detail) == prior_signature:
        # The caller stated this change addressed `prior_signature` and the
        # identical failure came back. The statement was wrong, so the
        # repair loop stops here instead of grinding through the budget on
        # the same cause — the 404 that repeated twice.
        reason = (
            f"acceptance {observation.summary} repeated unchanged after a stated fix for "
            f"cause {prior_signature}; {CAUSE_UNCHANGED_AFTER_FIX}"
        )[:256]
        closed = await _transition("failed", reason)
        result["repeated_cause"] = {
            "signature": prior_signature,
            "reason_code": CAUSE_UNCHANGED_AFTER_FIX,
            "message": (
                "The same failure came back after a change declared to address it. "
                "Re-plan from the observed cause rather than repeating the operation."
            ),
        }
        if closed.status_code < 400:
            result["closed"] = closed.json()
        else:
            result["warning"] = f"close refused ({closed.status_code}): {closed.text[:300]}"
        return json.dumps(result)
    if attempts < max_attempts:
        back = await _transition(READY)
        if back.status_code < 400:
            again = await _transition(RUNNING)
            if again.status_code < 400:
                restarted = again.json()
                signature = signature_of(detail)
                result["retry"] = {
                    "attempt": restarted.get("attempts"),
                    "max_attempts": max_attempts,
                    "failure_signature": signature,
                    "message": (
                        f"Acceptance {observation.summary}. Attempt "
                        f"{restarted.get('attempts')} of {max_attempts} started: fix the "
                        "cause, then call task_check again"
                        + (
                            f' with detail.cause_fix = {{"addresses": "{signature}", '
                            '"change": "<what you changed>"}.'
                            if signature
                            else "."
                        )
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
