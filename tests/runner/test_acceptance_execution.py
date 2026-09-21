"""The runner observes ``command``/``artifact`` acceptance itself (FS-TASK-VERIFY-01).

Before this module every acceptance check in the live store was
``agent_reported`` — 405 of 405 on 2026-09-10 — so the verified/asserted split
the task metric exists for had nothing on the verified side. These tests pin
the three properties that give the record its meaning: the runner's
observation, not the agent's claim, is what gets recorded; an acceptance
command passes the same policy gate a shell call would before it runs; and a
failed observation spends the attempt budget the declarer granted, closing
the task when it is gone.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from omnigent.inner.datamodel import OSEnvSpec
from omnigent.inner.os_env import create_os_environment
from omnigent.runner.acceptance_execution import (
    AcceptanceObservation,
    observe_artifact,
    run_task_check,
)

_PASS = f'"{sys.executable}" -c "raise SystemExit(0)"'
_FAIL = f'"{sys.executable}" -c "raise SystemExit(3)"'


class _FakeServer:
    """A task row plus the three routes ``task_check`` talks to."""

    def __init__(
        self,
        *,
        kind: str,
        spec: dict[str, Any],
        state: str = "running",
        attempts: int = 1,
        max_attempts: int = 1,
        policy: str = "POLICY_ACTION_ALLOW",
        policy_status: int = 200,
    ) -> None:
        self.task: dict[str, Any] = {
            "id": "t1",
            "state": state,
            "attempts": attempts,
            "max_attempts": max_attempts,
            "acceptance": {"kind": kind, "spec": spec},
        }
        self.policy = policy
        self.policy_status = policy_status
        self.checks: list[dict[str, Any]] = []
        self.transitions: list[dict[str, Any]] = []
        self.policy_events: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/v1/tasks/t1":
            return httpx.Response(200, json=self.task)
        body = json.loads(request.content) if request.content else {}
        if path.endswith("/policies/evaluate"):
            self.policy_events.append(body["event"])
            if self.policy_status != 200:
                return httpx.Response(self.policy_status, json={})
            return httpx.Response(200, json={"result": self.policy, "reason": "blast radius"})
        if path == "/v1/tasks/t1/acceptance-checks":
            self.checks.append(body)
            return httpx.Response(
                200,
                json={
                    "id": f"c{len(self.checks)}",
                    "attempt": self.task["attempts"],
                    "outcome": body["outcome"],
                    "provenance": body["provenance"],
                },
            )
        if path == "/v1/tasks/t1/transitions":
            self.transitions.append(body)
            target = body["target_state"]
            if target == "running":
                self.task["attempts"] += 1
            self.task["state"] = target
            if target in ("failed", "abandoned", "succeeded"):
                self.task["closed"] = True
                self.task["terminal_reason"] = body.get("terminal_reason")
            return httpx.Response(200, json=self.task)
        raise AssertionError(f"unexpected request {request.method} {path}")

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(self.handler), base_url="http://server"
        )


async def _check(server: _FakeServer, args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    async with server.client() as client:
        result = await run_task_check(
            {"task_id": "t1", **args},
            server_client=client,
            conversation_id="conv_caller",
            os_env_factory=lambda: create_os_environment(
                OSEnvSpec(type="caller_process", cwd=str(workspace))
            ),
            workspace=workspace,
        )
    return json.loads(result)


class TestCommandObservation:
    @pytest.mark.parametrize(
        "result",
        [
            {"exit_code": False},
            {"exit_code": 0, "error": "shell transport failed"},
            {"exit_code": 0, "cleanup_failed": True},
        ],
    )
    async def test_invalid_execution_is_not_attested_or_charged_an_attempt(
        self,
        tmp_path: Path,
        result: dict[str, Any],
    ) -> None:
        server = _FakeServer(kind="command", spec={"command": "test-command"})
        env = SimpleNamespace(shell=AsyncMock(return_value=result), close=Mock())
        async with server.client() as client:
            await run_task_check(
                {"task_id": "t1", "outcome": "passed"},
                server_client=client,
                conversation_id="invalid-execution",
                os_env_factory=lambda: env,
                workspace=tmp_path,
            )
        assert server.checks[0]["outcome"] == "not_evaluated"
        assert server.transitions == []
        assert server.checks[0]["detail"]["reason"]
        env.close.assert_called_once()

    async def test_large_output_keeps_leading_diagnostic_and_honest_omission_count(
        self,
        tmp_path: Path,
    ) -> None:
        server = _FakeServer(kind="command", spec={"command": "lint"})
        stdout = "src/app.ts:12 error unused expression\n" + "x" * 2800000 + "\n1 error"
        stderr = "first diagnostic\n" + "y" * 10000 + "\nlast diagnostic"
        env = SimpleNamespace(
            shell=AsyncMock(
                return_value={
                    "exit_code": 1,
                    "stdout": stdout,
                    "stderr": stderr,
                }
            ),
            close=Mock(),
        )
        async with server.client() as client:
            await run_task_check(
                {"task_id": "t1", "outcome": "passed"},
                server_client=client,
                conversation_id="large-output",
                os_env_factory=lambda: env,
                workspace=tmp_path,
            )
        detail = server.checks[0]["detail"]
        for name, stream in (("stdout", stdout), ("stderr", stderr)):
            assert detail[f"{name}_head"] == stream[:2000]
            assert detail[f"{name}_tail"] == stream[-2000:]
            assert detail[f"{name}_chars"] == len(stream)
            assert detail[f"{name}_omitted_chars"] == len(stream) - 4000
            assert detail[f"{name}_sha256"] == hashlib.sha256(stream.encode()).hexdigest()
        assert len(json.dumps(detail)) < 12000
        assert server.checks[0]["outcome"] == "failed"

    async def test_command_check_binds_the_artifact_version(self, tmp_path: Path) -> None:
        (tmp_path / "output.txt").write_text("result", encoding="utf-8")
        server = _FakeServer(kind="command", spec={"command": _PASS, "artifacts": ["output.txt"]})
        await _check(server, {"outcome": "passed"}, tmp_path)
        assert server.checks[0]["detail"]["artifacts"] == [
            {
                "path": "output.txt",
                "size_bytes": 6,
                "sha256": "f6a214f7a5fcda0c2cee9660b7fc29f5649e3c68aad48e20e950137c98913a68",
            }
        ]

    async def test_the_runner_runs_the_command_and_records_what_it_saw(
        self, tmp_path: Path
    ) -> None:
        """A passing command is ``platform_observed``; the agent's claim is kept aside."""
        server = _FakeServer(kind="command", spec={"command": _PASS})
        result = await _check(server, {"outcome": "failed", "detail": {"note": "?"}}, tmp_path)

        assert len(server.checks) == 1
        check = server.checks[0]
        assert check["provenance"] == "platform_observed"
        assert check["outcome"] == "passed"
        assert check["detail"]["exit_code"] == 0
        assert check["detail"]["agent_claimed"] == {"outcome": "failed", "note": "?"}
        assert result["observation"]["summary"] == "passed: exit 0"
        assert server.transitions == []

    async def test_the_command_is_gated_as_a_shell_call_before_it_runs(
        self, tmp_path: Path
    ) -> None:
        """The same TOOL_CALL policies that govern ``sys_os_shell`` govern the check."""
        server = _FakeServer(kind="command", spec={"command": _PASS})
        await _check(server, {"outcome": "passed"}, tmp_path)

        assert server.policy_events == [
            {
                "type": "PHASE_TOOL_CALL",
                "data": {"name": "sys_os_shell", "arguments": {"command": _PASS}},
            }
        ]

    @pytest.mark.parametrize(
        ("policy", "status", "reason_fragment"),
        [
            ("POLICY_ACTION_DENY", 200, "denied by policy"),
            ("POLICY_ACTION_ALLOW", 503, "returned 503"),
        ],
    )
    async def test_a_refused_or_unavailable_gate_records_not_evaluated_and_runs_nothing(
        self, tmp_path: Path, policy: str, status: int, reason_fragment: str
    ) -> None:
        """Fail closed: a check the policy layer cannot vouch for is not a check.

        A verdict of ``ASK`` is no longer in this list: an approval the
        platform asked for and did not get is a *blocker*, not an
        unevaluated check, so it now parks the task in ``waiting_approval``
        (see ``tests/runner/test_acceptance_execution_blocking.py``, which
        also re-proves that nothing runs). A denial and an unreachable
        policy route stay here — neither says the work is waiting on
        anyone, only that this check cannot be made.

        :param policy: The server verdict.
        :param status: The HTTP status the policy route answers with.
        :param reason_fragment: What the recorded reason must name.
        """
        marker = tmp_path / "ran"
        command = f'"{sys.executable}" -c "open({str(marker)!r}, \'w\').close()"'
        server = _FakeServer(
            kind="command",
            spec={"command": command},
            max_attempts=3,
            policy=policy,
            policy_status=status,
        )
        result = await _check(server, {"outcome": "passed"}, tmp_path)

        assert not marker.exists()
        check = server.checks[0]
        assert check["outcome"] == "not_evaluated"
        assert check["provenance"] == "platform_observed"
        assert reason_fragment in check["detail"]["reason"]
        # A refusal is not the agent's failure: no attempt is spent on it.
        assert server.transitions == []
        assert "acceptance not evaluated" in result["warning"]

    async def test_policy_refusal_does_not_resume_a_ready_task_or_spend_attempt(
        self, tmp_path: Path
    ) -> None:
        """Runner-loss recovery stays ready until the platform can execute its check."""
        server = _FakeServer(
            kind="command",
            spec={"command": _PASS},
            state="ready",
            attempts=1,
            max_attempts=3,
            policy="POLICY_ACTION_DENY",
        )
        result = await _check(server, {"outcome": "passed"}, tmp_path)

        assert server.transitions == []
        assert server.task["attempts"] == 1
        assert server.task["state"] == "ready"
        assert result["observation"]["outcome"] == "not_evaluated"

    async def test_a_failed_command_with_budget_left_starts_the_next_attempt(
        self, tmp_path: Path
    ) -> None:
        """The bounded repair loop: fail, spend one attempt, tell the agent."""
        server = _FakeServer(kind="command", spec={"command": _FAIL}, max_attempts=3)
        result = await _check(server, {"outcome": "passed"}, tmp_path)

        check = server.checks[0]
        assert check["outcome"] == "failed"
        assert check["detail"]["exit_code"] == 3
        assert check["detail"]["reason"] == "exit 3, expected 0"
        assert [t["target_state"] for t in server.transitions] == ["ready", "running"]
        assert result["retry"]["attempt"] == 2
        assert result["retry"]["max_attempts"] == 3
        assert "task_check again" in result["retry"]["message"]

    async def test_a_failed_command_with_no_budget_left_closes_the_task_failed(
        self, tmp_path: Path
    ) -> None:
        """An exhausted budget is a verdict, recorded with the observation as its reason."""
        server = _FakeServer(kind="command", spec={"command": _FAIL}, max_attempts=1)
        result = await _check(server, {"outcome": "passed"}, tmp_path)

        assert len(server.transitions) == 1
        close = server.transitions[0]
        assert close["target_state"] == "failed"
        assert "exit 3, expected 0" in close["terminal_reason"]
        assert "attempt 1 of 1" in close["terminal_reason"]
        assert result["closed"]["state"] == "failed"

    async def test_an_expected_nonzero_exit_code_is_honoured(self, tmp_path: Path) -> None:
        server = _FakeServer(kind="command", spec={"command": _FAIL, "expected_exit_code": 3})
        await _check(server, {"outcome": "passed"}, tmp_path)
        assert server.checks[0]["outcome"] == "passed"

    async def test_an_interrupted_ready_task_is_started_before_its_check(
        self, tmp_path: Path
    ) -> None:
        """A task a lost runner left ``ready`` resumes on the attempt it is checked on."""
        server = _FakeServer(
            kind="command", spec={"command": _PASS}, state="ready", attempts=1, max_attempts=3
        )
        result = await _check(server, {"outcome": "passed"}, tmp_path)

        assert server.transitions[0] == {"target_state": "running"}
        assert result["resumed_attempt"] == 2
        assert server.checks[0]["outcome"] == "passed"

    async def test_a_closed_task_is_refused_before_anything_runs(self, tmp_path: Path) -> None:
        server = _FakeServer(kind="command", spec={"command": _PASS}, state="succeeded")
        async with server.client() as client:
            result = await run_task_check(
                {"task_id": "t1", "outcome": "passed"},
                server_client=client,
                conversation_id="conv_caller",
                os_env_factory=lambda: None,
                workspace=tmp_path,
            )
        assert result.startswith("Error: task_check refused")
        assert server.checks == []


class TestArtifactObservation:
    def test_present_artifact_with_matching_shape_passes(self, tmp_path: Path) -> None:
        target = tmp_path / "docs" / "ARCHITECTURE.md"
        target.parent.mkdir()
        target.write_bytes(b"x" * 2000)
        digest = hashlib.sha256(b"x" * 2000).hexdigest()

        observation = observe_artifact(
            {"path": "docs/ARCHITECTURE.md", "min_size_bytes": 1500, "sha256": digest},
            workspace=tmp_path,
        )

        assert observation.outcome == "passed"
        assert observation.detail["size_bytes"] == 2000
        assert observation.detail["sha256"] == digest
        assert observation.evidence == str(target)

    def test_missing_artifact_fails(self, tmp_path: Path) -> None:
        observation = observe_artifact({"path": "missing.md"}, workspace=tmp_path)
        assert observation.outcome == "failed"
        assert observation.detail["exists"] is False

    def test_too_small_artifact_fails_with_the_measured_size(self, tmp_path: Path) -> None:
        (tmp_path / "small.md").write_text("hi")
        observation = observe_artifact(
            {"path": "small.md", "min_size_bytes": 100}, workspace=tmp_path
        )
        assert observation.outcome == "failed"
        assert observation.detail["reason"] == "size 2 < min_size_bytes 100"

    def test_digest_mismatch_fails(self, tmp_path: Path) -> None:
        (tmp_path / "a.md").write_text("content")
        observation = observe_artifact({"path": "a.md", "sha256": "0" * 64}, workspace=tmp_path)
        assert observation.outcome == "failed"
        assert observation.detail["reason"] == "sha256 mismatch"

    def test_relative_path_without_a_workspace_is_not_evaluated(self) -> None:
        observation = observe_artifact({"path": "a.md"}, workspace=None)
        assert observation.outcome == "not_evaluated"

    async def test_artifact_checks_are_recorded_platform_observed(self, tmp_path: Path) -> None:
        (tmp_path / "out.txt").write_text("done")
        server = _FakeServer(kind="artifact", spec={"path": "out.txt", "min_size_bytes": 1})
        await _check(server, {"outcome": "failed"}, tmp_path)
        check = server.checks[0]
        assert check["provenance"] == "platform_observed"
        assert check["outcome"] == "passed"
        assert check["evidence"] == str(tmp_path / "out.txt")
        assert server.policy_events == []


class TestNonObservableKinds:
    async def test_judge_stays_agent_reported_and_spends_nothing(self, tmp_path: Path) -> None:
        """A judge verdict belongs to another session; the runner cannot observe it."""
        server = _FakeServer(
            kind="judge",
            spec={"question": "ok?", "required_verdict": "APPROVE"},
            max_attempts=3,
        )
        await _check(
            server,
            {"outcome": "failed", "provenance": "platform_observed", "detail": {"v": "REJECT"}},
            tmp_path,
        )
        check = server.checks[0]
        assert check["provenance"] == "agent_reported"
        assert check["outcome"] == "failed"
        assert check["detail"] == {"v": "REJECT"}
        assert server.transitions == []
        assert server.policy_events == []


def test_summary_names_the_first_order_cause() -> None:
    assert AcceptanceObservation("failed", {"reason": "exit 3, expected 0"}).summary == (
        "failed: exit 3, expected 0"
    )
    assert AcceptanceObservation("passed", {"exit_code": 0}).summary == "passed: exit 0"
    assert AcceptanceObservation("not_evaluated").summary == "not_evaluated"
