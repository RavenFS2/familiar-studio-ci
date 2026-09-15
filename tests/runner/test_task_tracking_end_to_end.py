"""The task-tracking tools driven against the real server routes.

The mock-transport tests next door pin what the dispatch branch *sends*.
They cannot catch the failure that actually kills a wiring slice: a URL,
a body shape, or a query parameter that the real FS-TASK-ENTITY-01 routes
do not accept. Here the same handler talks to a real app over an ASGI
transport, backed by a real store and a real migration, so the contract
between the runner and the server is proven rather than assumed.

What this establishes end to end: an agent can declare work with a
checkable definition of done, cannot close it by asserting success, can
record what a check found, can then close it, and can find work an ended
session left open. And it cannot close a human-decided task at all.
"""

from __future__ import annotations

import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.runner.tool_dispatch import _execute_task_tracking_tool
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore

_SESSION = "a" * 32
_OTHER_SESSION = "b" * 32
_RUNNER_TOKEN = "runner-end-to-end-test-secret"
# The runner RUNS a command criterion when it is checked (FS-TASK-VERIFY-01),
# so the criteria here are commands that actually pass or fail on this machine.
_COMMAND_ACCEPTANCE = {
    "kind": "command",
    "spec": {"command": f'"{sys.executable}" -c "raise SystemExit(0)"'},
}
_FAILING_ACCEPTANCE = {
    "kind": "command",
    "spec": {"command": f'"{sys.executable}" -c "raise SystemExit(1)"'},
}


@pytest.fixture()
def task_app(db_uri: str, tmp_path: Path) -> FastAPI:
    """
    :returns: A real app with the task routes mounted.
    """
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    conversation_store = SqlAlchemyConversationStore(db_uri)
    # The acceptance-command policy gate resolves the calling session on the
    # server, so the callers must be real conversations, not bare ids.
    for session_id in (_SESSION, _OTHER_SESSION):
        conversation_store.create_conversation(
            conversation_id=session_id,
            runner_id=token_bound_runner_id(_RUNNER_TOKEN),
        )
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conversation_store,
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        task_store=SqlAlchemyTaskStore(db_uri),
    )


@pytest_asyncio.fixture()
async def runner_client(task_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """
    :returns: The client the runner would hold, bound to the real app.
    """
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=task_app),
        base_url="http://server",
        headers={RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_TOKEN},
    ) as client:
        yield client


async def _call(client: httpx.AsyncClient, tool: str, args: dict, session: str = _SESSION) -> str:
    """Invoke one task-tracking tool the way the runner does.

    :param client: The runner's HTTP client.
    :param tool: Which tool to call.
    :param args: Tool arguments.
    :param session: The calling session's id.
    :returns: The tool's result string.
    """
    return await _execute_task_tracking_tool(
        tool, args, server_client=client, conversation_id=session
    )


@pytest.mark.asyncio
async def test_declaring_without_a_usable_criterion_is_refused(
    runner_client: httpx.AsyncClient,
) -> None:
    """The agent is told what is wrong, in the reason codes."""
    result = await _call(
        runner_client,
        "task_declare",
        {"goal": "Do something", "acceptance": {"kind": "command", "spec": {}}},
    )
    assert result.startswith("Error: task_declare returned 400")
    assert "TRANSITION_ACCEPTANCE_INVALID" in result


@pytest.mark.asyncio
async def test_full_agent_lifecycle_against_the_real_routes(
    runner_client: httpx.AsyncClient,
) -> None:
    """Declare, be refused a bare close, record a check, then close."""
    declared = json.loads(
        await _call(
            runner_client,
            "task_declare",
            {"goal": "Make tests/foo green", "acceptance": _COMMAND_ACCEPTANCE},
        )
    )
    assert declared["state"] == "running"
    assert declared["attempts"] == 1
    assert declared["conversation_id"] == _SESSION
    task_id = declared["id"]

    refused = await _call(
        runner_client,
        "task_close",
        {"task_id": task_id, "state": "succeeded", "reason": "I believe it works"},
    )
    assert "TRANSITION_ACCEPTANCE_NOT_PASSED" in refused

    check = json.loads(
        await _call(
            runner_client,
            "task_check",
            {"task_id": task_id, "outcome": "failed", "detail": {"exit_code": 1}},
        )
    )
    assert check["attempt"] == 1
    # The runner ran the command itself: the record is what IT saw, under
    # the observed tier, and the agent's (wrong) claim is kept beside it.
    assert check["provenance"] == "platform_observed"
    assert check["outcome"] == "passed"
    assert check["detail"]["agent_claimed"] == {"outcome": "failed", "exit_code": 1}

    closed = json.loads(
        await _call(
            runner_client,
            "task_close",
            {"task_id": task_id, "state": "succeeded", "reason": "acceptance command passed"},
        )
    )
    assert closed["state"] == "succeeded"
    assert closed["closed"] is True
    assert closed["terminal_reason"] == "acceptance command passed"


@pytest.mark.asyncio
async def test_an_agent_cannot_close_a_human_decided_task(
    runner_client: httpx.AsyncClient,
) -> None:
    """The provenance rule, proven through the whole stack."""
    declared = json.loads(
        await _call(
            runner_client,
            "task_declare",
            {
                "goal": "Confirm the cut lands on the beat",
                "acceptance": {"kind": "manual", "spec": {"instructions": "Watch it"}},
            },
        )
    )
    assert declared["machine_checkable"] is False
    task_id = declared["id"]

    await _call(runner_client, "task_check", {"task_id": task_id, "outcome": "passed"})
    refused = await _call(
        runner_client,
        "task_close",
        {"task_id": task_id, "state": "succeeded", "reason": "I watched it"},
    )
    assert "TRANSITION_MANUAL_NEEDS_HUMAN" in refused


@pytest.mark.asyncio
async def test_a_failed_check_is_recorded_and_the_task_can_still_close(
    runner_client: httpx.AsyncClient,
) -> None:
    """A failed observation spends one attempt, then the agent may still close."""
    declared = json.loads(
        await _call(
            runner_client,
            "task_declare",
            {"goal": "Fix the flake", "acceptance": _FAILING_ACCEPTANCE, "max_attempts": 2},
        )
    )
    task_id = declared["id"]
    recorded = json.loads(
        await _call(
            runner_client,
            "task_check",
            {"task_id": task_id, "outcome": "passed", "detail": {"exit_code": 0}},
        )
    )
    assert recorded["outcome"] == "failed"
    assert recorded["provenance"] == "platform_observed"
    assert recorded["detail"]["exit_code"] == 1
    # The bounded repair loop, end to end: the store moved the task through
    # the retry edge and a second attempt is now running.
    assert recorded["retry"]["attempt"] == 2
    assert recorded["retry"]["max_attempts"] == 2

    closed = json.loads(
        await _call(
            runner_client,
            "task_close",
            {"task_id": task_id, "state": "failed", "reason": "acceptance command still red"},
        )
    )
    assert closed["state"] == "failed"


@pytest.mark.asyncio
async def test_open_scope_finds_work_another_session_left_behind(
    runner_client: httpx.AsyncClient,
) -> None:
    """The move after a restart: the session ended, the work did not."""
    left_open = json.loads(
        await _call(
            runner_client,
            "task_declare",
            {"goal": "Half-finished migration", "acceptance": _COMMAND_ACCEPTANCE},
            session=_OTHER_SESSION,
        )
    )

    mine = json.loads(await _call(runner_client, "task_list", {}))
    assert [task["id"] for task in mine["data"]] == []

    open_work = json.loads(await _call(runner_client, "task_list", {"scope": "open"}))
    assert left_open["id"] in [task["id"] for task in open_work["data"]]

    # A new session can carry on with it: the task is not owned by the
    # session that started it.
    check = json.loads(
        await _call(
            runner_client,
            "task_check",
            {"task_id": left_open["id"], "outcome": "passed"},
        )
    )
    assert check["task_id"] == left_open["id"]


@pytest.mark.asyncio
async def test_session_scope_lists_only_this_sessions_work(
    runner_client: httpx.AsyncClient,
) -> None:
    """Default listing answers "what am I doing", not "what exists"."""
    mine = json.loads(
        await _call(
            runner_client,
            "task_declare",
            {"goal": "Mine", "acceptance": _COMMAND_ACCEPTANCE},
        )
    )
    await _call(
        runner_client,
        "task_declare",
        {"goal": "Theirs", "acceptance": _COMMAND_ACCEPTANCE},
        session=_OTHER_SESSION,
    )

    listed = json.loads(await _call(runner_client, "task_list", {}))
    assert [task["id"] for task in listed["data"]] == [mine["id"]]


def test_close_reason_limit_is_stated_in_the_schema() -> None:
    """The reason cap must be visible before the call, not only after it fails.

    ``task_close`` refuses a reason longer than 1024 characters, and the
    validator's message ends with "is too long" after echoing the whole
    rejected value — so an orchestrator writing a full round summary loses the
    turn and has to guess what went wrong (twice in one morning, 2026-09-07).
    The schema now names the limit and where the long narrative belongs.
    """
    from omnigent.tools.builtins.task_tracking import TaskCloseTool

    schema = TaskCloseTool().get_schema()
    reason = schema["function"]["parameters"]["properties"]["reason"]

    assert reason["maxLength"] == 1024
    assert "1024" in reason["description"]
    assert "artifact" in reason["description"].lower()
