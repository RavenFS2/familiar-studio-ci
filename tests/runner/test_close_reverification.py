"""A success is re-read at the moment it is recorded (remediation item 18).

On the live store 19 of 94 successes rested on a platform observation.
Part of that gap is by design (``judge``/``manual`` cannot be observed),
and part of it was simply that the passing check and the close are two
calls: between them the artifact a success rests on can change, and
nothing looked again.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.runner.close_reverification import (
    CloseRefused,
    refusal_response,
    reverify_before_close,
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class _Server:
    def __init__(self, task: dict[str, Any], checks: list[dict[str, Any]]) -> None:
        self.task = task
        self.checks = checks
        self.recorded: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/v1/tasks/t1":
            return httpx.Response(200, json=self.task)
        if request.method == "GET" and path == "/v1/tasks/t1/acceptance-checks":
            return httpx.Response(200, json={"object": "list", "data": self.checks})
        if request.method == "POST" and path == "/v1/tasks/t1/acceptance-checks":
            body = json.loads(request.content)
            self.recorded.append(body)
            return httpx.Response(200, json={"id": "c99", **body})
        raise AssertionError(f"unexpected {request.method} {path}")

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(self.handler), base_url="http://server"
        )


def _artifact_task(path: str = "report.md") -> dict[str, Any]:
    return {
        "id": "t1",
        "state": "running",
        "attempts": 1,
        "acceptance": {"kind": "artifact", "spec": {"path": path}},
    }


def _passing_check(path: str, digest: str) -> dict[str, Any]:
    return {
        "id": "c1",
        "attempt": 1,
        "outcome": "passed",
        "provenance": "platform_observed",
        "detail": {"path": path, "sha256": digest, "size_bytes": 5, "exists": True},
    }


async def _reverify(server: _Server, workspace: Path | None, state: str = "succeeded"):
    async with server.client() as client:
        return await reverify_before_close(
            "t1", {"state": state}, server_client=client, workspace=workspace
        )


async def test_an_unchanged_artifact_adds_a_second_platform_observation(tmp_path: Path) -> None:
    (tmp_path / "report.md").write_text("hello", encoding="utf-8")
    server = _Server(_artifact_task(), [_passing_check("report.md", _sha("hello"))])

    recorded = await _reverify(server, tmp_path)

    assert recorded is not None
    assert server.recorded[0]["outcome"] == "passed"
    assert server.recorded[0]["provenance"] == "platform_observed"
    assert server.recorded[0]["detail"]["reverification_of_check"] == "c1"
    assert server.recorded[0]["detail"]["files"][0]["sha256"] == _sha("hello")


async def test_an_artifact_edited_after_the_check_refuses_the_close(tmp_path: Path) -> None:
    """The work may be fine, but this success is no longer the one checked."""
    (tmp_path / "report.md").write_text("hello", encoding="utf-8")
    server = _Server(_artifact_task(), [_passing_check("report.md", _sha("hello"))])
    (tmp_path / "report.md").write_text("rewritten after the check", encoding="utf-8")

    with pytest.raises(CloseRefused) as raised:
        await _reverify(server, tmp_path)

    assert "changed after the passing check" in raised.value.detail["reason"]
    assert server.recorded[0]["outcome"] == "failed", "the disagreement is on the record"
    rendered = json.loads(refusal_response("t1", raised.value))
    assert rendered["error"] == "closing_evidence_changed"
    assert "still open" in rendered["message"]


async def test_a_deleted_artifact_refuses_the_close(tmp_path: Path) -> None:
    server = _Server(_artifact_task(), [_passing_check("report.md", _sha("hello"))])
    with pytest.raises(CloseRefused) as raised:
        await _reverify(server, tmp_path)
    assert "no longer exists" in raised.value.detail["reason"]


async def test_a_commands_bound_artifacts_are_re_read(tmp_path: Path) -> None:
    (tmp_path / "dist.js").write_text("built", encoding="utf-8")
    task = {
        "id": "t1",
        "state": "running",
        "attempts": 1,
        "acceptance": {"kind": "command", "spec": {"command": "npm run build"}},
    }
    check = {
        "id": "c1",
        "attempt": 1,
        "outcome": "passed",
        "provenance": "platform_observed",
        "detail": {
            "command": "npm run build",
            "exit_code": 0,
            "artifacts": [{"path": "dist.js", "sha256": _sha("built"), "size_bytes": 5}],
        },
    }
    server = _Server(task, [check])

    recorded = await _reverify(server, tmp_path)

    assert recorded is not None and server.recorded[0]["outcome"] == "passed"
    assert server.recorded[0]["detail"]["reverified"] == 1


async def test_the_command_itself_is_never_re_run(tmp_path: Path) -> None:
    """Re-running a deploy or a migration to confirm it once passed would be
    worse than the doubt; only the deliverables it bound are re-read."""
    task = {
        "id": "t1",
        "state": "running",
        "attempts": 1,
        "acceptance": {"kind": "command", "spec": {"command": "bash deploy.sh"}},
    }
    check = {
        "id": "c1",
        "attempt": 1,
        "outcome": "passed",
        "provenance": "platform_observed",
        "detail": {"command": "bash deploy.sh", "exit_code": 0},
    }
    server = _Server(task, [check])
    assert await _reverify(server, tmp_path) is None
    assert server.recorded == []


@pytest.mark.parametrize("kind,spec", [("manual", {"instructions": "x"}), ("judge", {"q": "y"})])
async def test_unobservable_kinds_are_left_exactly_as_they_were(
    tmp_path: Path, kind: str, spec: dict
) -> None:
    task = {
        "id": "t1",
        "state": "running",
        "attempts": 1,
        "acceptance": {"kind": kind, "spec": spec},
    }
    check = {"id": "c1", "attempt": 1, "outcome": "passed", "provenance": "agent_reported"}
    server = _Server(task, [check])
    assert await _reverify(server, tmp_path) is None


@pytest.mark.parametrize("state", ["failed", "abandoned"])
async def test_only_a_claimed_success_is_re_read(tmp_path: Path, state: str) -> None:
    (tmp_path / "report.md").write_text("hello", encoding="utf-8")
    server = _Server(_artifact_task(), [_passing_check("report.md", _sha("hello"))])
    assert await _reverify(server, tmp_path, state=state) is None


async def test_no_workspace_means_no_re_read(tmp_path: Path) -> None:
    server = _Server(_artifact_task(), [_passing_check("report.md", _sha("hello"))])
    assert await _reverify(server, None) is None


async def test_a_check_from_an_earlier_attempt_is_not_used(tmp_path: Path) -> None:
    (tmp_path / "report.md").write_text("hello", encoding="utf-8")
    task = _artifact_task()
    task["attempts"] = 2
    stale = _passing_check("report.md", _sha("something else"))
    server = _Server(task, [stale])
    assert await _reverify(server, tmp_path) is None, "attempt 1's check cannot close attempt 2"


async def test_an_unreadable_store_lets_the_close_proceed(tmp_path: Path) -> None:
    class _Broken(_Server):
        def handler(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, json={})

    server = _Broken(_artifact_task(), [])
    assert await _reverify(server, tmp_path) is None


def test_the_dispatch_path_delegates_the_whole_close() -> None:
    """Wiring guard: the runner's dispatch table calls this module, and the
    re-read happens before the closing transition — a refused close must
    leave the task open."""
    import inspect

    from omnigent.runner import close_reverification, tool_dispatch

    branch = (
        inspect.getsource(tool_dispatch)
        .split('if tool_name == "task_close":', 1)[1]
        .split("# task_list", 1)[0]
    )
    assert "close_task" in branch

    body = inspect.getsource(close_reverification.close_task)
    assert body.index("reverify_before_close") < body.index("/transitions")


async def test_a_refused_close_never_reaches_the_transition(tmp_path: Path) -> None:
    from omnigent.runner.close_reverification import close_task

    server = _Server(_artifact_task(), [_passing_check("report.md", _sha("hello"))])
    async with server.client() as client:
        raw = await close_task(
            {"task_id": "t1", "state": "succeeded", "reason": "done"},
            server_client=client,
            workspace=tmp_path,
        )
    assert json.loads(raw)["error"] == "closing_evidence_changed"
