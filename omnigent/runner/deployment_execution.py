"""Run a deployment transaction and report what was actually observed.

The decision rules live in
:mod:`omnigent.orchestration.deployment_transaction`; this module owns
the three things a decision must never own: the shell, the policy gate
and the network.

Every command step passes the same TOOL_CALL policy gate an acceptance
command does — a deploy is the most consequential shell call the platform
makes on its own, so it is the last place to skip that. A refused gate is
not a failed deploy: nothing ran, so the step is reported as not
evaluated and the transaction stops without a rollback.

The route step issues one bounded GET with no credentials, no request
body and redirects not followed, so a 302 to a login page cannot read as
a healthy route. Whatever comes back — a status or a transport error — is
recorded through :mod:`omnigent.runtime.http_diagnostics`.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import httpx

from omnigent.orchestration.deployment_transaction import (
    STATUS_FAILED,
    STATUS_PASSED,
    STEP_CONTAINER_HEALTH,
    STEP_DEPLOY,
    STEP_ORDER,
    STEP_REVISION,
    STEP_ROLLBACK,
    STEP_ROUTE,
    STEP_SMOKE,
    DeploymentReceipt,
    StepResult,
    build_receipt,
    validate_deployment,
)
from omnigent.runtime.http_diagnostics import record_error, record_response

if TYPE_CHECKING:
    from omnigent.inner.os_env import OSEnvironment

#: Wall-clock cap for the external route probe. A route that needs longer
#: than this to answer is not reachable in any sense a user would accept.
ROUTE_TIMEOUT_S = 30.0
#: Largest response body read from the route.
MAX_ROUTE_BODY_BYTES = 256 * 1024


class GateRefused(Exception):
    """The policy layer did not vouch for a command; nothing ran."""

    def __init__(self, step: str, reason: str) -> None:
        super().__init__(reason)
        self.step = step
        self.reason = reason


def _same_revision(observed: str, expected: Any) -> bool:
    """Whether the revision read back is the one the criterion demanded.

    One may be abbreviated and the other full, so they are compared on the
    shorter of the two — but never on fewer than seven characters, and an
    empty reading is never a match. A deploy that silently kept the old
    image is exactly what this catches.

    :param observed: The revision read back from the target.
    :param expected: The revision the criterion declared.
    :returns: ``True`` only on a real match.
    """
    if not observed or not isinstance(expected, str) or not expected:
        return False
    width = min(len(observed), len(expected))
    return width >= 7 and observed[:width] == expected.lower()[:width]


def _spec_of(spec: Mapping[str, Any], step: str) -> Mapping[str, Any]:
    value = spec.get(step)
    return value if isinstance(value, Mapping) else {}


def _stream_evidence(result: Mapping[str, Any]) -> dict[str, Any]:
    """Keep the exit code and bounded streams, reusing the acceptance shape."""
    from omnigent.runner.acceptance_execution import _stream_detail

    return {
        "exit_code": result.get("exit_code"),
        "timed_out": bool(result.get("timed_out")),
        **_stream_detail("stdout", result.get("stdout")),
        **_stream_detail("stderr", result.get("stderr")),
    }


async def _run_command(
    step: str,
    command: str,
    *,
    timeout_s: int,
    os_env: OSEnvironment,
    conversation_id: str,
    server_client: httpx.AsyncClient,
) -> tuple[bool, str, dict[str, Any], str]:
    """Gate, run, and report one command step.

    :returns: ``(passed, summary, evidence, stdout)``.
    :raises GateRefused: When the policy layer refused; nothing ran.
    """
    from omnigent.runner.acceptance_execution import evaluate_command_gate
    from omnigent.runner.os_shell_lifecycle import shell_lifecycle

    denial = await evaluate_command_gate(server_client, conversation_id, command)
    if denial is not None:
        raise GateRefused(step, denial)
    try:
        result = await shell_lifecycle.run(
            conversation_id, lambda: os_env.shell(command=command, timeout=timeout_s)
        )
    except Exception as exc:  # noqa: BLE001 — the failure IS the observation
        return (
            False,
            f"shell execution failed: {type(exc).__name__}: {exc}",
            {"command": command, "reason": f"shell execution failed: {type(exc).__name__}"},
            "",
        )
    evidence = {"command": command, **_stream_evidence(result)}
    exit_code = result.get("exit_code")
    if result.get("timed_out"):
        return False, f"timed out after {timeout_s}s", evidence, ""
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        return False, "command produced no exit code", evidence, ""
    stdout = result.get("stdout") if isinstance(result.get("stdout"), str) else ""
    if exit_code != 0:
        return False, f"exit {exit_code}", evidence, stdout
    return True, "exit 0", evidence, stdout


async def _probe_route(
    spec: Mapping[str, Any],
    *,
    attempt: int | None,
    deployed_sha: str | None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Ask the external URL a user would open, and record the answer either way."""
    url = str(spec.get("url", ""))
    expect_status = spec.get("expect_status")
    expected = expect_status if isinstance(expect_status, int) else 200
    contains = spec.get("expect_body_contains")
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(
            timeout=ROUTE_TIMEOUT_S, follow_redirects=False, transport=transport
        ) as client:
            response = await client.get(url)
    except Exception as exc:  # noqa: BLE001 — a transport failure is the observation
        elapsed = int((time.monotonic() - started) * 1000)
        diagnostic = record_error(
            url, exc, elapsed_ms=elapsed, attempt=attempt, deployed_sha=deployed_sha
        )
        return False, diagnostic.summary, diagnostic.as_detail()
    elapsed = int((time.monotonic() - started) * 1000)
    diagnostic = record_response(
        url, response, elapsed_ms=elapsed, attempt=attempt, deployed_sha=deployed_sha
    )
    evidence = diagnostic.as_detail()
    evidence["expected_status"] = expected
    if response.status_code != expected:
        return False, f"{diagnostic.summary}, expected {expected}", evidence
    if isinstance(contains, str) and contains and contains not in (response.text or ""):
        evidence["expected_body_contains"] = contains
        return (
            False,
            f"{diagnostic.summary} but the body does not contain the expected text",
            (evidence),
        )
    return True, diagnostic.summary, evidence


async def run_deployment(
    spec: Mapping[str, Any],
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    os_env: OSEnvironment,
    attempt: int | None = None,
    route_transport: httpx.AsyncBaseTransport | None = None,
) -> DeploymentReceipt | GateRefused:
    """Execute one deployment transaction.

    :param spec: The validated ``deployment`` criterion spec.
    :param server_client: HTTP client bound to the Omnigent server, for
        the policy gate.
    :param conversation_id: The calling session.
    :param os_env: The session's OS environment; commands run in its cwd.
    :param attempt: The task attempt, recorded in the diagnostics.
    :param route_transport: Test seam for the route probe.
    :returns: The receipt, or the :class:`GateRefused` that stopped it
        before anything ran.
    """
    declared = validate_deployment(spec).declared_steps
    results: list[StepResult] = []
    expected_sha = spec.get("expected_sha")
    deployed_sha: str | None = None

    async def command_step(step: str, spec_key: str | None = None) -> bool:
        nonlocal deployed_sha
        step_spec = _spec_of(spec, spec_key or step)
        command = str(step_spec.get("command", ""))
        timeout = step_spec.get("timeout_seconds")
        from omnigent.orchestration.deployment_transaction import (
            DEFAULT_STEP_TIMEOUT_S,
            MAX_STEP_TIMEOUT_S,
        )

        timeout_s = (
            timeout
            if isinstance(timeout, int)
            and not isinstance(timeout, bool)
            and 1 <= timeout <= MAX_STEP_TIMEOUT_S
            else DEFAULT_STEP_TIMEOUT_S
        )
        passed, summary, evidence, stdout = await _run_command(
            step,
            command,
            timeout_s=timeout_s,
            os_env=os_env,
            conversation_id=conversation_id,
            server_client=server_client,
        )
        if step == STEP_REVISION and passed:
            deployed_sha = stdout.strip().split()[0].lower() if stdout.strip() else ""
            evidence["observed_sha"] = deployed_sha
            evidence["expected_sha"] = expected_sha
            if not _same_revision(deployed_sha, expected_sha):
                results.append(
                    StepResult(
                        step,
                        STATUS_FAILED,
                        f"running revision {deployed_sha or '<none>'}, expected {expected_sha}",
                        evidence,
                    )
                )
                return False
        if step == STEP_CONTAINER_HEALTH and passed:
            expect = _spec_of(spec, step).get("expect")
            if isinstance(expect, str) and expect and expect not in stdout:
                evidence["expected"] = expect
                results.append(
                    StepResult(step, STATUS_FAILED, f"health output is not {expect!r}", evidence)
                )
                return False
        results.append(
            StepResult(step, STATUS_PASSED if passed else STATUS_FAILED, summary, evidence)
        )
        return passed

    try:
        for step in STEP_ORDER:
            if step not in declared:
                continue
            if step == STEP_ROUTE:
                passed, summary, evidence = await _probe_route(
                    _spec_of(spec, STEP_ROUTE),
                    attempt=attempt,
                    deployed_sha=deployed_sha,
                    transport=route_transport,
                )
                results.append(
                    StepResult(
                        STEP_ROUTE, STATUS_PASSED if passed else STATUS_FAILED, summary, evidence
                    )
                )
            elif step in (STEP_DEPLOY, STEP_REVISION, STEP_CONTAINER_HEALTH, STEP_SMOKE):
                passed = await command_step(step)
            else:  # pragma: no cover - STEP_ORDER has no other member
                continue
            if not passed:
                break
    except GateRefused as refused:
        return refused

    receipt = build_receipt(results, declared=declared)
    if receipt.passed or _spec_of(spec, STEP_ROLLBACK).get("command") is None:
        return receipt
    # A failed transaction must not leave the target half-changed, and a
    # rollback that itself fails is worse news than the deploy — recorded,
    # never swallowed.
    rollback_spec = _spec_of(spec, STEP_ROLLBACK)
    try:
        passed, summary, evidence, _ = await _run_command(
            STEP_ROLLBACK,
            str(rollback_spec.get("command", "")),
            timeout_s=int(rollback_spec.get("timeout_seconds") or 600),
            os_env=os_env,
            conversation_id=conversation_id,
            server_client=server_client,
        )
        rollback = StepResult(
            STEP_ROLLBACK, STATUS_PASSED if passed else STATUS_FAILED, summary, evidence
        )
    except GateRefused as refused:
        rollback = StepResult(
            STEP_ROLLBACK, STATUS_FAILED, f"rollback was not permitted: {refused.reason}"
        )
    return build_receipt(results, declared=declared, rollback=rollback)


__all__ = ["MAX_ROUTE_BODY_BYTES", "ROUTE_TIMEOUT_S", "GateRefused", "run_deployment"]
