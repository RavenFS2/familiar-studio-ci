"""A deploy is one transaction, and exit 0 is not its verdict.

The incident
------------

`scriptflow deploy` returned exit code 0. The container was up, the
image was current, and the acceptance check passed on that exit code.
The service was answering 404 on its external route, because the route
had never been published. "Deployed" was recorded, the milestone was
counted, and the defect surfaced only when a person opened the URL.

Exit 0 means the deploy *script* finished. It says nothing about whether
the intended revision is the one running, whether the container considers
itself healthy, whether the route the user types reaches it, or whether
anything works end to end. Those are four separate observations, and a
deploy that cannot produce all four has not been proven.

The transaction
---------------

One acceptance criterion declares the whole thing, and the platform runs
it as an ordered transaction:

1. ``deploy`` — the command that performs the deployment.
2. ``revision`` — read back what is actually running and compare it to
   the exact SHA the criterion declared. A deploy that silently kept the
   old image fails here, which is where the 404 story really began.
3. ``container_health`` — the container's own verdict on itself.
4. ``route`` — the external URL a user would open, with the status and a
   bounded body recorded either way (see
   :mod:`omnigent.runtime.http_diagnostics`).
5. ``smoke`` — an end-to-end exercise of the deployed thing.

Later steps do not run once a step has failed: their result would
describe the previous revision. When any step fails and the criterion
declared a ``rollback``, the rollback runs and its own outcome is
recorded — including a failed rollback, which is worse news than the
deploy and must never be swallowed.

The receipt is one object: every step with its status and evidence, the
first failing step, whether a rollback ran and what it did, and the
overall verdict. A step that was not declared is reported as
``skipped``, never as passed: this module refuses to let an absent check
read as a satisfied one.

This module decides and validates. It runs nothing — execution lives in
:mod:`omnigent.runner.deployment_execution`, which owns the shell, the
policy gate and the network.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

#: Steps in the only order they may run.
STEP_DEPLOY = "deploy"
STEP_REVISION = "revision"
STEP_CONTAINER_HEALTH = "container_health"
STEP_ROUTE = "route"
STEP_SMOKE = "smoke"
STEP_ROLLBACK = "rollback"

#: The ordered transaction. ``rollback`` is not in it: it is the
#: compensating action, not a step of the forward path.
STEP_ORDER: tuple[str, ...] = (
    STEP_DEPLOY,
    STEP_REVISION,
    STEP_CONTAINER_HEALTH,
    STEP_ROUTE,
    STEP_SMOKE,
)

#: A step's outcome.
STATUS_PASSED = "passed"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"
STATUS_NOT_RUN = "not_run"

#: Validation reason codes.
SPEC_NOT_MAPPING = "DEPLOYMENT_SPEC_NOT_MAPPING"
DEPLOY_COMMAND_MISSING = "DEPLOYMENT_DEPLOY_COMMAND_MISSING"
EXPECTED_SHA_MALFORMED = "DEPLOYMENT_EXPECTED_SHA_MALFORMED"
REVISION_PROBE_MISSING = "DEPLOYMENT_REVISION_PROBE_MISSING"
STEP_SPEC_INVALID = "DEPLOYMENT_STEP_SPEC_INVALID"
ROUTE_URL_INVALID = "DEPLOYMENT_ROUTE_URL_INVALID"
NO_PROOF_BEYOND_THE_DEPLOY = "DEPLOYMENT_NO_PROOF_BEYOND_THE_DEPLOY"

_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")
_HTTP_URL_RE = re.compile(r"^https?://[^\s/$.?#][^\s]*$", re.I)

#: Upper bound for any single step, in seconds.
MAX_STEP_TIMEOUT_S = 3600
#: Default when a step declares none.
DEFAULT_STEP_TIMEOUT_S = 600


@dataclass(frozen=True, slots=True)
class DeploymentValidation:
    """Whether a deployment criterion is well-formed.

    :param valid: ``True`` when the criterion can be executed.
    :param reason_codes: Codes in a stable order.
    :param details: Human-readable lines naming what is wrong.
    :param declared_steps: The forward steps this criterion declares.
    """

    valid: bool
    reason_codes: tuple[str, ...] = ()
    details: tuple[str, ...] = ()
    declared_steps: tuple[str, ...] = ()


def _command_of(value: Any) -> str | None:
    if isinstance(value, Mapping):
        command = value.get("command")
        return command if isinstance(command, str) and command.strip() else None
    return None


def _timeout_of(value: Any) -> int:
    if isinstance(value, Mapping):
        timeout = value.get("timeout_seconds")
        if isinstance(timeout, int) and not isinstance(timeout, bool):
            if 1 <= timeout <= MAX_STEP_TIMEOUT_S:
                return timeout
    return DEFAULT_STEP_TIMEOUT_S


def validate_deployment(spec: Mapping[str, Any] | None) -> DeploymentValidation:
    """Decide whether a ``deployment`` criterion is well-formed.

    Shape only — that a command exists, not that it works. The one
    judgement beyond shape is :data:`NO_PROOF_BEYOND_THE_DEPLOY`: a
    criterion that declares a deploy command and nothing to verify
    afterwards is refused outright, because accepting it would recreate
    exactly the "exit 0 means deployed" record this module exists to
    remove.

    :param spec: The criterion's spec mapping.
    :returns: The validation.
    """
    codes: list[str] = []
    details: list[str] = []
    if not isinstance(spec, Mapping):
        return DeploymentValidation(
            False, (SPEC_NOT_MAPPING,), (f"spec: must be an object; got {type(spec).__name__}",)
        )

    if _command_of(spec.get(STEP_DEPLOY)) is None:
        codes.append(DEPLOY_COMMAND_MISSING)
        details.append("deploy: must be an object with a non-empty 'command'")

    expected_sha = spec.get("expected_sha")
    if expected_sha is not None and (
        not isinstance(expected_sha, str) or not _SHA_RE.match(expected_sha)
    ):
        codes.append(EXPECTED_SHA_MALFORMED)
        details.append("expected_sha: must be 7..64 lowercase hex characters")

    revision = spec.get(STEP_REVISION)
    if expected_sha is not None:
        if _command_of(revision) is None and not isinstance(
            (revision or {}).get("url") if isinstance(revision, Mapping) else None, str
        ):
            codes.append(REVISION_PROBE_MISSING)
            details.append(
                "revision: expected_sha was declared, so name how to read the running "
                "revision back — {'command': ...} or {'url': ...}"
            )

    for step in (STEP_CONTAINER_HEALTH, STEP_SMOKE, STEP_ROLLBACK):
        value = spec.get(step)
        if value is not None and _command_of(value) is None:
            codes.append(STEP_SPEC_INVALID)
            details.append(f"{step}: must be an object with a non-empty 'command'")

    route = spec.get(STEP_ROUTE)
    if route is not None:
        url = route.get("url") if isinstance(route, Mapping) else None
        if not isinstance(url, str) or not _HTTP_URL_RE.match(url):
            codes.append(ROUTE_URL_INVALID)
            details.append("route.url: must be an absolute http(s) URL")

    declared = tuple(
        step
        for step in STEP_ORDER
        if step == STEP_DEPLOY
        or (step == STEP_REVISION and expected_sha is not None)
        or (step != STEP_REVISION and spec.get(step) is not None)
    )
    if declared == (STEP_DEPLOY,):
        codes.append(NO_PROOF_BEYOND_THE_DEPLOY)
        details.append(
            "a deploy command alone proves only that the script exited; declare at least "
            "one of expected_sha (+revision), container_health, route or smoke"
        )
    return DeploymentValidation(not codes, tuple(codes), tuple(details), declared)


@dataclass(frozen=True, slots=True)
class StepResult:
    """One step of the transaction.

    :param step: One of :data:`STEP_ORDER` or :data:`STEP_ROLLBACK`.
    :param status: ``passed`` / ``failed`` / ``skipped`` / ``not_run``.
    :param summary: One line naming what happened.
    :param evidence: The step's own facts — exit code and streams for a
        command, the HTTP diagnostic for a route.
    """

    step: str
    status: str
    summary: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)

    def as_detail(self) -> dict[str, Any]:
        """:returns: The step's JSON record."""
        record: dict[str, Any] = {"step": self.step, "status": self.status}
        if self.summary:
            record["summary"] = self.summary
        if self.evidence:
            record["evidence"] = self.evidence
        return record


@dataclass(frozen=True, slots=True)
class DeploymentReceipt:
    """The single verdict of one deployment transaction.

    :param passed: ``True`` only when every declared step passed.
    :param steps: Every step, in order, including the ones not declared
        and the ones never reached.
    :param failed_step: The first step that failed, or ``None``.
    :param rollback: The rollback's own result, or ``None`` when none was
        declared or none was needed.
    """

    passed: bool
    steps: tuple[StepResult, ...]
    failed_step: str | None = None
    rollback: StepResult | None = None

    @property
    def summary(self) -> str:
        """:returns: One line for the acceptance record."""
        if self.passed:
            names = ", ".join(step.step for step in self.steps if step.status == STATUS_PASSED)
            return f"deployment verified ({names})"
        failing = next((s for s in self.steps if s.step == self.failed_step), None)
        detail = f": {failing.summary}" if failing is not None and failing.summary else ""
        rollback = ""
        if self.rollback is not None:
            rollback = (
                "; rollback ran"
                if self.rollback.status == STATUS_PASSED
                else f"; ROLLBACK {self.rollback.status.upper()}"
            )
        return f"deployment failed at {self.failed_step}{detail}{rollback}"

    def as_detail(self) -> dict[str, Any]:
        """:returns: The JSON record stored on the acceptance check."""
        record: dict[str, Any] = {
            "deployment": {
                "passed": self.passed,
                "failed_step": self.failed_step,
                "steps": [step.as_detail() for step in self.steps],
            },
            "reason": self.summary,
        }
        if self.rollback is not None:
            record["deployment"]["rollback"] = self.rollback.as_detail()
        return record


def build_receipt(
    results: Sequence[StepResult],
    *,
    declared: Sequence[str],
    rollback: StepResult | None = None,
) -> DeploymentReceipt:
    """Assemble the receipt from what ran.

    Every step of :data:`STEP_ORDER` appears exactly once: the ones that
    ran with their result, the undeclared ones as ``skipped``, and the
    ones after a failure as ``not_run``. An absent check never reads as a
    satisfied one, and a step nobody reached never reads as either.

    :param results: Results for the steps that ran, in run order.
    :param declared: The steps the criterion declared.
    :param rollback: The rollback result, when one ran.
    :returns: The receipt.
    """
    by_step = {result.step: result for result in results}
    steps: list[StepResult] = []
    failed_step: str | None = None
    for step in STEP_ORDER:
        if step in by_step:
            result = by_step[step]
            if result.status == STATUS_FAILED and failed_step is None:
                failed_step = step
        elif step not in declared:
            result = StepResult(step, STATUS_SKIPPED, "not declared by the criterion")
        else:
            result = StepResult(step, STATUS_NOT_RUN, "an earlier step failed")
        steps.append(result)
    passed = failed_step is None and all(
        by_step.get(step, StepResult(step, STATUS_NOT_RUN)).status == STATUS_PASSED
        for step in declared
    )
    return DeploymentReceipt(passed, tuple(steps), failed_step, rollback)


__all__ = [
    "DEFAULT_STEP_TIMEOUT_S",
    "DEPLOY_COMMAND_MISSING",
    "EXPECTED_SHA_MALFORMED",
    "MAX_STEP_TIMEOUT_S",
    "NO_PROOF_BEYOND_THE_DEPLOY",
    "REVISION_PROBE_MISSING",
    "ROUTE_URL_INVALID",
    "SPEC_NOT_MAPPING",
    "STATUS_FAILED",
    "STATUS_NOT_RUN",
    "STATUS_PASSED",
    "STATUS_SKIPPED",
    "STEP_CONTAINER_HEALTH",
    "STEP_DEPLOY",
    "STEP_ORDER",
    "STEP_REVISION",
    "STEP_ROLLBACK",
    "STEP_ROUTE",
    "STEP_SMOKE",
    "STEP_SPEC_INVALID",
    "DeploymentReceipt",
    "DeploymentValidation",
    "StepResult",
    "build_receipt",
    "validate_deployment",
]
