"""The runner refuses a repeat that does not name its cause, before running it.

The gate has to bite *before* execution: the whole point is that the
second deploy never happens until somebody says which failure it is for.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.inner.datamodel import OSEnvSpec
from omnigent.inner.os_env import create_os_environment
from omnigent.runner.acceptance_execution import run_task_check

_ROUTE = "/v1/tasks/t1"
_PASS = f'"{sys.executable}" -c "raise SystemExit(0)"'
_FAIL = f'"{sys.executable}" -c "raise SystemExit(3)"'


class _Server:
    def __init__(self, *, command: str, attempts: int, checks: list[dict[str, Any]]) -> None:
        self.task: dict[str, Any] = {
            "id": "t1",
            "state": "running",
            "attempts": attempts,
            "max_attempts": 3,
            "acceptance": {"kind": "command", "spec": {"command": command}},
        }
        self.recorded: list[dict[str, Any]] = []
        self.transitions: list[str] = []
        self.listed = list(checks)
        self.check_reads = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == _ROUTE:
            return httpx.Response(200, json=self.task)
        if request.method == "GET" and path == f"{_ROUTE}/acceptance-checks":
            self.check_reads += 1
            return httpx.Response(200, json={"object": "list", "data": self.listed})
        body = json.loads(request.content) if request.content else {}
        if path.endswith("/policies/evaluate"):
            return httpx.Response(200, json={"result": "POLICY_ACTION_ALLOW"})
        if path == f"{_ROUTE}/acceptance-checks":
            self.recorded.append(body)
            return httpx.Response(
                200,
                json={"id": f"c{len(self.recorded)}", "attempt": self.task["attempts"], **body},
            )
        if path == f"{_ROUTE}/transitions":
            target = body["target_state"]
            self.transitions.append(target)
            if target == "running" and self.task["state"] == "ready":
                self.task["attempts"] += 1
            self.task["state"] = target
            if target in ("failed", "succeeded", "abandoned"):
                self.task["terminal_reason"] = body.get("terminal_reason")
            return httpx.Response(200, json=self.task)
        raise AssertionError(f"unexpected {request.method} {path}")

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(self.handler), base_url="http://server"
        )


async def _check(server: _Server, args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    async with server.client() as client:
        raw = await run_task_check(
            {"task_id": "t1", **args},
            server_client=client,
            conversation_id="conv",
            os_env_factory=lambda: create_os_environment(
                OSEnvSpec(type="caller_process", cwd=str(workspace))
            ),
            workspace=workspace,
        )
    return json.loads(raw)


def _failed_check(command: str, reason: str, signature_class: str = "external") -> dict[str, Any]:
    return {
        "attempt": 1,
        "outcome": "failed",
        "provenance": "platform_observed",
        "detail": {
            "command": command,
            "exit_code": 1,
            "reason": reason,
            "failure_class": {"class": signature_class},
        },
    }


async def test_a_repeat_without_a_stated_cause_runs_nothing(tmp_path: Path) -> None:
    marker = tmp_path / "deployed"
    command = f'"{sys.executable}" -c "open({str(marker)!r}, \'w\').close()"'
    server = _Server(
        command=command,
        attempts=2,
        checks=[_failed_check(command, "route /health returned 404")],
    )

    result = await _check(server, {"outcome": "passed"}, tmp_path)

    assert not marker.exists(), "the second deploy must not run"
    assert result["error"] == "cause_linkage_required"
    assert result["reason_code"] == "CAUSE_LINKAGE_MISSING"
    assert "404" in result["message"]
    assert server.recorded == [] and server.transitions == []


async def test_naming_the_recorded_cause_lets_the_repeat_run(tmp_path: Path) -> None:
    server = _Server(
        command=_PASS, attempts=2, checks=[_failed_check(_PASS, "route /health returned 404")]
    )
    signature = server.listed[0]["detail"]
    from omnigent.orchestration.failure_signature import signature_of

    result = await _check(
        server,
        {
            "outcome": "passed",
            "detail": {
                "cause_fix": {
                    "addresses": signature_of(signature),
                    "change": "published the route in the ingress",
                }
            },
        },
        tmp_path,
    )
    assert "error" not in result
    assert server.recorded[0]["outcome"] == "passed"


async def test_a_first_attempt_is_never_gated_and_reads_no_check_log(tmp_path: Path) -> None:
    server = _Server(command=_PASS, attempts=1, checks=[])
    result = await _check(server, {"outcome": "passed"}, tmp_path)
    assert "error" not in result
    assert server.check_reads == 0, "the ordinary first check costs no extra round trip"


async def test_the_retry_message_hands_back_the_signature_to_quote(tmp_path: Path) -> None:
    server = _Server(command=_FAIL, attempts=1, checks=[])
    result = await _check(server, {"outcome": "passed"}, tmp_path)
    signature = result["retry"]["failure_signature"]
    assert signature and signature in result["retry"]["message"]
    assert "cause_fix" in result["retry"]["message"]


async def test_the_same_failure_after_a_stated_fix_stops_the_repair_loop(tmp_path: Path) -> None:
    """The stated fix did not work. Rather than spend the remaining budget on
    the same cause, the task closes and says so."""
    from omnigent.orchestration.failure_signature import signature_of

    prior = _failed_check(_FAIL, "exit 3, expected 0", signature_class="product")
    prior["detail"]["exit_code"] = 3
    server = _Server(command=_FAIL, attempts=2, checks=[prior])

    result = await _check(
        server,
        {
            "outcome": "failed",
            "detail": {
                "cause_fix": {
                    "addresses": signature_of(prior["detail"]),
                    "change": "changed the container HEALTHCHECK",
                }
            },
        },
        tmp_path,
    )

    assert result["repeated_cause"]["reason_code"] == "CAUSE_UNCHANGED_AFTER_FIX"
    assert server.transitions == ["failed"], "no further attempt is spent on the same cause"
    assert "repeated unchanged" in server.task["terminal_reason"]


async def test_an_unreadable_check_log_does_not_block_the_check(tmp_path: Path) -> None:
    """This gate exists to stop a wasted repeat, not to become a new way for
    checks to fail."""

    class _Broken(_Server):
        def handler(self, request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path.endswith("/acceptance-checks"):
                return httpx.Response(500, json={})
            return super().handler(request)

    server = _Broken(command=_PASS, attempts=2, checks=[])
    result = await _check(server, {"outcome": "passed"}, tmp_path)
    assert "error" not in result
    assert server.recorded[0]["outcome"] == "passed"


@pytest.mark.parametrize("kind,spec", [("manual", {"instructions": "x"}), ("judge", {"q": "y"})])
async def test_non_platform_kinds_are_not_gated(tmp_path: Path, kind: str, spec: dict) -> None:
    server = _Server(command=_PASS, attempts=2, checks=[_failed_check(_PASS, "whatever")])
    server.task["acceptance"] = {"kind": kind, "spec": spec}
    result = await _check(server, {"outcome": "passed"}, tmp_path)
    assert "error" not in result
