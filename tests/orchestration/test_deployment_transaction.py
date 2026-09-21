"""Exit 0 is not a deployment verdict (remediation item 5).

`scriptflow deploy` returned 0, the acceptance check passed on that exit
code, and the service was answering 404 from a route that had never been
published. These tests pin the criterion's shape and the one rule that
incident asks for: a deploy with nothing to verify afterwards is refused
outright, and an unrun step never reads as a satisfied one.
"""

from __future__ import annotations

import pytest

from omnigent.orchestration.deployment_transaction import (
    DEPLOY_COMMAND_MISSING,
    EXPECTED_SHA_MALFORMED,
    NO_PROOF_BEYOND_THE_DEPLOY,
    REVISION_PROBE_MISSING,
    ROUTE_URL_INVALID,
    SPEC_NOT_MAPPING,
    STATUS_FAILED,
    STATUS_NOT_RUN,
    STATUS_PASSED,
    STATUS_SKIPPED,
    STEP_CONTAINER_HEALTH,
    STEP_DEPLOY,
    STEP_ORDER,
    STEP_ROLLBACK,
    STEP_ROUTE,
    STEP_SMOKE,
    StepResult,
    build_receipt,
    validate_deployment,
)
from omnigent.orchestration.task_acceptance import ACCEPTANCE_DEPLOYMENT, validate_acceptance

_FULL = {
    "deploy": {"command": "bash deploy.sh"},
    "expected_sha": "abc1234def5678",
    "revision": {"command": "ssh prod 'cat /srv/app/REVISION'"},
    "container_health": {"command": "docker inspect app", "expect": "healthy"},
    "route": {"url": "https://scripts.example.com/health", "expect_status": 200},
    "smoke": {"command": "node smoke.mjs"},
    "rollback": {"command": "bash rollback.sh"},
}


def test_a_full_criterion_is_valid_and_machine_checkable() -> None:
    assert validate_deployment(_FULL).valid
    verdict = validate_acceptance(ACCEPTANCE_DEPLOYMENT, _FULL)
    assert verdict.valid and verdict.machine_checkable


def test_a_deploy_with_nothing_to_verify_is_refused() -> None:
    """The exact shape that produced the incident: a command, an exit code,
    and no observation of the thing that was supposed to be deployed."""
    verdict = validate_deployment({"deploy": {"command": "bash deploy.sh"}})
    assert not verdict.valid
    assert NO_PROOF_BEYOND_THE_DEPLOY in verdict.reason_codes
    assert "exited" in " ".join(verdict.details)


def test_the_refusal_travels_through_the_task_criterion_gate() -> None:
    verdict = validate_acceptance(ACCEPTANCE_DEPLOYMENT, {"deploy": {"command": "x"}})
    assert not verdict.valid
    assert NO_PROOF_BEYOND_THE_DEPLOY in verdict.reason_codes


@pytest.mark.parametrize(
    "spec,code",
    [
        (None, SPEC_NOT_MAPPING),
        ({"route": {"url": "https://x.example/h"}}, DEPLOY_COMMAND_MISSING),
        ({"deploy": {"command": ""}, "smoke": {"command": "x"}}, DEPLOY_COMMAND_MISSING),
        (
            {"deploy": {"command": "d"}, "expected_sha": "nope!", "revision": {"command": "r"}},
            EXPECTED_SHA_MALFORMED,
        ),
        ({"deploy": {"command": "d"}, "expected_sha": "abc1234"}, REVISION_PROBE_MISSING),
        ({"deploy": {"command": "d"}, "route": {"url": "ftp://x/y"}}, ROUTE_URL_INVALID),
        ({"deploy": {"command": "d"}, "route": {"url": "/relative"}}, ROUTE_URL_INVALID),
    ],
)
def test_malformed_criteria_name_what_is_wrong(spec: object, code: str) -> None:
    verdict = validate_deployment(spec)  # type: ignore[arg-type]
    assert not verdict.valid and code in verdict.reason_codes
    assert verdict.details, "a refusal names the field, not just the code"


def test_declared_steps_are_only_the_ones_the_criterion_asks_for() -> None:
    spec = {"deploy": {"command": "d"}, "route": {"url": "https://x.example/h"}}
    assert validate_deployment(spec).declared_steps == (STEP_DEPLOY, STEP_ROUTE)


def test_an_undeclared_step_is_skipped_and_never_counts_as_passed() -> None:
    receipt = build_receipt(
        [StepResult(STEP_DEPLOY, STATUS_PASSED), StepResult(STEP_ROUTE, STATUS_PASSED)],
        declared=(STEP_DEPLOY, STEP_ROUTE),
    )
    assert receipt.passed
    by_step = {step.step: step for step in receipt.steps}
    assert by_step[STEP_SMOKE].status == STATUS_SKIPPED
    assert by_step[STEP_CONTAINER_HEALTH].status == STATUS_SKIPPED
    assert [step.step for step in receipt.steps] == list(STEP_ORDER)


def test_a_failure_stops_the_transaction_and_the_rest_reads_not_run() -> None:
    receipt = build_receipt(
        [
            StepResult(STEP_DEPLOY, STATUS_PASSED, "exit 0"),
            StepResult(STEP_ROUTE, STATUS_FAILED, "GET https://x/health -> 404"),
        ],
        declared=(STEP_DEPLOY, STEP_ROUTE, STEP_SMOKE),
    )
    assert not receipt.passed
    assert receipt.failed_step == STEP_ROUTE
    by_step = {step.step: step for step in receipt.steps}
    assert by_step[STEP_SMOKE].status == STATUS_NOT_RUN
    assert "404" in receipt.summary


def test_a_declared_step_that_never_ran_cannot_pass_the_receipt() -> None:
    """A transaction cut short mid-way is not a success, even with no failure
    recorded — the missing observation is the point."""
    receipt = build_receipt(
        [StepResult(STEP_DEPLOY, STATUS_PASSED)], declared=(STEP_DEPLOY, STEP_ROUTE)
    )
    assert not receipt.passed


def test_a_failed_rollback_is_louder_than_the_deploy() -> None:
    receipt = build_receipt(
        [StepResult(STEP_ROUTE, STATUS_FAILED, "-> 500")],
        declared=(STEP_DEPLOY, STEP_ROUTE),
        rollback=StepResult(STEP_ROLLBACK, STATUS_FAILED, "exit 2"),
    )
    assert "ROLLBACK FAILED" in receipt.summary
    assert receipt.as_detail()["deployment"]["rollback"]["status"] == STATUS_FAILED


def test_the_receipt_is_one_json_object_naming_every_step() -> None:
    receipt = build_receipt(
        [StepResult(STEP_DEPLOY, STATUS_PASSED, "exit 0", {"exit_code": 0})],
        declared=(STEP_DEPLOY,),
    )
    detail = receipt.as_detail()
    assert detail["deployment"]["passed"] is True
    assert [step["step"] for step in detail["deployment"]["steps"]] == list(STEP_ORDER)
    assert detail["reason"].startswith("deployment verified")
