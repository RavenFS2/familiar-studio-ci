"""Runner dispatch wiring for the task-tracking builtins (FS-TASK-TOOLS-02).

A builtin advertised through ToolManager schemas is dead at runtime unless
it also has a dispatch-table entry, an execute branch, and — for native
harnesses, whose only tool surface is the relay — a relay-set entry. These
tests pin all three surfaces plus what each handler actually sends to the
FS-TASK-ENTITY-01 routes.

The load-bearing one is
:meth:`TestTaskCheckExecutor.test_agent_cannot_choose_its_own_provenance_tier`:
the provenance tier is stamped by the dispatch branch, never taken from the
arguments, so an agent cannot certify its own report as platform-observed or
human-attested.
"""

from __future__ import annotations

import json

import httpx
import pytest

from omnigent.runner.tool_dispatch import (
    _ALL_LOCAL_TOOLS,
    _NATIVE_RELAY_BUILTIN_TOOLS,
    _TASK_TRACKING_TOOLS,
    _execute_task_tracking_tool,
    should_dispatch_locally,
)

_TOOLS = ("task_declare", "task_check", "task_close", "task_list")
_ACCEPTANCE = {"kind": "command", "spec": {"command": "pytest -q tests/foo"}}


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://server")


class TestDispatchSurfaces:
    @pytest.mark.parametrize("tool", _TOOLS)
    def test_tool_in_local_dispatch_table(self, tool: str) -> None:
        """
        :param tool: The builtin name under test.
        """
        assert tool in _ALL_LOCAL_TOOLS
        assert should_dispatch_locally(tool)

    @pytest.mark.parametrize("tool", _TOOLS)
    def test_tool_in_native_relay_set(self, tool: str) -> None:
        """Native sessions see only the relay, and they are the real target.

        :param tool: The builtin name under test.
        """
        assert tool in _NATIVE_RELAY_BUILTIN_TOOLS

    def test_the_frozenset_is_exactly_the_four_tools(self) -> None:
        """A name in the set with no schema (or the reverse) is dead wiring."""
        assert set(_TOOLS) == _TASK_TRACKING_TOOLS

    @pytest.mark.parametrize("tool", _TOOLS)
    async def test_without_a_server_the_tool_refuses_instead_of_pretending(
        self, tool: str
    ) -> None:
        """
        :param tool: The builtin name under test.
        """
        result = await _execute_task_tracking_tool(
            tool, {}, server_client=None, conversation_id="conv_1"
        )
        assert result == f"Error: {tool} requires server access and a session id"


class TestTaskDeclareExecutor:
    async def test_declares_against_the_caller_session_and_starts_an_attempt(self) -> None:
        """Declaring binds the task to the caller and consumes one attempt."""
        seen: list[tuple[str, dict]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            seen.append((str(request.url), body))
            if request.url.path == "/v1/tasks":
                return httpx.Response(200, json={"id": "t1", "state": "ready", "attempts": 0})
            return httpx.Response(200, json={"id": "t1", "state": "running", "attempts": 1})

        async with _client(handler) as client:
            result = await _execute_task_tracking_tool(
                "task_declare",
                {"goal": "Make tests/foo green", "acceptance": _ACCEPTANCE, "max_attempts": 2},
                server_client=client,
                conversation_id="conv_caller",
            )

        create_url, create_body = seen[0]
        assert create_url == "http://server/v1/tasks"
        assert create_body["conversation_id"] == "conv_caller"
        assert create_body["start"] is True
        assert create_body["acceptance"] == _ACCEPTANCE
        assert create_body["max_attempts"] == 2

        start_url, start_body = seen[1]
        assert start_url == "http://server/v1/tasks/t1/transitions"
        assert start_body == {"target_state": "running"}
        assert json.loads(result)["state"] == "running"

    async def test_a_refused_declaration_returns_the_reason_codes(self) -> None:
        """An unusable acceptance criterion must reach the agent, not vanish."""

        def handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": "invalid_input",
                        "message": "Reason codes: TRANSITION_ACCEPTANCE_INVALID",
                    }
                },
            )

        async with _client(handler) as client:
            result = await _execute_task_tracking_tool(
                "task_declare",
                {"goal": "Do something", "acceptance": {"kind": "command", "spec": {}}},
                server_client=client,
                conversation_id="conv_caller",
            )
        assert result.startswith("Error: task_declare returned 400")
        assert "TRANSITION_ACCEPTANCE_INVALID" in result

    async def test_a_task_that_could_not_start_is_still_reported(self) -> None:
        """A declared-but-unstarted task must not be silently discarded."""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/tasks":
                return httpx.Response(200, json={"id": "t9", "state": "ready"})
            return httpx.Response(400, text="attempt budget spent")

        async with _client(handler) as client:
            result = await _execute_task_tracking_tool(
                "task_declare",
                {"goal": "Something", "acceptance": _ACCEPTANCE},
                server_client=client,
                conversation_id="conv_caller",
            )
        payload = json.loads(result)
        assert payload["task"]["id"] == "t9"
        assert "declared but not started" in payload["warning"]


class TestTaskCheckExecutor:
    async def test_agent_cannot_choose_its_own_provenance_tier(self) -> None:
        """The tier is stamped by dispatch; an argument for it is ignored.

        A ``judge`` criterion is the kind the runner cannot observe itself, so
        the agent's report is what gets recorded — under the tier the runner
        stamps, never the one the agent asked for. (A ``command`` or
        ``artifact`` criterion is observed by the runner and stamped
        ``platform_observed``; see ``test_acceptance_execution``.)
        """
        seen: dict[str, object] = {}
        task = {
            "id": "t1",
            "state": "running",
            "attempts": 1,
            "max_attempts": 1,
            "acceptance": {
                "kind": "judge",
                "spec": {"question": "Is it done?", "required_verdict": "APPROVE"},
            },
        }

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(200, json=task)
            seen["url"] = str(request.url)
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json={"id": "c1", "provenance": "agent_reported"})

        async with _client(handler) as client:
            await _execute_task_tracking_tool(
                "task_check",
                {
                    "task_id": "t1",
                    "outcome": "passed",
                    "provenance": "human_attested",
                    "detail": {"verdict": "APPROVE"},
                    "evidence": "artifacts/review.md",
                },
                server_client=client,
                conversation_id="conv_caller",
            )

        assert seen["url"] == "http://server/v1/tasks/t1/acceptance-checks"
        body = seen["body"]
        assert isinstance(body, dict)
        assert body["provenance"] == "agent_reported"
        assert body["outcome"] == "passed"
        assert body["detail"] == {"verdict": "APPROVE"}
        assert body["evidence"] == "artifacts/review.md"

    async def test_missing_task_id_refuses_before_any_request(self) -> None:
        """A check with no task is a caller bug, not a server round trip."""

        def handler(request: httpx.Request) -> httpx.Response:
            del request
            raise AssertionError("no request should be made")

        async with _client(handler) as client:
            result = await _execute_task_tracking_tool(
                "task_check",
                {"outcome": "passed"},
                server_client=client,
                conversation_id="conv_caller",
            )
        assert result == "Error: task_check requires task_id"


class TestTaskCloseExecutor:
    async def test_close_sends_the_verdict_and_its_reason(self) -> None:
        """Both halves of a verdict travel together."""
        seen: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json={"id": "t1", "state": "failed", "closed": True})

        async with _client(handler) as client:
            result = await _execute_task_tracking_tool(
                "task_close",
                {"task_id": "t1", "state": "failed", "reason": "acceptance never passed"},
                server_client=client,
                conversation_id="conv_caller",
            )

        assert seen["url"] == "http://server/v1/tasks/t1/transitions"
        assert seen["body"] == {
            "target_state": "failed",
            "terminal_reason": "acceptance never passed",
        }
        assert json.loads(result)["closed"] is True

    async def test_a_refused_close_reaches_the_agent(self) -> None:
        """Closing unverified work must fail loudly at the tool boundary."""

        def handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(400, text="Reason codes: TRANSITION_ACCEPTANCE_NOT_PASSED")

        async with _client(handler) as client:
            result = await _execute_task_tracking_tool(
                "task_close",
                {"task_id": "t1", "state": "succeeded", "reason": "trust me"},
                server_client=client,
                conversation_id="conv_caller",
            )
        assert "TRANSITION_ACCEPTANCE_NOT_PASSED" in result


class TestTaskListExecutor:
    async def test_session_scope_is_the_default(self) -> None:
        """ "My tasks" means this session's, unless asked otherwise."""
        seen: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            return httpx.Response(200, json={"object": "list", "data": []})

        async with _client(handler) as client:
            await _execute_task_tracking_tool(
                "task_list", {}, server_client=client, conversation_id="conv_caller"
            )

        url = str(seen["url"])
        assert "conversation_id=conv_caller" in url
        assert "limit=20" in url

    async def test_open_scope_crosses_sessions_and_asks_for_open_states(self) -> None:
        """The move after a restart: find work the ended session left behind."""
        seen: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            return httpx.Response(200, json={"object": "list", "data": []})

        async with _client(handler) as client:
            await _execute_task_tracking_tool(
                "task_list",
                {"scope": "open", "limit": 5},
                server_client=client,
                conversation_id="conv_caller",
            )

        url = str(seen["url"])
        assert "conversation_id" not in url
        for state in ("draft", "ready", "running"):
            assert f"state={state}" in url
        assert "limit=5" in url

    async def test_explicit_states_win_over_the_scope_default(self) -> None:
        """An agent asking for closed work must not be silently narrowed."""
        seen: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            return httpx.Response(200, json={"object": "list", "data": []})

        async with _client(handler) as client:
            await _execute_task_tracking_tool(
                "task_list",
                {"scope": "open", "state": ["succeeded"]},
                server_client=client,
                conversation_id="conv_caller",
            )

        url = str(seen["url"])
        assert "state=succeeded" in url
        assert "state=running" not in url
