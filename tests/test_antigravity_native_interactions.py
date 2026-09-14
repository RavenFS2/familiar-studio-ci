"""Tests for the agy interaction bridge (detect → elicit → deliver loop).

These exercise :func:`omnigent.antigravity_native_interactions.bridge_interaction`
with fakes for its three injectable seams (``get_steps``,
``request_elicitation``, ``deliver``) so the timeout/re-read logic is unit-tested
WITHOUT a live agy server.

The load-bearing behaviour under test is the agy WAITING-interaction timeout
gotcha (design §2.1, memory ``agy-rpc-interaction-bridge``): a WAITING step times
out server-side and agy re-issues a FRESH WAITING step at a HIGHER ``stepIndex``.
So the bridge must:

* re-read the freshest WAITING step at delivery time (never trust the captured
  detection-time ids), and
* on the overloaded ``HTTP 500 "input not registered for step N"`` (a step that
  timed out before delivery), re-read for a new higher-index WAITING step and
  re-surface the elicitation against it.

Scenarios (from the plan's Step-1):
- (a) happy path: question → result selects "2" → one ``deliver`` with the
  freshest step's ids and ``askQuestion.responses[0].selectedOptionIds == ["2"]``.
- (b) timeout/re-read: first ``deliver`` raises ``"input not registered"`` and a
  NEW higher-index WAITING step is now present → second ``deliver`` targets the
  NEW ``step_index``.
- (c) permission accept → ``deliver`` called with ``{"permission": {"allow": True}}``.
- (d) staleness-before-first-delivery: captured ``step_index=N`` but the freshest
  WAITING at delivery time is ``N+1`` → delivery targets ``N+1``.
- (e) elicitation returns ``None`` (timeout/cancel) → no ``deliver``, no crash.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from omnigent.antigravity_native_interactions import (
    _freshest_waiting,
    agy_elicitation_id,
    bridge_interaction,
    policy_evaluator_context,
)
from omnigent.antigravity_native_rpc import AntigravityRpcError
from omnigent.antigravity_native_steps import PendingInteraction
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult

_CASCADE = "test-cascade-id"
_TRAJ = "test-trajectory-id"


# ---------------------------------------------------------------------------
# Fixture / fake helpers
# ---------------------------------------------------------------------------


def _question_step(
    *, step_index: int, status: str = "CORTEX_STEP_STATUS_WAITING"
) -> dict[str, Any]:
    """
    Build a WAITING ask_question step dict at a given trajectory index.

    Mirrors the live RPC shape consumed by
    :func:`omnigent.antigravity_native_steps.pending_interaction`:
    ``status``, ``requestedInteraction.askQuestion``, and the
    ``metadata.sourceTrajectoryStepInfo`` ids.

    :param step_index: Trajectory ``stepIndex`` for this step.
    :param status: Step status; defaults to WAITING.
    :returns: A step dict suitable for ``pending_interaction``.
    """
    return {
        "type": "CORTEX_STEP_TYPE_ASK_QUESTION",
        "status": status,
        "requestedInteraction": {
            "askQuestion": {
                "questions": [
                    {
                        "question": "Pick one",
                        "options": [
                            {"id": "1", "text": "First"},
                            {"id": "2", "text": "Second"},
                        ],
                    }
                ]
            }
        },
        "metadata": {
            "sourceTrajectoryStepInfo": {
                "trajectoryId": _TRAJ,
                "stepIndex": step_index,
                "cascadeId": _CASCADE,
            }
        },
    }


def _permission_step(*, step_index: int) -> dict[str, Any]:
    """
    Build a WAITING command-permission step dict at a given trajectory index.

    :param step_index: Trajectory ``stepIndex`` for this step.
    :returns: A step dict carrying ``requestedInteraction.permission``.
    """
    return {
        "type": "CORTEX_STEP_TYPE_RUN_COMMAND",
        "status": "CORTEX_STEP_STATUS_WAITING",
        "requestedInteraction": {
            "permission": {
                "resource": {"action": "command", "target": "ls -la"},
                "actionDescription": "List files",
            }
        },
        "metadata": {
            "sourceTrajectoryStepInfo": {
                "trajectoryId": _TRAJ,
                "stepIndex": step_index,
                "cascadeId": _CASCADE,
            }
        },
    }


def _pending_question(*, step_index: int) -> PendingInteraction:
    """
    Build a captured ask_question :class:`PendingInteraction` at an index.

    :param step_index: The captured ``step_index`` (may be stale by delivery).
    :returns: A ``PendingInteraction`` of kind ``"ask_question"``.
    """
    return PendingInteraction(
        kind="ask_question",
        trajectory_id=_TRAJ,
        step_index=step_index,
        spec={
            "questions": [
                {
                    "question": "Pick one",
                    "options": [
                        {"id": "1", "text": "First"},
                        {"id": "2", "text": "Second"},
                    ],
                }
            ]
        },
    )


def _pending_permission(*, step_index: int) -> PendingInteraction:
    """
    Build a captured permission :class:`PendingInteraction` at an index.

    ``spec`` intentionally mirrors ``_permission_step``'s default
    ``requestedInteraction.permission`` block EXACTLY (including
    ``actionDescription``) — ``pending_interaction()`` copies that block
    verbatim as ``spec`` (see ``antigravity_native_steps.pending_interaction``),
    so a captured pending and a freshly re-read same-gate WAITING step must
    compare equal by default. A mismatch here would make
    ``bridge_interaction``'s spec-mutated-in-place detection (see the module
    docstring's step 3) misfire on every test that pairs the two default
    fixtures unmodified, rather than only on the tests that deliberately
    change one of them.

    :param step_index: The captured ``step_index``.
    :returns: A ``PendingInteraction`` of kind ``"permission"``.
    """
    return PendingInteraction(
        kind="permission",
        trajectory_id=_TRAJ,
        step_index=step_index,
        spec={
            "resource": {"action": "command", "target": "ls -la"},
            "actionDescription": "List files",
        },
    )


def _policy_returner(
    result: object,
) -> tuple[
    Callable[[PendingInteraction], Awaitable[object]],
    list[PendingInteraction],
]:
    """
    Build an ``evaluate_policy`` fake plus a log of the exact pending it saw.

    :param result: The verdict object to return (or exception to raise) on
        every call — a :class:`BaseException` instance is raised instead of
        returned so callers can script an evaluator failure.
    :returns: ``(callable, calls)`` where ``calls`` accumulates each
        :class:`PendingInteraction` the evaluator was invoked with, in order.
    """
    calls: list[PendingInteraction] = []

    async def _evaluate(pending: PendingInteraction) -> object:
        calls.append(pending)
        if isinstance(result, BaseException):
            raise result
        return result

    return _evaluate, calls


class _DeliverRecorder:
    """
    Records every ``deliver`` call and optionally raises a scripted error.

    Used in place of :func:`handle_user_interaction` so a test can assert the
    exact ``trajectory_id`` / ``step_index`` / ``payload`` each call received and
    drive the timeout branch by raising on the first call.
    """

    def __init__(self, *, errors: list[Exception | None] | None = None) -> None:
        """
        :param errors: Per-call outcomes; entry ``i`` (when not ``None``) is
            raised on call ``i``. ``None`` (or a short list) means success.
        """
        self.calls: list[dict[str, Any]] = []
        self._errors = errors or []

    async def __call__(
        self,
        port: int,
        cascade_id: str,
        *,
        trajectory_id: str,
        step_index: int,
        payload: dict[str, object],
    ) -> None:
        """Record one delivery, raising the scripted error for this call index."""
        idx = len(self.calls)
        self.calls.append(
            {
                "port": port,
                "cascade_id": cascade_id,
                "trajectory_id": trajectory_id,
                "step_index": step_index,
                "payload": payload,
            }
        )
        if idx < len(self._errors):
            err = self._errors[idx]
            if err is not None:
                raise err


class _InjectTuiRecorder:
    """
    Records every ``inject_tui`` call's key sequence (and optionally raises).

    Stands in for :func:`_inject_via_tui` so a test can assert the EXACT tmux key
    sequence the bridge types into the agy TUI pane after a successful RPC
    delivery (#1200), without a live pane. Mirrors :class:`_DeliverRecorder`.
    """

    def __init__(self, *, error: Exception | None = None) -> None:
        """
        :param error: When not ``None``, raised on every call so a test can drive
            the best-effort "TUI dismissal failed but the verdict still landed"
            branch.
        """
        self.calls: list[list[str]] = []
        self._error = error

    async def __call__(self, keys: list[str]) -> None:
        """Record one TUI key sequence, raising the scripted error if set."""
        self.calls.append(list(keys))
        if self._error is not None:
            raise self._error


def _steps_returner(*frames: list[dict[str, Any]]) -> Any:
    """
    Build a ``get_steps`` fake that returns successive snapshots per call.

    The last frame is repeated for any further calls so a re-read never runs off
    the end.

    :param frames: One steps-list per expected ``get_steps`` call.
    :returns: An async callable matching the ``get_steps`` seam.
    """
    state = {"i": 0}

    async def _get_steps() -> list[dict[str, Any]]:
        i = min(state["i"], len(frames) - 1)
        state["i"] += 1
        return list(frames[i])

    return _get_steps


def _elicitation_returner(
    *results: ElicitationResult | None,
) -> tuple[Any, list[tuple[str, ElicitationRequestParams]]]:
    """
    Build a ``request_elicitation`` fake plus a log of its calls.

    :param results: One result per expected ``request_elicitation`` call; the
        last is repeated for any further calls.
    :returns: ``(callable, calls)`` where ``calls`` accumulates
        ``(elicitation_id, params)`` tuples in call order.
    """
    calls: list[tuple[str, ElicitationRequestParams]] = []
    state = {"i": 0}

    async def _request(eid: str, params: ElicitationRequestParams) -> ElicitationResult | None:
        i = min(state["i"], len(results) - 1)
        state["i"] += 1
        calls.append((eid, params))
        return results[i]

    return _request, calls


# ---------------------------------------------------------------------------
# (a) happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_happy_path_delivers_selected_option_to_fresh_step() -> None:
    """Question resolved with option "2" → one delivery with that step's ids."""
    pending = _pending_question(step_index=3)
    waiting = _question_step(step_index=3)
    request, elicit_calls = _elicitation_returner(
        ElicitationResult(action="accept", content={"0": "Second"})
    )
    deliver = _DeliverRecorder()
    inject_tui = _InjectTuiRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        deliver=deliver,
        inject_tui=inject_tui,
    )

    assert len(deliver.calls) == 1
    call = deliver.calls[0]
    assert call["cascade_id"] == _CASCADE
    assert call["trajectory_id"] == _TRAJ
    assert call["step_index"] == 3
    ask = call["payload"]["askQuestion"]
    assert ask["responses"][0]["selectedOptionIds"] == ["2"]
    # The elicitation was published under the deterministic id for these ids.
    assert len(elicit_calls) == 1
    assert elicit_calls[0][0] == agy_elicitation_id(_CASCADE, _TRAJ, 3)
    # The TUI prompt was dismissed by typing the selected option id + Enter.
    assert inject_tui.calls == [["2", "Enter"]]


# ---------------------------------------------------------------------------
# (b) timeout / re-read path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_input_not_registered_reads_new_step_and_redelivers() -> None:
    """First delivery 500s ('input not registered'); re-deliver targets N+1."""
    pending = _pending_question(step_index=3)
    stale = _question_step(step_index=3)
    retry = _question_step(step_index=4)
    # request_elicitation is called once per surfaced step (original + retry).
    request, elicit_calls = _elicitation_returner(
        ElicitationResult(action="accept", content={"0": "Second"}),
        ElicitationResult(action="accept", content={"0": "Second"}),
    )
    deliver = _DeliverRecorder(
        errors=[AntigravityRpcError("input not registered for step 3"), None]
    )
    # First get_steps (before first delivery) still shows the stale step;
    # after the 500, get_steps shows the NEW higher-index WAITING step.
    get_steps = _steps_returner([stale], [retry], [retry])

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=get_steps,
        request_elicitation=request,
        deliver=deliver,
    )

    assert len(deliver.calls) == 2
    assert deliver.calls[0]["step_index"] == 3
    assert deliver.calls[1]["step_index"] == 4
    # A fresh elicitation was surfaced for the retry step (new deterministic id).
    assert len(elicit_calls) == 2
    assert elicit_calls[0][0] == agy_elicitation_id(_CASCADE, _TRAJ, 3)
    assert elicit_calls[1][0] == agy_elicitation_id(_CASCADE, _TRAJ, 4)


@pytest.mark.asyncio
async def test_input_not_registered_match_is_case_insensitive() -> None:
    """A mixed-case 'Input Not Registered' is the retryable race, not a fatal error.

    Regression for Fix G: the race discriminator is matched case-INSENSITIVELY
    against agy's raw 500 body. A capitalized variant ('Input Not Registered for
    step 3') must still be treated as the timed-out-step race (re-read for a NEW
    higher-index WAITING step and re-deliver), NOT misclassified as fatal — which
    would silently drop the human's verdict.
    """
    pending = _pending_question(step_index=3)
    stale = _question_step(step_index=3)
    retry = _question_step(step_index=4)
    request, _ = _elicitation_returner(
        ElicitationResult(action="accept", content={"0": "Second"}),
        ElicitationResult(action="accept", content={"0": "Second"}),
    )
    # Mixed-case message (note the capitalization) — must still match the race.
    deliver = _DeliverRecorder(
        errors=[AntigravityRpcError("Input Not Registered for step 3"), None]
    )
    get_steps = _steps_returner([stale], [retry], [retry])

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=get_steps,
        request_elicitation=request,
        deliver=deliver,
    )

    # Treated as the retryable race: a second delivery was attempted at N+1.
    assert len(deliver.calls) == 2
    assert deliver.calls[1]["step_index"] == 4


# ---------------------------------------------------------------------------
# (c) permission accept
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_permission_accept_delivers_allow_true() -> None:
    """Permission accepted → deliver payload ``{"permission": {"allow": True}}``."""
    pending = _pending_permission(step_index=2)
    waiting = _permission_step(step_index=2)
    request, _ = _elicitation_returner(ElicitationResult(action="accept", content=None))
    deliver = _DeliverRecorder()
    inject_tui = _InjectTuiRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        deliver=deliver,
        inject_tui=inject_tui,
    )

    assert len(deliver.calls) == 1
    assert deliver.calls[0]["payload"] == {"permission": {"allow": True}}
    assert deliver.calls[0]["step_index"] == 2
    # #1200: Approve drives agy's TUI prompt to option 1 ("Yes") + Enter, so the
    # attended terminal advances (the RPC alone leaves the TUI prompt open).
    assert inject_tui.calls == [["1", "Enter"]]


@pytest.mark.asyncio
async def test_permission_reject_delivers_allow_false_and_types_no() -> None:
    """Permission rejected → deliver ``allow: False`` AND type option 4 ("No")."""
    pending = _pending_permission(step_index=2)
    waiting = _permission_step(step_index=2)
    request, _ = _elicitation_returner(ElicitationResult(action="decline", content=None))
    deliver = _DeliverRecorder()
    inject_tui = _InjectTuiRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        deliver=deliver,
        inject_tui=inject_tui,
    )

    assert deliver.calls[0]["payload"] == {"permission": {"allow": False}}
    # #1200: Reject drives agy's TUI prompt to option 4 ("No") + Enter.
    assert inject_tui.calls == [["4", "Enter"]]


# ---------------------------------------------------------------------------
# TOOL_CALL policy evaluation for permission interactions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_evaluator_and_reset_context_yields_one_elicitation_no_auto_allow() -> None:
    """Neither an explicit ``evaluate_policy`` nor an installed context evaluator
    → the bridge must ask a human exactly once, never auto-allow.

    Enters and exits ``policy_evaluator_context`` with an evaluator that WOULD
    allow, proving the ``ContextVar`` is actually RESET on exit (not merely
    never populated) — a leaked evaluator here would silently auto-allow every
    later permission in the process, so the reset itself is load-bearing, not
    just the "no evaluator installed" default.
    """

    async def would_allow(_pending: PendingInteraction) -> object:
        return {"result": "POLICY_ACTION_ALLOW"}

    with policy_evaluator_context(would_allow):
        pass  # emptied on exit — the call below must not still see this evaluator

    pending = _pending_permission(step_index=2)
    request, elicit_calls = _elicitation_returner(
        ElicitationResult(action="decline", content=None)
    )
    deliver = _DeliverRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([_permission_step(step_index=2)]),
        request_elicitation=request,
        # evaluate_policy intentionally omitted — this is the production
        # no-evaluator-argument shape; the bridge falls back to the context.
        deliver=deliver,
    )

    assert len(elicit_calls) == 1
    assert deliver.calls[0]["payload"] == {"permission": {"allow": False}}


@pytest.mark.asyncio
async def test_permission_policy_allow_delivers_without_elicitation() -> None:
    """Explicit policy ALLOW is the only card-free allow path."""
    pending = _pending_permission(step_index=2)
    pending["spec"] = {"resource": {"action": "command", "target": "git status"}}
    waiting = _permission_step(step_index=2)
    waiting["requestedInteraction"]["permission"] = pending["spec"]
    request, elicit_calls = _elicitation_returner(
        ElicitationResult(action="decline", content=None)
    )
    evaluate_policy, policy_calls = _policy_returner({"result": "POLICY_ACTION_ALLOW"})
    deliver = _DeliverRecorder()
    inject_tui = _InjectTuiRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        evaluate_policy=evaluate_policy,
        deliver=deliver,
        inject_tui=inject_tui,
    )

    assert policy_calls == [pending]
    assert elicit_calls == []
    assert deliver.calls[0]["payload"] == {"permission": {"allow": True}}
    assert inject_tui.calls == [["1", "Enter"]]


@pytest.mark.asyncio
async def test_permission_policy_deny_delivers_without_approve_card(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Explicit policy DENY sends allow:false and records its reason without a card."""
    pending = _pending_permission(step_index=2)
    request, elicit_calls = _elicitation_returner(ElicitationResult(action="accept", content=None))
    evaluate_policy, _ = _policy_returner(
        {"result": "POLICY_ACTION_DENY", "reason": "irreversible operation"}
    )
    deliver = _DeliverRecorder()
    inject_tui = _InjectTuiRecorder()

    with caplog.at_level(logging.INFO, logger="omnigent.antigravity_native_interactions"):
        await bridge_interaction(
            _CASCADE,
            pending,
            port=52548,
            get_steps=_steps_returner([_permission_step(step_index=2)]),
            request_elicitation=request,
            evaluate_policy=evaluate_policy,
            deliver=deliver,
            inject_tui=inject_tui,
        )

    assert elicit_calls == []
    assert deliver.calls[0]["payload"] == {"permission": {"allow": False}}
    assert inject_tui.calls == [["4", "Enter"]]
    assert "irreversible operation" in caplog.text


@pytest.mark.asyncio
async def test_permission_policy_ask_preserves_one_elicitation() -> None:
    """An unresolved policy ASK falls through to exactly one existing agy card."""
    pending = _pending_permission(step_index=2)
    request, elicit_calls = _elicitation_returner(
        ElicitationResult(action="decline", content=None)
    )
    evaluate_policy, _ = _policy_returner({"result": "POLICY_ACTION_ASK"})
    deliver = _DeliverRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([_permission_step(step_index=2)]),
        request_elicitation=request,
        evaluate_policy=evaluate_policy,
        deliver=deliver,
    )

    assert len(elicit_calls) == 1
    assert deliver.calls[0]["payload"] == {"permission": {"allow": False}}


@pytest.mark.parametrize(
    "policy_result",
    [
        None,
        {},
        {"result": "POLICY_ACTION_UNSPECIFIED"},
        {"result": "unexpected"},
        RuntimeError("policy unavailable"),
        asyncio.TimeoutError(),
    ],
    ids=["none", "malformed", "unspecified", "unknown", "error", "timeout"],
)
@pytest.mark.asyncio
async def test_permission_policy_failure_never_allows(policy_result: object) -> None:
    """Absent, malformed, unknown, errored, and timed-out policy results fail closed."""
    pending = _pending_permission(step_index=2)
    request, elicit_calls = _elicitation_returner(
        ElicitationResult(action="decline", content=None)
    )
    evaluate_policy, _ = _policy_returner(policy_result)
    deliver = _DeliverRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([_permission_step(step_index=2)]),
        request_elicitation=request,
        evaluate_policy=evaluate_policy,
        deliver=deliver,
    )

    assert len(elicit_calls) == 1
    assert deliver.calls[0]["payload"] == {"permission": {"allow": False}}


@pytest.mark.parametrize(
    ("command", "decision"),
    [
        ("rm -rf /", "POLICY_ACTION_DENY"),
        ("credential-helper --token sentinel", "POLICY_ACTION_ASK"),
        ("git push --force origin main", "POLICY_ACTION_DENY"),
    ],
    ids=["destructive", "credential", "irreversible"],
)
@pytest.mark.asyncio
async def test_sensitive_permission_verdict_routing_never_allows(
    command: str, decision: str
) -> None:
    """Injected ASK/DENY verdicts for sensitive fixtures never route to ALLOW."""
    pending = _pending_permission(step_index=2)
    pending["spec"] = {"resource": {"action": "command", "target": command}}
    waiting = _permission_step(step_index=2)
    waiting["requestedInteraction"]["permission"] = pending["spec"]
    request, elicit_calls = _elicitation_returner(
        ElicitationResult(action="decline", content=None)
    )
    evaluate_policy, policy_calls = _policy_returner({"result": decision})
    deliver = _DeliverRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        evaluate_policy=evaluate_policy,
        deliver=deliver,
    )

    resource = policy_calls[0]["spec"].get("resource")
    assert isinstance(resource, dict)
    assert resource["target"] == command
    assert all(call["payload"] != {"permission": {"allow": True}} for call in deliver.calls)
    assert len(elicit_calls) == (1 if decision == "POLICY_ACTION_ASK" else 0)


@pytest.mark.asyncio
async def test_permission_policy_re_evaluates_a_different_replacement_step() -> None:
    """An ALLOW for command A must never authorize replacement command B."""
    first = _pending_permission(step_index=2)
    first["spec"] = {"resource": {"action": "command", "target": "git status"}}
    replacement_step = _permission_step(step_index=3)
    replacement_step["requestedInteraction"]["permission"] = {
        "resource": {"action": "command", "target": "rm -rf /"}
    }
    request, elicit_calls = _elicitation_returner(ElicitationResult(action="accept", content=None))
    policy_commands: list[str] = []

    async def evaluate_policy(pending: PendingInteraction) -> object:
        resource = pending["spec"].get("resource")
        assert isinstance(resource, dict)
        command = resource["target"]
        assert isinstance(command, str)
        policy_commands.append(command)
        return {
            "result": ("POLICY_ACTION_ALLOW" if command == "git status" else "POLICY_ACTION_DENY")
        }

    deliver = _DeliverRecorder()
    await bridge_interaction(
        _CASCADE,
        first,
        port=52548,
        get_steps=_steps_returner([replacement_step], [replacement_step]),
        request_elicitation=request,
        evaluate_policy=evaluate_policy,
        deliver=deliver,
    )

    assert policy_commands == ["git status", "rm -rf /"]
    assert elicit_calls == []
    assert [call["payload"] for call in deliver.calls] == [{"permission": {"allow": False}}]
    assert deliver.calls[0]["step_index"] == 3


@pytest.mark.asyncio
async def test_permission_policy_re_evaluates_when_same_step_id_spec_mutates_in_place() -> None:
    """A stale ALLOW for a benign command must never be delivered to a
    dangerous command re-prompted under the IDENTICAL gate.

    Distinct from ``test_permission_policy_re_evaluates_a_different_replacement_step``
    (a DIFFERENT step index appears): here the exact same
    ``(trajectory_id, step_index)`` stays WAITING throughout, but its ``spec``
    mutates in place between the ALLOW computed for the captured (benign)
    command and the re-read taken just before delivery — the case
    ``_waiting_step_at`` alone cannot catch, since it only re-reads by ids and
    would otherwise happily pair a stale ALLOW with whatever spec now sits
    under those same ids.
    """
    benign_spec = {"resource": {"action": "command", "target": "git status"}}
    dangerous_spec = {"resource": {"action": "command", "target": "rm -rf / --no-preserve-root"}}

    pending = _pending_permission(step_index=2)
    pending["spec"] = benign_spec

    def _step_with_spec(spec: dict[str, Any]) -> dict[str, Any]:
        step = _permission_step(step_index=2)
        step["requestedInteraction"]["permission"] = spec
        return step

    request, elicit_calls = _elicitation_returner(ElicitationResult(action="accept", content=None))
    policy_commands: list[str] = []

    async def evaluate_policy(candidate: PendingInteraction) -> object:
        resource = candidate["spec"].get("resource")
        assert isinstance(resource, dict)
        command = resource["target"]
        assert isinstance(command, str)
        policy_commands.append(command)
        if command == "git status":
            return {"result": "POLICY_ACTION_ALLOW"}
        return {"result": "POLICY_ACTION_DENY", "reason": "destructive command"}

    deliver = _DeliverRecorder()
    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        # Both re-reads return the SAME (trajectory_id, step_index=2) gate,
        # already holding the mutated dangerous spec — proving the mutation is
        # caught on the very first re-read (right after the stale ALLOW was
        # computed), not merely tolerated on a later one.
        get_steps=_steps_returner(
            [_step_with_spec(dangerous_spec)], [_step_with_spec(dangerous_spec)]
        ),
        request_elicitation=request,
        evaluate_policy=evaluate_policy,
        deliver=deliver,
    )

    assert policy_commands == ["git status", "rm -rf / --no-preserve-root"]
    assert elicit_calls == []
    # The stale ALLOW computed for "git status" was never delivered — only the
    # DENY re-evaluated against the mutated dangerous command was, and to the
    # SAME step index the stale verdict would otherwise have targeted.
    assert [call["payload"] for call in deliver.calls] == [{"permission": {"allow": False}}]
    assert deliver.calls[0]["step_index"] == 2


@pytest.mark.asyncio
async def test_ask_question_bypasses_tool_policy() -> None:
    """ask_question is a human question, not a PHASE_TOOL_CALL policy event."""
    pending = _pending_question(step_index=3)
    request, elicit_calls = _elicitation_returner(
        ElicitationResult(action="accept", content={"0": "First"})
    )

    async def unexpected_policy(_pending: PendingInteraction) -> object:
        raise AssertionError("ask_question must bypass tool policy")

    deliver = _DeliverRecorder()
    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([_question_step(step_index=3)]),
        request_elicitation=request,
        evaluate_policy=unexpected_policy,
        deliver=deliver,
    )

    assert len(elicit_calls) == 1
    assert len(deliver.calls) == 1


@pytest.mark.asyncio
async def test_tui_dismissal_failure_does_not_undo_delivered_verdict() -> None:
    """A TUI send-keys failure is best-effort: the RPC verdict still stands.

    The backend step is already answered by the time the keystroke is typed, so a
    flaky/exited pane must NOT raise out of ``bridge_interaction`` (which would
    look like the verdict failed). The delivery is recorded; the TUI error is
    swallowed (logged).
    """
    pending = _pending_permission(step_index=2)
    waiting = _permission_step(step_index=2)
    request, _ = _elicitation_returner(ElicitationResult(action="accept", content=None))
    deliver = _DeliverRecorder()
    inject_tui = _InjectTuiRecorder(error=RuntimeError("the agy terminal exited"))

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        deliver=deliver,
        inject_tui=inject_tui,
    )

    # The RPC verdict was delivered exactly once and the bridge returned cleanly
    # despite the TUI keystroke raising.
    assert len(deliver.calls) == 1
    assert deliver.calls[0]["payload"] == {"permission": {"allow": True}}
    assert inject_tui.calls == [["1", "Enter"]]


@pytest.mark.asyncio
async def test_no_tui_keystroke_when_nothing_delivered() -> None:
    """When the elicitation returns None (timeout/cancel), no TUI key is typed."""
    pending = _pending_permission(step_index=2)
    waiting = _permission_step(step_index=2)
    request, _ = _elicitation_returner(None)
    deliver = _DeliverRecorder()
    inject_tui = _InjectTuiRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        deliver=deliver,
        inject_tui=inject_tui,
    )

    assert deliver.calls == []
    assert inject_tui.calls == []


# ---------------------------------------------------------------------------
# (d) staleness before first delivery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_freshest_waiting_overrides_stale_captured_index() -> None:
    """Captured index N but freshest WAITING is N+1 → delivery targets N+1."""
    pending = _pending_question(step_index=5)  # captured at detection time
    fresher = _question_step(step_index=6)  # agy retried before the human answered
    request, _ = _elicitation_returner(ElicitationResult(action="accept", content={"0": "First"}))
    deliver = _DeliverRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([fresher]),
        request_elicitation=request,
        deliver=deliver,
    )

    assert len(deliver.calls) == 1
    assert deliver.calls[0]["step_index"] == 6  # NOT the stale 5


@pytest.mark.asyncio
async def test_delivery_pins_to_captured_step_over_distinct_higher_gate() -> None:
    """Captured step STILL WAITING + a DISTINCT higher-index same-kind WAITING gate
    in the snapshot → deliver to the CAPTURED step, never the higher one.

    Guards the mis-delivery the #1472 review flagged: ``_freshest_waiting`` alone
    picks the highest index, so verdict-A could land on gate-B if agy ever exposes
    two same-kind gates at once. The pin (``_waiting_step_at``) keeps the verdict on
    the gate it was surfaced for. The complementary timeout-retry case — captured
    gone, deliver to the fresher index — is covered by
    ``test_freshest_waiting_overrides_stale_captured_index``.
    """
    pending = _pending_question(step_index=5)  # the gate we surfaced
    captured = _question_step(step_index=5)  # still WAITING at verdict time
    distinct = _question_step(step_index=6)  # a DIFFERENT same-kind gate, higher index
    request, _ = _elicitation_returner(ElicitationResult(action="accept", content={"0": "First"}))
    deliver = _DeliverRecorder()
    inject_tui = _InjectTuiRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([captured, distinct]),
        request_elicitation=request,
        deliver=deliver,
        inject_tui=inject_tui,
    )

    assert len(deliver.calls) == 1
    assert deliver.calls[0]["step_index"] == 5  # pinned to captured, NOT the higher 6


# ---------------------------------------------------------------------------
# (e) elicitation returns None (timeout / cancel)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_elicitation_none_does_not_deliver() -> None:
    """A None elicitation result (timeout/cancel) → no delivery, no crash."""
    pending = _pending_question(step_index=3)
    waiting = _question_step(step_index=3)
    request, _ = _elicitation_returner(None)
    deliver = _DeliverRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        deliver=deliver,
    )

    assert deliver.calls == []


# ---------------------------------------------------------------------------
# Bounded retry + non-retryable error guards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_fresh_waiting_step_skips_delivery() -> None:
    """No WAITING step at delivery time (all timed out) → no delivery, no crash."""
    pending = _pending_question(step_index=3)
    done = _question_step(step_index=3, status="CORTEX_STEP_STATUS_DONE")
    request, _ = _elicitation_returner(ElicitationResult(action="accept", content={"0": "Second"}))
    deliver = _DeliverRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([done]),
        request_elicitation=request,
        deliver=deliver,
    )

    assert deliver.calls == []


# ---------------------------------------------------------------------------
# _freshest_waiting: strict same-kind selection (Fix E)
# ---------------------------------------------------------------------------


def test_freshest_waiting_returns_none_for_only_different_kind() -> None:
    """A snapshot with ONLY a different-kind WAITING step yields ``None``.

    Regression for Fix E: the cross-kind ``any_kind`` fallback was dropped. agy
    keys delivery on ``trajectoryId``+``stepIndex`` with no kind check, so
    pairing an ask_question payload with a WAITING permission step would
    mis-deliver. With no same-kind WAITING step present, the function must return
    ``None`` (the caller then stops cleanly) rather than the other kind.
    """
    steps = [_permission_step(step_index=5)]
    assert _freshest_waiting(steps, kind="ask_question") is None


def test_freshest_waiting_returns_highest_same_kind() -> None:
    """Among same-kind WAITING steps the highest ``step_index`` is returned.

    Confirms the strict-same-kind change did not regress the freshest-wins
    selection, and that a higher-index DIFFERENT-kind step does not shadow it.
    """
    steps = [
        _question_step(step_index=2),
        _permission_step(step_index=9),  # higher index, wrong kind → ignored
        _question_step(step_index=4),
    ]
    fresh = _freshest_waiting(steps, kind="ask_question")
    assert fresh is not None
    assert fresh["kind"] == "ask_question"
    assert fresh["step_index"] == 4


@pytest.mark.asyncio
async def test_other_rpc_error_does_not_loop() -> None:
    """A non-'input not registered' RPC error stops the loop after one attempt."""
    pending = _pending_question(step_index=3)
    waiting = _question_step(step_index=3)
    request, _ = _elicitation_returner(ElicitationResult(action="accept", content={"0": "Second"}))
    deliver = _DeliverRecorder(errors=[AntigravityRpcError("trajectory not found")])

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        deliver=deliver,
    )

    assert len(deliver.calls) == 1  # tried once, did not retry on an unrelated error


@pytest.mark.asyncio
async def test_retry_storm_is_bounded_by_max_retries() -> None:
    """Every delivery 500s with a fresh retry step → loop stops at max_retries."""
    pending = _pending_question(step_index=0)

    # get_steps always returns a fresh higher-index WAITING step; deliver always
    # raises 'input not registered'. Without a bound this would spin forever.
    counter = {"n": 0}

    async def _get_steps() -> list[dict[str, Any]]:
        counter["n"] += 1
        return [_question_step(step_index=counter["n"])]

    request, _ = _elicitation_returner(ElicitationResult(action="accept", content={"0": "Second"}))
    deliver = _DeliverRecorder(
        errors=[AntigravityRpcError("input not registered for step N")] * 50
    )

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_get_steps,
        request_elicitation=request,
        deliver=deliver,
        max_retries=3,
    )

    # Exactly max_retries delivery attempts, then it gives up.
    assert len(deliver.calls) == 3


# ---------------------------------------------------------------------------
# Deterministic id
# ---------------------------------------------------------------------------


def test_elicitation_id_is_deterministic_and_index_sensitive() -> None:
    """Same ids → same elicitation id; a different step_index → a different id."""
    a = agy_elicitation_id(_CASCADE, _TRAJ, 3)
    b = agy_elicitation_id(_CASCADE, _TRAJ, 3)
    c = agy_elicitation_id(_CASCADE, _TRAJ, 4)
    assert a == b
    assert a != c
    assert a.startswith("elicit_agy_")


# ---------------------------------------------------------------------------
# TUI injector binding (runner-hosted reader)
# ---------------------------------------------------------------------------


def test_tui_injector_for_binds_an_explicit_bridge_dir(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The injector takes its bridge dir as an argument, not from the spawn env.

    The reader runs INSIDE the runner process, which never carries
    ``HARNESS_ANTIGRAVITY_NATIVE_BRIDGE_DIR`` — that variable is set only for the
    harness subprocess. Resolving it from the env therefore failed every single
    web approval with "... is required", leaving agy's own permission prompt open
    in the pane while the backend step had already been answered.
    """
    import asyncio

    import omnigent.antigravity_native_bridge as bridge_mod
    from omnigent.antigravity_native_interactions import tui_injector_for

    monkeypatch.delenv("HARNESS_ANTIGRAVITY_NATIVE_BRIDGE_DIR", raising=False)
    calls: list[tuple[Any, tuple[str, ...]]] = []
    monkeypatch.setattr(
        bridge_mod,
        "send_interaction_keys_via_tui",
        lambda bridge_dir, *keys: calls.append((bridge_dir, keys)),
    )

    bridge_dir = tmp_path / "bridge"
    asyncio.run(tui_injector_for(bridge_dir)(["1", "Enter"]))

    assert calls == [(bridge_dir, ("1", "Enter"))]
