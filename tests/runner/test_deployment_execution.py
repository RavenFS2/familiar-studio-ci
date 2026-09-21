"""The deploy transaction observes what it claims, and records it safely.

The incident these tests encode: `scriptflow deploy` exited 0 while the
external route answered 404, and the acceptance record said "deployed".
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from omnigent.orchestration.deployment_transaction import (
    STATUS_FAILED,
    STATUS_NOT_RUN,
    STATUS_PASSED,
    STEP_DEPLOY,
    STEP_REVISION,
    STEP_ROUTE,
    STEP_SMOKE,
)
from omnigent.runner.deployment_execution import GateRefused, run_deployment

_SHA = "abc1234def5678"


class _Env:
    """An OS environment whose shell answers from a script table."""

    def __init__(self, answers: dict[str, dict[str, Any]]) -> None:
        self.answers = answers
        self.ran: list[str] = []
        self.closed = False

    async def shell(self, *, command: str, timeout: int) -> dict[str, Any]:
        self.ran.append(command)
        return self.answers.get(command, {"exit_code": 0, "stdout": "", "stderr": ""})

    def close(self) -> None:
        self.closed = True


def _server(policy: str = "POLICY_ACTION_ALLOW") -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": policy, "reason": "gate"})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://server")


def _route(status: int = 200, body: str = "ok", headers: dict | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text=body, headers=headers or {})

    return httpx.MockTransport(handler)


def _route_error(exc: Exception):
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return httpx.MockTransport(handler)


async def _run(spec: dict, env: _Env, *, transport=None, policy: str = "POLICY_ACTION_ALLOW"):
    async with _server(policy) as client:
        return await run_deployment(
            spec,
            server_client=client,
            conversation_id="conv",
            os_env=env,
            attempt=1,
            route_transport=transport,
        )


_SPEC = {
    "deploy": {"command": "bash deploy.sh"},
    "expected_sha": _SHA,
    "revision": {"command": "read-revision"},
    "route": {"url": "https://scripts.example.com/health", "expect_status": 200},
    "rollback": {"command": "bash rollback.sh"},
}


async def test_a_deploy_that_exits_zero_still_fails_on_a_404_route() -> None:
    """The incident, as a test. The deploy script succeeded; the thing it was
    supposed to publish was not reachable."""
    env = _Env({"read-revision": {"exit_code": 0, "stdout": f"{_SHA}\n", "stderr": ""}})
    receipt = await _run(_SPEC, env, transport=_route(404, "<html>Not Found</html>"))

    assert not receipt.passed
    assert receipt.failed_step == STEP_ROUTE
    by_step = {step.step: step for step in receipt.steps}
    assert by_step[STEP_DEPLOY].status == STATUS_PASSED, "the script really did exit 0"
    assert by_step[STEP_REVISION].status == STATUS_PASSED
    assert "404" in by_step[STEP_ROUTE].summary
    assert by_step[STEP_ROUTE].evidence["status"] == 404
    assert by_step[STEP_ROUTE].evidence["expected_status"] == 200
    assert "Not Found" in by_step[STEP_ROUTE].evidence["body_head"]


async def test_a_failure_rolls_back_and_the_rollback_is_recorded() -> None:
    env = _Env({"read-revision": {"exit_code": 0, "stdout": _SHA, "stderr": ""}})
    receipt = await _run(_SPEC, env, transport=_route(500, "boom"))

    assert receipt.rollback is not None and receipt.rollback.status == STATUS_PASSED
    assert "bash rollback.sh" in env.ran
    assert "rollback ran" in receipt.summary


async def test_a_failing_rollback_is_reported_louder_than_the_deploy() -> None:
    env = _Env(
        {
            "read-revision": {"exit_code": 0, "stdout": _SHA, "stderr": ""},
            "bash rollback.sh": {"exit_code": 2, "stdout": "", "stderr": "cannot reach host"},
        }
    )
    receipt = await _run(_SPEC, env, transport=_route(500, "boom"))
    assert receipt.rollback is not None and receipt.rollback.status == STATUS_FAILED
    assert "ROLLBACK FAILED" in receipt.summary


async def test_a_deploy_that_kept_the_old_revision_fails_before_the_route() -> None:
    """A silent no-op deploy is caught by reading the revision back, which is
    where the original story actually began."""
    env = _Env({"read-revision": {"exit_code": 0, "stdout": "0000000badc0de", "stderr": ""}})
    receipt = await _run(_SPEC, env, transport=_route(200))

    assert receipt.failed_step == STEP_REVISION
    by_step = {step.step: step for step in receipt.steps}
    assert by_step[STEP_REVISION].evidence["observed_sha"] == "0000000badc0de"
    assert by_step[STEP_REVISION].evidence["expected_sha"] == _SHA
    assert by_step[STEP_ROUTE].status == STATUS_NOT_RUN, (
        "a later step would describe the old build"
    )


async def test_an_empty_revision_reading_is_not_a_match() -> None:
    env = _Env({"read-revision": {"exit_code": 0, "stdout": "  \n", "stderr": ""}})
    receipt = await _run(_SPEC, env, transport=_route(200))
    assert receipt.failed_step == STEP_REVISION


async def test_a_transport_failure_records_the_exception_type_not_just_httperror() -> None:
    """A bare `HTTPError` is what made the original report overstate the
    outage; the class distinguishes "nothing listening" from "no such name"."""
    env = _Env({"read-revision": {"exit_code": 0, "stdout": _SHA, "stderr": ""}})
    receipt = await _run(
        _SPEC, env, transport=_route_error(httpx.ConnectError("connection refused"))
    )
    route = next(step for step in receipt.steps if step.step == STEP_ROUTE)
    assert route.evidence["error"].startswith("ConnectError")
    assert route.evidence["status"] is None
    assert "connection refused" in route.evidence["error"]


async def test_a_redirect_is_not_a_healthy_route() -> None:
    env = _Env({"read-revision": {"exit_code": 0, "stdout": _SHA, "stderr": ""}})
    receipt = await _run(
        _SPEC, env, transport=_route(302, "", {"location": "https://login.example/"})
    )
    route = next(step for step in receipt.steps if step.step == STEP_ROUTE)
    assert route.status == STATUS_FAILED
    assert route.evidence["headers"]["location"] == "https://login.example/"


async def test_the_recorded_route_evidence_carries_no_query_string_or_cookie() -> None:
    spec = {
        "deploy": {"command": "d"},
        "route": {
            "url": "https://scripts.example.com/health?token=super-secret-value",
            "expect_status": 200,
        },
    }
    env = _Env({})
    receipt = await _run(
        spec, env, transport=_route(200, "ok", {"set-cookie": "session=abc; HttpOnly"})
    )
    route = next(step for step in receipt.steps if step.step == STEP_ROUTE)
    blob = json.dumps(route.evidence)
    assert "super-secret-value" not in blob
    assert "set-cookie" not in blob and "session=abc" not in blob
    assert route.evidence["url"] == "https://scripts.example.com/health"


async def test_a_body_mismatch_fails_even_on_a_200() -> None:
    spec = {
        "deploy": {"command": "d"},
        "route": {
            "url": "https://x.example/health",
            "expect_status": 200,
            "expect_body_contains": "ready",
        },
    }
    receipt = await _run(spec, _Env({}), transport=_route(200, "maintenance"))
    assert receipt.failed_step == STEP_ROUTE
    assert (
        "does not contain"
        in next(step for step in receipt.steps if step.step == STEP_ROUTE).summary
    )


async def test_a_refused_policy_gate_runs_nothing_and_is_not_a_failed_deploy() -> None:
    env = _Env({})
    outcome = await _run(_SPEC, env, transport=_route(200), policy="POLICY_ACTION_DENY")
    assert isinstance(outcome, GateRefused)
    assert outcome.step == STEP_DEPLOY
    assert env.ran == [], "nothing was deployed"


async def test_a_full_pass_reports_every_declared_step() -> None:
    spec = {
        "deploy": {"command": "bash deploy.sh"},
        "expected_sha": _SHA,
        "revision": {"command": "read-revision"},
        "container_health": {"command": "docker inspect app", "expect": "healthy"},
        "route": {"url": "https://x.example/health", "expect_status": 200},
        "smoke": {"command": "node smoke.mjs"},
    }
    env = _Env(
        {
            "read-revision": {"exit_code": 0, "stdout": _SHA, "stderr": ""},
            "docker inspect app": {"exit_code": 0, "stdout": "healthy", "stderr": ""},
        }
    )
    receipt = await _run(spec, env, transport=_route(200, "ready"))
    assert receipt.passed
    assert all(
        step.status == STATUS_PASSED
        for step in receipt.steps
        if step.step in {STEP_DEPLOY, STEP_REVISION, STEP_ROUTE, STEP_SMOKE}
    )
    assert "bash deploy.sh" in env.ran and "node smoke.mjs" in env.ran


async def test_an_unhealthy_container_fails_before_the_route() -> None:
    spec = {
        "deploy": {"command": "d"},
        "container_health": {"command": "docker inspect app", "expect": "healthy"},
        "route": {"url": "https://x.example/health"},
    }
    env = _Env({"docker inspect app": {"exit_code": 0, "stdout": "starting", "stderr": ""}})
    receipt = await _run(spec, env, transport=_route(200))
    assert receipt.failed_step == "container_health"


@pytest.mark.parametrize("failing", ["bash deploy.sh", "node smoke.mjs"])
async def test_a_nonzero_command_step_fails_the_transaction(failing: str) -> None:
    spec = {"deploy": {"command": "bash deploy.sh"}, "smoke": {"command": "node smoke.mjs"}}
    env = _Env({failing: {"exit_code": 3, "stdout": "", "stderr": "nope"}})
    receipt = await _run(spec, env)
    assert not receipt.passed
    assert "exit 3" in next(step.summary for step in receipt.steps if step.status == STATUS_FAILED)
