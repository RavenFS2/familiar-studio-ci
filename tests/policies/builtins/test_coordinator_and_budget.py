"""coordinator_only and runtime_budget policies (dogfood 2026-09-03 P2-8/P2-9)."""

from __future__ import annotations

from typing import Any

from omnigent.policies.builtins.orchestration import coordinator_only, runtime_budget


def _call(name: str, arguments: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": "tool_call",
        "data": {"name": name, "arguments": arguments or {}},
    }
    event.update(extra)
    return event


def test_coordinator_only_denies_mutations_and_non_read_shell() -> None:
    policy = coordinator_only(allow_tools=["delivery_receipt"])
    assert policy(_call("sys_os_write", {"path": "a", "content": "b"}), {})["result"] == "DENY"
    assert policy(_call("sys_os_edit", {"path": "a"}), {})["result"] == "DENY"
    assert (
        policy(_call("sys_os_process_start", {"command": "npm run dev"}), {})["result"] == "DENY"
    )
    denied = policy(_call("sys_os_shell", {"command": "rm -rf build"}), {})
    assert denied["result"] == "DENY" and "rm" in denied["reason"]
    assert policy(_call("sys_os_shell", {"command": "sudo ls"}), {})["result"] == "DENY"
    assert (
        policy(_call("sys_os_shell", {"command": "command bash -c 'rm -rf x'"}), {})["result"]
        == "DENY"
    )


def test_coordinator_only_allows_reads_dispatch_and_cli_lookups() -> None:
    policy = coordinator_only(allow_tools=["delivery_receipt"])
    assert policy(_call("sys_os_shell", {"command": "ls -la src"}), {})["result"] == "ALLOW"
    assert policy(_call("sys_os_shell", {"command": "git status"}), {})["result"] == "ALLOW"
    assert (
        policy(_call("sys_os_shell", {"command": "command -v claude codex || true"}), {})["result"]
        == "ALLOW"
    )
    assert (
        policy(_call("sys_session_send", {"agent": "codex", "args": "fix it"}), {})["result"]
        == "ALLOW"
    )
    assert policy(_call("delivery_receipt", {}), {})["result"] == "ALLOW"
    assert policy({"type": "tool_result", "data": {}}, {})["result"] == "ALLOW"


def test_runtime_budget_denies_everything_but_final_tools_after_a_breach() -> None:
    policy = runtime_budget(
        max_tool_calls_per_turn=10,
        max_turn_seconds=600,
        max_total_tokens=1_000_000,
        max_cost_usd=5.0,
        final_tools=["delivery_receipt", "sys_os_write"],
    )
    within = _call(
        "sys_os_shell",
        {"command": "ls"},
        session_state={"turn_tool_calls": 10, "turn_elapsed_s": 30},
    )
    assert policy(within, {})["result"] == "ALLOW"
    over_calls = _call("sys_os_shell", {"command": "ls"}, session_state={"turn_tool_calls": 11})
    verdict = policy(over_calls, {})
    assert verdict["result"] == "DENY" and "tool calls this turn 11 > 10" in verdict["reason"]
    over_time = _call("sys_os_read", {"path": "x"}, session_state={"turn_elapsed_s": 601})
    assert "turn wall time 601s > 600s" in policy(over_time, {})["reason"]
    over_tokens = _call(
        "sys_os_read",
        {"path": "x"},
        context={"usage": {"input_tokens": 900_000, "output_tokens": 200_000}},
    )
    assert "session tokens 1100000 > 1000000" in policy(over_tokens, {})["reason"]
    over_cost = _call("sys_os_read", {"path": "x"}, context={"usage": {"total_cost_usd": 5.5}})
    assert "session cost $5.50 > $5.00" in policy(over_cost, {})["reason"]
    # The final report still goes through.
    final = _call(
        "sys_os_write",
        {"path": "REPORT.md", "content": "..."},
        session_state={"turn_tool_calls": 99},
    )
    assert policy(final, {})["result"] == "ALLOW"
    assert (
        policy(_call("delivery_receipt", {}, session_state={"turn_tool_calls": 99}), {})["result"]
        == "ALLOW"
    )


def test_runtime_budget_is_a_no_op_without_signals_or_ceilings() -> None:
    assert runtime_budget()(_call("sys_os_shell", {"command": "ls"}), {})["result"] == "ALLOW"
    policy = runtime_budget(max_tool_calls_per_turn=1, action="ASK")
    assert policy(_call("sys_os_shell", {"command": "ls"}), {})["result"] == "ALLOW"
    assert (
        policy(_call("sys_os_shell", {"command": "ls"}, session_state={"turn_tool_calls": 2}), {})[
            "result"
        ]
        == "ASK"
    )


def test_coordinator_only_is_root_only_by_default() -> None:
    policy = coordinator_only()
    child = _call(
        "sys_os_write",
        {"path": "a", "content": "b"},
        context={"conversation": {"id": "c2", "root_id": "c1", "is_root": False}},
    )
    root = _call(
        "sys_os_write",
        {"path": "a", "content": "b"},
        context={"conversation": {"id": "c1", "root_id": "c1", "is_root": True}},
    )
    assert policy(child, {})["result"] == "ALLOW"
    assert policy(root, {})["result"] == "DENY"
    # No identity in the event: fail closed to the coordinator rule.
    assert policy(_call("sys_os_write", {"path": "a", "content": "b"}), {})["result"] == "DENY"
    everywhere = coordinator_only(root_only=False)
    assert everywhere(child, {})["result"] == "DENY"


def test_runtime_budget_counts_calls_and_clock_in_session_state() -> None:
    policy = runtime_budget(
        max_tool_calls=2, max_wall_seconds=3600, final_tools=["delivery_receipt"]
    )
    first = policy(_call("sys_os_shell", {"command": "ls"}), {})
    assert first["result"] == "ALLOW"
    updates = {u["key"]: u["value"] for u in first["state_updates"]}
    assert updates["runtime_budget.tool_calls"] == 1
    assert updates["runtime_budget.started_at"] > 0
    state = {
        "runtime_budget.tool_calls": 2,
        "runtime_budget.started_at": updates["runtime_budget.started_at"],
    }
    third = policy(_call("sys_os_shell", {"command": "ls"}, session_state=state), {})
    assert third["result"] == "DENY" and "tool calls this session 3 > 2" in third["reason"]
    assert {u["key"]: u["value"] for u in third["state_updates"]}["runtime_budget.tool_calls"] == 3
    # Final tools are counted but never denied.
    final = policy(_call("delivery_receipt", {}, session_state=state), {})
    assert final["result"] == "ALLOW" and final["state_updates"]
    # Wall clock breach from a stale start stamp.
    old = {"runtime_budget.tool_calls": 0, "runtime_budget.started_at": 1.0}
    late = policy(_call("sys_os_shell", {"command": "ls"}, session_state=old), {})
    assert late["result"] == "DENY" and "session wall time" in late["reason"]
