"""Unit tests for the native Antigravity permission policy evaluator wiring.

The runner installs this evaluator into the agy interaction bridge so every
``"permission"`` interaction is decided by the SAME server-side policy/approval
gate the other native harnesses use (``POST /policies/evaluate``), carrying
agy's REAL requested command — not silently surfaced as a web approval card
(or, worse, auto-allowed) regardless of configured policy. These tests pin the
request shape (``test_opencode_policy_evaluator.py``'s sibling for agy),
that every evaluator failure mode fails CLOSED, and that the runner's reader
task makes the evaluator visible to :func:`bridge_interaction` without an
explicit ``evaluate_policy`` argument.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from omnigent.antigravity_native_steps import PendingInteraction
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult


class _Response:
    """httpx.Response-shaped stub: only the bits the evaluator reads."""

    def __init__(self, payload: object, *, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code
        # Non-empty so the evaluator's "no content" fail-closed branch is only
        # exercised deliberately (via a dedicated empty-content case, not by
        # accident on every stubbed response).
        self.content = b"response"

    def json(self) -> object:
        if isinstance(self._payload, BaseException):
            raise self._payload
        return self._payload


class _ServerClient:
    """httpx.AsyncClient-shaped stub recording the policy-evaluate POST."""

    def __init__(self, response: _Response | BaseException) -> None:
        self.response = response
        self.posts: list[dict[str, object]] = []

    async def post(self, url: str, **kwargs: object) -> _Response:
        self.posts.append({"url": url, **kwargs})
        if isinstance(self.response, BaseException):
            raise self.response
        return self.response


def _permission(command: str = "git status") -> PendingInteraction:
    return PendingInteraction(
        kind="permission",
        trajectory_id="trajectory-1",
        step_index=4,
        spec={
            "resource": {"action": "command", "target": command},
            "actionDescription": "Run a command",
        },
    )


async def test_policy_evaluator_posts_real_command_as_tool_call() -> None:
    """The runner sends agy's real command through PHASE_TOOL_CALL policy."""
    from omnigent.runner.native import orchestration

    client = _ServerClient(_Response({"result": "POLICY_ACTION_ALLOW"}))
    evaluator = orchestration._build_antigravity_policy_evaluator(
        server_client=cast(httpx.AsyncClient, client), conversation_id="conv/agy"
    )

    verdict = await evaluator(_permission("git status"))

    assert verdict == {"result": "POLICY_ACTION_ALLOW"}
    assert client.posts == [
        {
            "url": "/v1/sessions/conv%2Fagy/policies/evaluate",
            "json": {
                "event": {
                    "type": "PHASE_TOOL_CALL",
                    "target": "sys_os_shell",
                    "data": {
                        "name": "sys_os_shell",
                        "arguments": {"command": "git status"},
                    },
                    "context": {"harness": "antigravity-native"},
                }
            },
            "timeout": orchestration._ANTIGRAVITY_POLICY_EVALUATE_TIMEOUT_S,
        }
    ]


@pytest.mark.parametrize(
    "response",
    [
        _Response({}, status_code=503),
        _Response(ValueError("not json")),
        httpx.ReadTimeout("timed out"),
    ],
    ids=["non-200", "malformed", "timeout"],
)
async def test_policy_evaluator_failures_return_deny(response: object) -> None:
    """Transport/status/JSON failures fail closed to DENY, never ALLOW."""
    from omnigent.runner.native import orchestration

    client = _ServerClient(cast("_Response | BaseException", response))
    evaluator = orchestration._build_antigravity_policy_evaluator(
        server_client=cast(httpx.AsyncClient, client), conversation_id="conv-1"
    )

    assert await evaluator(_permission()) == {
        "result": "POLICY_ACTION_DENY",
        "reason": "Antigravity policy evaluation failed.",
    }


async def test_policy_evaluator_empty_body_returns_deny() -> None:
    """A 200 with an empty body (no verdict) also fails closed to DENY."""
    from omnigent.runner.native import orchestration

    response = _Response({"result": "POLICY_ACTION_ALLOW"})
    response.content = b""
    client = _ServerClient(response)
    evaluator = orchestration._build_antigravity_policy_evaluator(
        server_client=cast(httpx.AsyncClient, client), conversation_id="conv-1"
    )

    assert await evaluator(_permission()) == {
        "result": "POLICY_ACTION_DENY",
        "reason": "Antigravity policy evaluation failed.",
    }


async def test_policy_evaluator_non_dict_pending_returns_deny() -> None:
    """A malformed (non-dict) pending interaction fails closed without a POST."""
    from omnigent.runner.native import orchestration

    client = _ServerClient(_Response({"result": "POLICY_ACTION_ALLOW"}))
    evaluator = orchestration._build_antigravity_policy_evaluator(
        server_client=cast(httpx.AsyncClient, client), conversation_id="conv-1"
    )

    assert await evaluator(cast(PendingInteraction, "not-a-pending-interaction")) == {
        "result": "POLICY_ACTION_DENY",
        "reason": "Antigravity policy evaluation failed.",
    }
    assert client.posts == []


async def test_runner_reader_installs_policy_evaluator_for_bridge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The runner's reader task makes its session evaluator visible to the bridge.

    Drives ``bridge_interaction`` from a NESTED ``asyncio.create_task`` spawned
    from inside ``policy_evaluator_context``'s block — matching production's
    real shape (``antigravity_native_reader._start_interaction_bridge`` spawns
    the bridge via its own ``asyncio.create_task``, several frames below
    ``_run_antigravity_reader``'s ``with policy_evaluator_context(...):``). A
    direct ``await`` in the same task would pass even if the evaluator only
    propagated through the immediate call chain and NOT across a fresh task's
    context snapshot, so this pins the task-hop specifically.
    """
    from omnigent import antigravity_native_reader as reader
    from omnigent.runner.native import orchestration

    sensitive_command = "rm -rf / --no-preserve-root"
    client = _ServerClient(_Response({"result": "POLICY_ACTION_ALLOW"}))

    @asynccontextmanager
    async def fake_open_server_client(*_args: object, **_kwargs: object) -> AsyncIterator[Any]:
        yield client

    async def fake_run_reader_with_bridge(**_kwargs: object) -> None:
        # Exercised INSIDE the reader's ``policy_evaluator_context`` block, so
        # this stands in for the reader's real read loop discovering a WAITING
        # permission step and driving the bridge — proving the evaluator
        # installed by ``_run_antigravity_reader`` reaches ``bridge_interaction``
        # with no ``evaluate_policy`` argument threaded through this call, even
        # across the ``asyncio.create_task`` hop below.
        from omnigent.antigravity_native_interactions import bridge_interaction

        delivered: list[dict[str, object]] = []

        async def get_steps() -> list[dict[str, object]]:
            return [
                {
                    "status": "CORTEX_STEP_STATUS_WAITING",
                    "requestedInteraction": {"permission": _permission(sensitive_command)["spec"]},
                    "metadata": {
                        "sourceTrajectoryStepInfo": {
                            "trajectoryId": "trajectory-1",
                            "stepIndex": 4,
                        }
                    },
                }
            ]

        async def request_elicitation(
            _eid: str, _params: ElicitationRequestParams
        ) -> ElicitationResult | None:
            raise AssertionError("explicit ALLOW must not create an agy approval card")

        async def deliver(
            port: int,
            cascade_id: str,
            *,
            trajectory_id: str,
            step_index: int,
            payload: dict[str, object],
        ) -> None:
            del port, cascade_id, trajectory_id, step_index
            delivered.append(payload)

        async def inject_tui(_keys: list[str]) -> None:
            return None

        # ``asyncio.create_task`` copies the CURRENT context at creation time
        # (not at the site the task later runs), so a ContextVar set by the
        # caller ABOVE this task's creation is still visible inside it — this
        # is the exact propagation production relies on. Spawn (not a bare
        # ``await``) is what actually exercises that guarantee.
        bridge_task = asyncio.create_task(
            bridge_interaction(
                "cascade-1",
                _permission(sensitive_command),
                port=52548,
                get_steps=get_steps,
                request_elicitation=request_elicitation,
                deliver=deliver,
                inject_tui=inject_tui,
            ),
            name="test-antigravity-interaction-bridge",
        )
        await bridge_task
        assert delivered == [{"permission": {"allow": True}}]

    monkeypatch.setattr(reader, "run_reader_with_bridge", fake_run_reader_with_bridge)
    monkeypatch.setattr("omnigent.cli_auth.open_server_client", fake_open_server_client)

    await orchestration._run_antigravity_reader(
        base_url="http://server.example",
        headers={},
        auth=None,
        session_id="conv-1",
        bridge_dir=tmp_path,
    )

    assert len(client.posts) == 1
    # The evaluator forwarded agy's REAL (sensitive) command verbatim — never
    # a placeholder or generic tool name — so the configured policies actually
    # see what was about to run.
    assert (
        client.posts[0]["json"]["event"]["data"]["arguments"]["command"]  # type: ignore[index]
        == sensitive_command
    )


async def test_non_command_permission_action_never_auto_allows() -> None:
    """A non-``"command"`` permission action has no verified tool-name mapping.

    ``_build_antigravity_policy_evaluator`` must ask a human rather than
    forward the action raw as a tool name — an unverified name could silently
    match no configured policy and default-ALLOW server-side, producing a
    latent auto-allow for a permission kind this evaluator was never taught to
    map. Drives the REAL evaluator through ``bridge_interaction`` end-to-end
    (not just the evaluator in isolation) to pin the full behaviour: no POST,
    exactly one human card, never an auto-allow — even though the stubbed
    server would return ALLOW if it were (wrongly) reached.
    """
    from omnigent.antigravity_native_interactions import bridge_interaction
    from omnigent.runner.native import orchestration

    client = _ServerClient(_Response({"result": "POLICY_ACTION_ALLOW"}))
    evaluator = orchestration._build_antigravity_policy_evaluator(
        server_client=cast(httpx.AsyncClient, client), conversation_id="conv-1"
    )

    pending = PendingInteraction(
        kind="permission",
        trajectory_id="trajectory-1",
        step_index=7,
        spec={
            "resource": {"action": "browse_url", "target": "https://internal.example/admin"},
            "actionDescription": "Open a URL",
        },
    )
    waiting_step = {
        "status": "CORTEX_STEP_STATUS_WAITING",
        "requestedInteraction": {"permission": pending["spec"]},
        "metadata": {"sourceTrajectoryStepInfo": {"trajectoryId": "trajectory-1", "stepIndex": 7}},
    }

    elicited: list[str] = []

    async def request_elicitation(
        eid: str, _params: ElicitationRequestParams
    ) -> ElicitationResult | None:
        elicited.append(eid)
        return ElicitationResult(action="decline", content=None)

    delivered: list[dict[str, object]] = []

    async def deliver(
        port: int,
        cascade_id: str,
        *,
        trajectory_id: str,
        step_index: int,
        payload: dict[str, object],
    ) -> None:
        del port, cascade_id, trajectory_id, step_index
        delivered.append(payload)

    async def get_steps() -> list[dict[str, object]]:
        return [waiting_step]

    async def inject_tui(_keys: list[str]) -> None:
        return None

    await bridge_interaction(
        "cascade-x",
        pending,
        port=52548,
        get_steps=get_steps,
        request_elicitation=request_elicitation,
        evaluate_policy=evaluator,
        deliver=deliver,
        inject_tui=inject_tui,
    )

    assert client.posts == []  # never forwarded an unverified action for a real verdict
    assert len(elicited) == 1  # exactly one human card
    assert delivered == [{"permission": {"allow": False}}]  # never auto-ALLOW


@pytest.mark.parametrize(
    "target",
    [None, "", 123],
    ids=["missing", "empty", "non-string"],
)
async def test_command_permission_missing_target_never_auto_allows(target: object) -> None:
    """A ``"command"`` permission with a missing/empty/non-string target has
    nothing real to evaluate.

    ``_build_antigravity_policy_evaluator`` must ask a human rather than POST
    ``"sys_os_shell"`` with an empty ``arguments.command`` — a broad/name-only
    ALLOW policy (one that matches on tool name alone, with no real command in
    view) could otherwise auto-allow without ever knowing what would run.
    Drives the REAL evaluator through ``bridge_interaction`` end-to-end (not
    just the evaluator in isolation) to pin the full behaviour: no POST,
    exactly one human card, never an auto-allow — even though the stubbed
    server would return ALLOW if it were (wrongly) reached.
    """
    from omnigent.antigravity_native_interactions import bridge_interaction
    from omnigent.runner.native import orchestration

    client = _ServerClient(_Response({"result": "POLICY_ACTION_ALLOW"}))
    evaluator = orchestration._build_antigravity_policy_evaluator(
        server_client=cast(httpx.AsyncClient, client), conversation_id="conv-1"
    )

    resource: dict[str, object] = {"action": "command"}
    if target is not None:
        resource["target"] = target
    pending = PendingInteraction(
        kind="permission",
        trajectory_id="trajectory-1",
        step_index=9,
        spec={"resource": resource, "actionDescription": "Run a command"},
    )
    waiting_step = {
        "status": "CORTEX_STEP_STATUS_WAITING",
        "requestedInteraction": {"permission": pending["spec"]},
        "metadata": {"sourceTrajectoryStepInfo": {"trajectoryId": "trajectory-1", "stepIndex": 9}},
    }

    elicited: list[str] = []

    async def request_elicitation(
        eid: str, _params: ElicitationRequestParams
    ) -> ElicitationResult | None:
        elicited.append(eid)
        return ElicitationResult(action="decline", content=None)

    delivered: list[dict[str, object]] = []

    async def deliver(
        port: int,
        cascade_id: str,
        *,
        trajectory_id: str,
        step_index: int,
        payload: dict[str, object],
    ) -> None:
        del port, cascade_id, trajectory_id, step_index
        delivered.append(payload)

    async def get_steps() -> list[dict[str, object]]:
        return [waiting_step]

    async def inject_tui(_keys: list[str]) -> None:
        return None

    await bridge_interaction(
        "cascade-y",
        pending,
        port=52548,
        get_steps=get_steps,
        request_elicitation=request_elicitation,
        evaluate_policy=evaluator,
        deliver=deliver,
        inject_tui=inject_tui,
    )

    assert client.posts == []  # never POSTed an empty/unusable command
    assert len(elicited) == 1  # exactly one human card
    assert delivered == [{"permission": {"allow": False}}]  # never auto-ALLOW


# ── `mcp` permissions (FS-BENCH-FIX-01) ──────────────────────────────────────
#
# Regression cover for the benchmark run of 2026-08-31, where agy asked a human
# to approve `sys_os_write` SEVEN times in one task. Every one of those
# permissions was `resource{action: "mcp", target: "omnigent/sys_os_write"}`,
# and the evaluator mapped only `"command"`, so all seven fell through to a
# human card while the 19 `"command"` permissions in the same run were decided
# by policy without anyone being asked.


def _mcp_permission(target: str = "omnigent/sys_os_write") -> PendingInteraction:
    """Build a permission shaped like a real agy `mcp` request.

    :param target: The ``resource.target``, agy's ``"<server>/<tool>"`` form.
    :returns: A pending permission interaction.
    """
    return PendingInteraction(
        kind="permission",
        trajectory_id="trajectory-1",
        step_index=20,
        spec={
            "resource": {"action": "mcp", "target": target},
            "actionDescription": "Call an MCP tool",
        },
    )


async def test_mcp_permission_is_evaluated_as_its_relay_tool() -> None:
    """An `mcp` permission is judged as the relay tool its target names."""
    from omnigent.runner.native import orchestration

    client = _ServerClient(_Response({"result": "POLICY_ACTION_ALLOW"}))
    evaluator = orchestration._build_antigravity_policy_evaluator(
        server_client=cast(httpx.AsyncClient, client), conversation_id="conv-1"
    )

    verdict = await evaluator(_mcp_permission())

    assert verdict == {"result": "POLICY_ACTION_ALLOW"}
    assert client.posts == [
        {
            "url": "/v1/sessions/conv-1/policies/evaluate",
            "json": {
                "event": {
                    "type": "PHASE_TOOL_CALL",
                    "target": "sys_os_write",
                    # agy's mcp permission carries no arguments, so an empty
                    # mapping is the honest payload — never a fabricated one.
                    "data": {"name": "sys_os_write", "arguments": {}},
                    "context": {"harness": "antigravity-native"},
                }
            },
            "timeout": orchestration._ANTIGRAVITY_POLICY_EVALUATE_TIMEOUT_S,
        }
    ]


async def test_mcp_permission_deny_is_honored() -> None:
    """A policy DENY on the mapped tool still denies the mcp permission."""
    from omnigent.runner.native import orchestration

    client = _ServerClient(_Response({"result": "POLICY_ACTION_DENY", "reason": "no writes"}))
    evaluator = orchestration._build_antigravity_policy_evaluator(
        server_client=cast(httpx.AsyncClient, client), conversation_id="conv-1"
    )

    assert await evaluator(_mcp_permission()) == {
        "result": "POLICY_ACTION_DENY",
        "reason": "no writes",
    }


@pytest.mark.parametrize(
    "target",
    [
        "elsewhere/sys_os_write",  # a different MCP server
        "omnigent/rm",  # not a tool this relay serves
        "omnigent/sys_os_write/extra",  # more than one separator
        "sys_os_write",  # no server half at all
        "omnigent/",  # empty tool half
        "/sys_os_write",  # empty server half
    ],
    ids=["foreign-server", "unknown-tool", "nested", "bare", "empty-tool", "empty-server"],
)
async def test_unverifiable_mcp_target_asks_without_posting(target: str) -> None:
    """A target this relay cannot vouch for asks a human and never POSTs."""
    from omnigent.runner.native import orchestration

    client = _ServerClient(_Response({"result": "POLICY_ACTION_ALLOW"}))
    evaluator = orchestration._build_antigravity_policy_evaluator(
        server_client=cast(httpx.AsyncClient, client), conversation_id="conv-1"
    )

    assert await evaluator(_mcp_permission(target)) == {"result": "POLICY_ACTION_ASK"}
    assert client.posts == []


async def test_allowed_mcp_permission_surfaces_no_human_card() -> None:
    """End to end: an allowed mcp permission is answered without asking anyone.

    This is the exact shape of the benchmark failure — seven identical
    `omnigent/sys_os_write` permissions, each one a manual approval.
    """
    from omnigent.antigravity_native_interactions import bridge_interaction
    from omnigent.runner.native import orchestration

    client = _ServerClient(_Response({"result": "POLICY_ACTION_ALLOW"}))
    evaluator = orchestration._build_antigravity_policy_evaluator(
        server_client=cast(httpx.AsyncClient, client), conversation_id="conv-1"
    )

    pending = _mcp_permission()
    waiting_step = {
        "status": "CORTEX_STEP_STATUS_WAITING",
        "requestedInteraction": {"permission": pending["spec"]},
        "metadata": {
            "sourceTrajectoryStepInfo": {"trajectoryId": "trajectory-1", "stepIndex": 20}
        },
    }

    elicited: list[str] = []

    async def request_elicitation(
        eid: str, _params: ElicitationRequestParams
    ) -> ElicitationResult | None:
        elicited.append(eid)
        return ElicitationResult(action="accept", content=None)

    delivered: list[dict[str, object]] = []

    async def deliver(
        port: int,
        cascade_id: str,
        *,
        trajectory_id: str,
        step_index: int,
        payload: dict[str, object],
    ) -> None:
        del port, cascade_id, trajectory_id, step_index
        delivered.append(payload)

    async def get_steps() -> list[dict[str, object]]:
        return [waiting_step]

    async def inject_tui(_keys: list[str]) -> None:
        return None

    await bridge_interaction(
        "cascade-z",
        pending,
        port=52548,
        get_steps=get_steps,
        request_elicitation=request_elicitation,
        evaluate_policy=evaluator,
        deliver=deliver,
        inject_tui=inject_tui,
    )

    assert elicited == []  # nobody was asked
    assert delivered == [{"permission": {"allow": True}}]  # the call proceeded
