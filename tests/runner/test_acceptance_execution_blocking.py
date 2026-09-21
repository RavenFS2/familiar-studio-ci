"""``task_check`` pauses a blocked attempt and resumes it on the same attempt.

The fake server below mirrors the kernel rule exactly: only ``ready ->
running`` consumes an attempt; ``waiting_* -> running`` does not.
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


class _Server:
    def __init__(self, *, kind: str, spec: dict[str, Any], state: str, policy: str) -> None:
        self.task: dict[str, Any] = {
            "id": "t1",
            "state": state,
            "attempts": 1,
            "max_attempts": 1,
            "acceptance": {"kind": kind, "spec": spec},
        }
        self.policy = policy
        self.checks: list[dict[str, Any]] = []
        self.transitions: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == _ROUTE:
            return httpx.Response(200, json=self.task)
        body = json.loads(request.content) if request.content else {}
        if path.endswith("/policies/evaluate"):
            return httpx.Response(200, json={"result": self.policy, "reason": "gate"})
        if path == f"{_ROUTE}/acceptance-checks":
            self.checks.append(body)
            return httpx.Response(
                200,
                json={"id": f"c{len(self.checks)}", "attempt": self.task["attempts"], **body},
            )
        if path == f"{_ROUTE}/transitions":
            target = body["target_state"]
            self.transitions.append(target)
            if target == "running" and self.task["state"] == "ready":
                self.task["attempts"] += 1
            self.task["state"] = target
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


async def test_withheld_approval_pauses_in_waiting_approval(tmp_path: Path) -> None:
    """The policy gate refusing to approve the acceptance command is a blocker
    the platform observed: the check says so and the Task pauses, spending
    nothing — before this, the refusal was a bare ``not_evaluated`` and the
    Task stayed ``running`` forever."""
    server = _Server(
        kind="command", spec={"command": "deploy"}, state="running", policy="POLICY_ACTION_ASK"
    )
    result = await _check(server, {"outcome": "passed"}, tmp_path)

    assert server.checks[0]["outcome"] == "blocked"
    assert server.checks[0]["provenance"] == "platform_observed"
    assert server.checks[0]["detail"]["blocker"]["kind"] == "approval"
    assert server.transitions == ["waiting_approval"]
    assert server.task["attempts"] == 1
    assert result["paused"]["state"] == "waiting_approval"
    assert "same attempt" in result["paused"]["message"]


async def test_a_withheld_approval_still_runs_nothing(tmp_path: Path) -> None:
    """Pausing must not weaken the fail-closed rule the gate already had: the
    acceptance command does not execute while approval is outstanding."""
    marker = tmp_path / "ran"
    command = f'"{sys.executable}" -c "open({str(marker)!r}, \'w\').close()"'
    server = _Server(
        kind="command", spec={"command": command}, state="running", policy="POLICY_ACTION_ASK"
    )
    await _check(server, {"outcome": "passed"}, tmp_path)

    assert not marker.exists()
    assert server.checks[0]["outcome"] == "blocked"


async def test_agent_reported_external_blocker_pauses_a_manual_task(tmp_path: Path) -> None:
    server = _Server(kind="manual", spec={"instructions": "x"}, state="running", policy="ALLOW")
    result = await _check(
        server,
        {
            "outcome": "blocked",
            "detail": {"blocker": {"kind": "external", "waiting_on": "server access"}},
        },
        tmp_path,
    )
    check = server.checks[0]
    assert check["outcome"] == "blocked" and check["provenance"] == "agent_reported"
    assert check["detail"]["blocker"] == {
        "kind": "external",
        "waiting_on": "server access",
        "provenance": "agent_reported",
    }
    assert server.transitions == ["waiting_external"]
    assert result["paused"]["attempt"] == 1


async def test_a_vague_block_claim_is_recorded_as_observed_not_paused(tmp_path: Path) -> None:
    """Claiming ``blocked`` without naming the dependency does not park the Task;
    the platform's own observation is what gets recorded."""
    (tmp_path / "out.txt").write_text("ok", encoding="utf-8")
    server = _Server(kind="artifact", spec={"path": "out.txt"}, state="running", policy="ALLOW")
    result = await _check(server, {"outcome": "blocked", "detail": {"note": "stuck"}}, tmp_path)
    assert server.checks[0]["outcome"] == "passed"
    assert server.transitions == []
    assert "paused" not in result


@pytest.mark.parametrize("waiting", ["waiting_external", "waiting_approval"])
async def test_resume_records_on_the_same_attempt(tmp_path: Path, waiting: str) -> None:
    """When the blocker clears, the next check moves the Task back to running
    and records the observation against the SAME attempt number."""
    (tmp_path / "out.txt").write_text("ok", encoding="utf-8")
    server = _Server(kind="artifact", spec={"path": "out.txt"}, state=waiting, policy="ALLOW")
    result = await _check(server, {"outcome": "passed"}, tmp_path)

    assert server.transitions == ["running"]
    assert server.task["attempts"] == 1
    assert server.checks[0]["outcome"] == "passed"
    assert server.checks[0]["provenance"] == "platform_observed"
    assert result["resumed_from"] == {"state": waiting, "attempt": 1}


async def test_a_still_blocked_waiting_task_stays_paused(tmp_path: Path) -> None:
    """A second blocked check on a waiting Task records the blocker again and
    does not transition anywhere."""
    server = _Server(
        kind="manual", spec={"instructions": "x"}, state="waiting_external", policy="A"
    )
    result = await _check(
        server,
        {"outcome": "blocked", "detail": {"blocker": {"kind": "external", "waiting_on": "still"}}},
        tmp_path,
    )
    assert server.transitions == []
    assert server.checks[0]["outcome"] == "blocked"
    assert result["paused"]["state"] == "waiting_external"
