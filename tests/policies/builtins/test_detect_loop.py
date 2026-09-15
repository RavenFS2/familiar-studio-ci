"""Tests for the ``detect_loop`` builtin policy.

Covers:

- Basic loop detection when a tool call repeats ≥ threshold times.
- Distinct calls within the window do not trigger.
- Sliding window eviction: old entries drop off and no longer count.
- Different arguments produce different hashes (no false positives).
- Non-tool_call phases pass through.
- State updates are always emitted (the window advances on every call).
- Custom window/threshold parameters.
- Opt-in dead-route escalation after consecutive identical failures.
- Default config remains the historical ASK-on-repeat detector.
"""

from __future__ import annotations

import inspect

from omnigent.policies.builtins.safety import (
    _DEAD_ROUTE_BLOCKED_KEY,
    _DEAD_ROUTE_DIAGNOSTIC,
    _LOOP_STATE_KEY,
    _args_hash,
    _is_failed_tool_result,
    detect_loop,
)
from tests.policies.builtins.helpers import tool_call_event as tc
from tests.policies.builtins.helpers import tool_result_event as tr


def _state_with_hashes(hashes: list[str]) -> dict:
    return {_LOOP_STATE_KEY: list(hashes)}


# ── Basic detection ─────────────────────────────────────────────────────────


def test_detect_loop_triggers_on_repeated_calls() -> None:
    """Three identical calls in a row trigger ASK."""
    policy = detect_loop(window=10, threshold=3)
    h = _args_hash("sys_os_shell", {"command": "ls"})

    result = policy(tc("sys_os_shell", {"command": "ls"}, _state_with_hashes([h, h])))
    assert result["result"] == "ASK"
    assert "retry loop" in result["reason"]
    assert "sys_os_shell" in result["reason"]


def test_detect_loop_allows_below_threshold() -> None:
    """Two identical calls (below threshold=3) are allowed."""
    policy = detect_loop(window=10, threshold=3)
    h = _args_hash("sys_os_shell", {"command": "ls"})

    result = policy(tc("sys_os_shell", {"command": "ls"}, _state_with_hashes([h])))
    assert result["result"] == "ALLOW"


def test_detect_loop_first_call_allows() -> None:
    """The very first call (empty state) is allowed."""
    policy = detect_loop(window=10, threshold=3)
    result = policy(tc("sys_os_shell", {"command": "ls"}))
    assert result["result"] == "ALLOW"


# ── Different args ──────────────────────────────────────────────────────────


def test_detect_loop_different_args_no_trigger() -> None:
    """Same tool with different arguments does not trigger."""
    policy = detect_loop(window=10, threshold=3)
    h1 = _args_hash("sys_os_shell", {"command": "ls"})
    h2 = _args_hash("sys_os_shell", {"command": "pwd"})

    result = policy(tc("sys_os_shell", {"command": "cat foo"}, _state_with_hashes([h1, h2])))
    assert result["result"] == "ALLOW"


def test_detect_loop_different_tools_no_trigger() -> None:
    """Different tools with same arguments do not trigger."""
    policy = detect_loop(window=10, threshold=3)
    h1 = _args_hash("Read", {"path": "/tmp/f"})
    h2 = _args_hash("Write", {"path": "/tmp/f"})

    result = policy(tc("Edit", {"path": "/tmp/f"}, _state_with_hashes([h1, h2])))
    assert result["result"] == "ALLOW"


# ── Sliding window ──────────────────────────────────────────────────────────


def test_detect_loop_window_eviction() -> None:
    """Old entries outside the window no longer count.

    With window=4 and threshold=3, two old matching hashes plus
    two intervening different calls means only one match remains
    in the window when the third identical call arrives.
    """
    policy = detect_loop(window=4, threshold=3)
    h_target = _args_hash("Bash", {"command": "fail"})
    h_other = _args_hash("Read", {"path": "x"})

    # History: [target, target, other, other] — window=4 keeps all four.
    # The current call adds a third target, but the window trims to last 4:
    # [target, other, other, target] → only 2 matches, below threshold=3.
    state = _state_with_hashes([h_target, h_target, h_other, h_other])
    result = policy(tc("Bash", {"command": "fail"}, state))
    assert result["result"] == "ALLOW"


def test_detect_loop_window_keeps_recent() -> None:
    """Matches within the window still trigger.

    With window=4, threshold=3: history is [other, target, target],
    current call is target → window is [other, target, target, target]
    → 3 matches → ASK.
    """
    policy = detect_loop(window=4, threshold=3)
    h_target = _args_hash("Bash", {"command": "fail"})
    h_other = _args_hash("Read", {"path": "x"})

    state = _state_with_hashes([h_other, h_target, h_target])
    result = policy(tc("Bash", {"command": "fail"}, state))
    assert result["result"] == "ASK"


# ── State updates ───────────────────────────────────────────────────────────


def test_detect_loop_emits_state_updates_on_allow() -> None:
    """ALLOW results still carry state_updates to advance the window."""
    policy = detect_loop(window=10, threshold=3)
    result = policy(tc("web_search", {"query": "hello"}))
    assert result["result"] == "ALLOW"
    updates = result.get("state_updates", [])
    assert len(updates) == 1
    assert updates[0]["key"] == _LOOP_STATE_KEY
    assert updates[0]["action"] == "set"


def test_detect_loop_emits_state_updates_on_ask() -> None:
    """ASK results carry state_updates too (the window still advances)."""
    policy = detect_loop(window=10, threshold=3)
    h = _args_hash("Bash", {"command": "fail"})
    state = _state_with_hashes([h, h])
    result = policy(tc("Bash", {"command": "fail"}, state))
    assert result["result"] == "ASK"
    updates = result.get("state_updates", [])
    assert len(updates) == 1
    assert updates[0]["key"] == _LOOP_STATE_KEY


def test_detect_loop_window_trimmed_in_state() -> None:
    """The state_updates value is trimmed to the window size."""
    policy = detect_loop(window=3, threshold=3)
    h = _args_hash("Bash", {"command": "x"})
    # Pre-fill with 5 entries — more than the window.
    state = _state_with_hashes([h, h, h, h, h])
    result = policy(tc("Bash", {"command": "x"}, state))
    updates = result.get("state_updates", [])
    stored = updates[0]["value"]
    assert len(stored) == 3


# ── Phase filtering ─────────────────────────────────────────────────────────


def test_detect_loop_ignores_non_tool_call_phase() -> None:
    """Non-tool_call phases pass through with ALLOW."""
    policy = detect_loop()
    result = policy(
        {
            "type": "response",
            "target": None,
            "data": "some response",
            "context": {"actor": {}, "usage": {}},
            "session_state": {},
        }
    )
    assert result["result"] == "ALLOW"


def test_detect_loop_ignores_non_dict_data() -> None:
    """tool_call with non-dict data passes through."""
    policy = detect_loop()
    result = policy(
        {
            "type": "tool_call",
            "target": None,
            "data": "not a dict",
            "context": {"actor": {}, "usage": {}},
            "session_state": {},
        }
    )
    assert result["result"] == "ALLOW"


# ── Custom parameters ──────────────────────────────────────────────────────


def test_detect_loop_custom_threshold() -> None:
    """Higher threshold requires more repeats."""
    policy = detect_loop(window=20, threshold=5)
    h = _args_hash("Bash", {"command": "x"})

    # 4 prior calls + current = 5 → triggers at threshold=5.
    state = _state_with_hashes([h, h, h, h])
    result = policy(tc("Bash", {"command": "x"}, state))
    assert result["result"] == "ASK"

    # 3 prior + current = 4 → below threshold=5.
    state = _state_with_hashes([h, h, h])
    result = policy(tc("Bash", {"command": "x"}, state))
    assert result["result"] == "ALLOW"


# ── Args hash determinism ──────────────────────────────────────────────────


def test_args_hash_deterministic() -> None:
    """Same inputs produce the same hash."""
    h1 = _args_hash("tool", {"a": 1, "b": "x"})
    h2 = _args_hash("tool", {"b": "x", "a": 1})
    assert h1 == h2


def test_args_hash_different_tools() -> None:
    """Different tool names produce different hashes."""
    h1 = _args_hash("tool_a", {"x": 1})
    h2 = _args_hash("tool_b", {"x": 1})
    assert h1 != h2


def test_args_hash_different_args() -> None:
    """Different arguments produce different hashes."""
    h1 = _args_hash("tool", {"x": 1})
    h2 = _args_hash("tool", {"x": 2})
    assert h1 != h2


def _apply_updates(state: dict, result: dict) -> dict:
    """Apply ``state_updates`` from a policy response onto a state dict.

    :param state: Current session state.
    :param result: Policy response that may carry ``state_updates``.
    :returns: A new state dict with ``set`` updates applied.
    """
    merged = dict(state)
    for update in result.get("state_updates") or []:
        if update.get("action") == "set":
            merged[update["key"]] = update["value"]
    return merged


_FAIL = "Error: no such file or directory"
_OK = "ok: wrote 12 bytes"


# ── Dead-route escalation (opt-in) ─────────────────────────────────────────


def test_two_identical_failures_escalate_with_diagnostic() -> None:
    """(a) Two consecutive identical failed calls inject the diagnostic.

    After the second failed ``tool_result`` with the same
    ``(tool, args, failure-signature)``, the policy rewrites the
    result so the agent sees a framework-level message telling it
    to change approach. A third identical ``tool_call`` is DENY'd.
    """
    policy = detect_loop(escalate_dead_routes=True)
    args = {"command": "cat /missing"}
    state: dict = {}

    first = policy(tr("sys_os_shell", _FAIL, state, request_arguments=args))
    assert first["result"] == "ALLOW"
    assert "data" not in first or first.get("data") is None
    state = _apply_updates(state, first)

    second = policy(tr("sys_os_shell", _FAIL, state, request_arguments=args))
    assert second["result"] == "ALLOW"
    diagnostic = second.get("data")
    assert isinstance(diagnostic, str)
    assert _DEAD_ROUTE_DIAGNOSTIC in diagnostic
    assert "sys_os_shell" in diagnostic
    assert _FAIL in diagnostic
    assert _DEAD_ROUTE_DIAGNOSTIC in second.get("reason", "")
    state = _apply_updates(state, second)
    assert _args_hash("sys_os_shell", args) in state[_DEAD_ROUTE_BLOCKED_KEY]

    third = policy(tc("sys_os_shell", args, state))
    assert third["result"] == "DENY"
    assert _DEAD_ROUTE_DIAGNOSTIC in third.get("reason", "")


def test_identical_calls_with_a_success_do_not_escalate() -> None:
    """(b) Success-repetition keeps the old ASK behaviour; no dead-route.

    Two identical calls where at least one succeeded must not inject
    the diagnostic or DENY. Only consecutive *failures* of the same
    route trigger escalation.
    """
    policy = detect_loop(escalate_dead_routes=True)
    args = {"command": "cat /missing"}
    state: dict = {}

    failed = policy(tr("sys_os_shell", _FAIL, state, request_arguments=args))
    assert failed["result"] == "ALLOW"
    state = _apply_updates(state, failed)

    succeeded = policy(tr("sys_os_shell", _OK, state, request_arguments=args))
    assert succeeded["result"] == "ALLOW"
    assert succeeded.get("data") is None
    assert _DEAD_ROUTE_DIAGNOSTIC not in str(succeeded.get("reason", ""))
    state = _apply_updates(state, succeeded)
    assert not state.get(_DEAD_ROUTE_BLOCKED_KEY)

    # Two identical *tool_calls* (below the historical threshold=3)
    # remain ALLOW even with the flag on, because one result succeeded.
    first_call = policy(tc("sys_os_shell", args, state))
    assert first_call["result"] == "ALLOW"
    state = _apply_updates(state, first_call)
    second_call = policy(tc("sys_os_shell", args, state))
    assert second_call["result"] == "ALLOW"
    assert second_call.get("result") != "DENY"


def test_default_detect_loop_config_is_unchanged() -> None:
    """(c) Default factory config matches the historical ASK-on-repeat detector.

    ``escalate_dead_routes`` is off, ``window``/``threshold`` stay 10/3,
    two failed results do not escalate, and the third identical
    ``tool_call`` still ASKs regardless of success or failure.
    """
    sig = inspect.signature(detect_loop)
    assert sig.parameters["window"].default == 10
    assert sig.parameters["threshold"].default == 3
    assert sig.parameters["escalate_dead_routes"].default is False
    assert sig.parameters["dead_route_threshold"].default == 2

    policy = detect_loop()
    args = {"command": "cat /missing"}
    state: dict = {}

    first_fail = policy(tr("sys_os_shell", _FAIL, state, request_arguments=args))
    assert first_fail["result"] == "ALLOW"
    assert first_fail.get("data") is None
    assert first_fail.get("state_updates") in (None, [])
    state = _apply_updates(state, first_fail)

    second_fail = policy(tr("sys_os_shell", _FAIL, state, request_arguments=args))
    assert second_fail["result"] == "ALLOW"
    assert second_fail.get("data") is None
    assert _DEAD_ROUTE_DIAGNOSTIC not in str(second_fail.get("reason", ""))
    assert second_fail.get("state_updates") in (None, [])

    # Historical ASK still fires on the third identical tool_call.
    h = _args_hash("sys_os_shell", args)
    ask = policy(tc("sys_os_shell", args, {_LOOP_STATE_KEY: [h, h]}))
    assert ask["result"] == "ASK"
    assert "retry loop" in ask["reason"]


def test_different_failure_signatures_do_not_escalate() -> None:
    """Two failures of the same call with different errors are not one route."""
    policy = detect_loop(escalate_dead_routes=True)
    args = {"command": "cat /missing"}
    state: dict = {}

    first = policy(tr("sys_os_shell", "Error: no such file", state, request_arguments=args))
    state = _apply_updates(state, first)
    second = policy(tr("sys_os_shell", "Error: permission denied", state, request_arguments=args))
    assert second["result"] == "ALLOW"
    assert second.get("data") is None
    assert not _apply_updates(state, second).get(_DEAD_ROUTE_BLOCKED_KEY)


def test_missing_request_data_injects_diagnostic() -> None:
    """Runner-shaped events (no request_data) still inject the diagnostic.

    ``evaluate_tool_result`` does not pass ``request_data``. Tool name
    comes from ``event["target"]``; arguments default to ``{}``. That
    is enough for the diagnostic on the second identical failure.
    Hard DENY on a later ``tool_call`` is *not* guaranteed here:
    ``evaluate_tool_call`` hashes the real non-empty arguments,
    which will not match the empty args-hash recorded from the
    result. Do not pair this path with ``tc(..., {})`` — that
    would mask the runner mismatch.
    """
    policy = detect_loop(escalate_dead_routes=True)
    state: dict = {}

    first = policy(tr("sys_os_shell", _FAIL, state))
    assert first["result"] == "ALLOW"
    assert first.get("data") is None
    state = _apply_updates(state, first)

    second = policy(tr("sys_os_shell", _FAIL, state))
    assert second["result"] == "ALLOW"
    diagnostic = second.get("data")
    assert isinstance(diagnostic, str)
    assert _DEAD_ROUTE_DIAGNOSTIC in diagnostic
    assert "sys_os_shell" in diagnostic
    assert _FAIL in diagnostic
    state = _apply_updates(state, second)

    # Real (non-empty) arguments, as evaluate_tool_call records them.
    third = policy(tc("sys_os_shell", {"command": "cat /missing"}, state))
    assert third["result"] != "DENY"


def test_intervening_other_route_does_not_reset_streak() -> None:
    """(b) A different tool's result between two identical failures is ignored.

    Streaks are per-(tool, args). Success *or* failure of another
    route must not drop this route's count back to 1.
    """
    policy = detect_loop(escalate_dead_routes=True)
    args = {"command": "cat /missing"}
    state: dict = {}

    first = policy(tr("sys_os_shell", _FAIL, state, request_arguments=args))
    assert first["result"] == "ALLOW"
    assert first.get("data") is None
    state = _apply_updates(state, first)

    other_ok = policy(tr("sys_os_read", _OK, state, request_arguments={"path": "/tmp/x"}))
    assert other_ok["result"] == "ALLOW"
    state = _apply_updates(state, other_ok)

    other_fail = policy(
        tr(
            "sys_os_read",
            "Error: permission denied",
            state,
            request_arguments={"path": "/tmp/y"},
        )
    )
    assert other_fail["result"] == "ALLOW"
    assert other_fail.get("data") is None
    state = _apply_updates(state, other_fail)

    second = policy(tr("sys_os_shell", _FAIL, state, request_arguments=args))
    assert second["result"] == "ALLOW"
    diagnostic = second.get("data")
    assert isinstance(diagnostic, str)
    assert _DEAD_ROUTE_DIAGNOSTIC in diagnostic
    state = _apply_updates(state, second)
    assert _args_hash("sys_os_shell", args) in state[_DEAD_ROUTE_BLOCKED_KEY]


def test_request_data_args_key_is_accepted() -> None:
    """(c) Sub-agent delayed output stores arguments under ``args``.

    ``request_data["args"]`` must hash the same as ``arguments``.
    """
    policy = detect_loop(escalate_dead_routes=True)
    args = {"agent": "child", "title": "review"}
    state: dict = {}

    first_event = tr("sys_session_send", _FAIL, state)
    first_event["request_data"] = {"name": "sys_session_send", "args": args}
    first = policy(first_event)
    assert first["result"] == "ALLOW"
    assert first.get("data") is None
    state = _apply_updates(state, first)

    second_event = tr("sys_session_send", _FAIL, state)
    second_event["request_data"] = {"name": "sys_session_send", "args": args}
    second = policy(second_event)
    assert second["result"] == "ALLOW"
    diagnostic = second.get("data")
    assert isinstance(diagnostic, str)
    assert _DEAD_ROUTE_DIAGNOSTIC in diagnostic
    state = _apply_updates(state, second)
    assert _args_hash("sys_session_send", args) in state[_DEAD_ROUTE_BLOCKED_KEY]


def test_error_null_json_is_not_a_failure() -> None:
    """(d) ``{"error": null}`` / ``{"error": false}`` are not failures."""
    assert _is_failed_tool_result('{"error": null, "ok": true}') is False
    assert _is_failed_tool_result('{"error": false}') is False
    assert _is_failed_tool_result('{"error": "timeout"}') is True

    policy = detect_loop(escalate_dead_routes=True)
    payload = '{"error": null, "value": 1}'
    args = {"command": "status"}
    state: dict = {}

    first = policy(tr("sys_os_shell", payload, state, request_arguments=args))
    assert first["result"] == "ALLOW"
    state = _apply_updates(state, first)
    second = policy(tr("sys_os_shell", payload, state, request_arguments=args))
    assert second["result"] == "ALLOW"
    assert second.get("data") is None
    assert _DEAD_ROUTE_DIAGNOSTIC not in str(second.get("reason", ""))
    assert not _apply_updates(state, second).get(_DEAD_ROUTE_BLOCKED_KEY)
