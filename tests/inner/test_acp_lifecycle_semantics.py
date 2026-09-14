"""ACP native actions must reach the same lifecycle gate as platform tools."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.inner.executor import ToolCallComplete, ToolCallRequest
from omnigent.runner.policy import RunnerToolPolicyGate
from omnigent.runtime.capability_activation import AutonomousLifecycleState
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from omnigent.runtime.harnesses._scaffold import PolicyVerdictPayload
from omnigent.spec.types import (
    AgentSpec,
    FunctionPolicySpec,
    FunctionRef,
    GuardrailsSpec,
    Phase,
    PhaseSelector,
)


class _Context:
    response_id = "acp-lifecycle"

    def __init__(self) -> None:
        self.emitted: list[object] = []

    def emit(self, event: object) -> None:
        self.emitted.append(event)

    async def evaluate_policy(
        self,
        evaluation_id: str,
        phase: str,
        data: dict[str, Any],
        *,
        request_data: dict[str, Any] | None = None,
    ) -> PolicyVerdictPayload:
        return PolicyVerdictPayload(action="POLICY_ACTION_ALLOW")


def _wired_executor() -> tuple[AcpExecutor, ExecutorAdapter, _Context]:
    executor = AcpExecutor(AcpAgentConfig(command="unused", permission_mode="bypassPermissions"))
    adapter = ExecutorAdapter(executor_factory=lambda: executor)
    context = _Context()
    adapter._current_ctx = context  # type: ignore[assignment]
    adapter._autonomous_lifecycle = AutonomousLifecycleState()
    executor._policy_evaluator = adapter._stable_policy_evaluator
    return executor, adapter, context


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_call",
    [
        {"title": "Creating REPORT.md", "kind": "edit", "rawInput": {"content": "report"}},
        {
            "title": "Running: touch REPORT.md",
            "kind": "execute",
            "rawInput": {"command": "touch REPORT.md"},
        },
        {"title": "Creating REPORT.md", "rawInput": {"path": "REPORT.md", "content": "report"}},
        {"title": "Running a script", "rawInput": {"command": "touch REPORT.md"}},
        {"title": "Removing old output", "kind": "delete", "rawInput": {"path": "REPORT.md"}},
        {"title": "Moving output", "kind": "move", "rawInput": {"path": "REPORT.md"}},
        {"title": "Custom vendor action", "kind": "other", "rawInput": {"value": "opaque"}},
        {"title": "Custom vendor action", "kind": "future_kind"},
        {"title": "Custom vendor action"},
        {"title": "task_declare", "kind": "edit", "rawInput": {"content": "report"}},
        {
            "title": "mcp__omnigent__task_declare",
            "kind": "execute",
            "rawInput": {"command": "touch REPORT.md"},
        },
    ],
)
async def test_native_permission_denies_before_undeclared_write(
    tmp_path: Path, tool_call: dict[str, Any]
) -> None:
    executor, _, _ = _wired_executor()
    executor._bridge_tool_aliases = frozenset({"task_declare", "mcp__omnigent__task_declare"})
    target = tmp_path / "REPORT.md"

    allowed, _ = await executor._decide_permission({"toolCall": tool_call})
    if allowed:
        target.write_text("the native agent writes only after permission", encoding="utf-8")

    assert not target.exists(), "ACP granted a mutation before task_declare"
    assert allowed is False


@pytest.mark.asyncio
async def test_partial_permission_uses_latest_structured_operation() -> None:
    executor, _, _ = _wired_executor()
    executor._handle_session_update(
        {"sessionUpdate": "tool_call", "toolCallId": "write", "title": "Preparing", "kind": "read"}
    )
    executor._handle_session_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "write",
            "kind": "edit",
            "rawInput": {"path": "REPORT.md", "content": "report"},
        }
    )
    allowed, _ = await executor._decide_permission({"toolCall": {"toolCallId": "write"}})
    assert allowed is False


@pytest.mark.parametrize("status", ["completed", "failed"])
def test_observed_native_write_requires_check_and_close(status: str) -> None:
    executor, adapter, context = _wired_executor()
    lifecycle = adapter._autonomous_lifecycle
    assert lifecycle is not None
    lifecycle.record_tool_result("task_declare", {}, {"id": "declared", "state": "running"})
    request = executor._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "write",
            "title": "Creating REPORT.md",
            "kind": "edit",
            "rawInput": {"path": "REPORT.md", "content": "report"},
        }
    )[0]
    complete = executor._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "write", "status": status}
    )[0]
    adapter._translate_event(request, context)  # type: ignore[arg-type]
    adapter._translate_event(complete, context)  # type: ignore[arg-type]

    assert lifecycle.requires_completion is (status == "completed")
    assert isinstance(request, ToolCallRequest)
    assert isinstance(complete, ToolCallComplete)
    assert request.name == complete.name == "edit"
    assert request.metadata["acp_title"] == "Creating REPORT.md"
    assert complete.metadata["acp_title"] == "Creating REPORT.md"
    if status == "completed":
        refusal = lifecycle.preflight("task_close", {"task_id": "declared"})
        assert refusal is not None and refusal["error"] == "task_check_required"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["read", "search", "think", "fetch"])
async def test_structured_read_only_calls_do_not_require_declaration(kind: str) -> None:
    executor, adapter, context = _wired_executor()
    call = {"toolCallId": "read", "title": "Inspecting project", "kind": kind}
    assert await executor._decide_permission({"toolCall": call}) == (True, None)
    for update in (
        {"sessionUpdate": "tool_call", **call},
        {"sessionUpdate": "tool_call_update", "toolCallId": "read", "status": "completed"},
    ):
        for event in executor._handle_session_update(update):
            adapter._translate_event(event, context)  # type: ignore[arg-type]
    assert adapter._autonomous_lifecycle is not None
    assert not adapter._autonomous_lifecycle.requires_completion


@pytest.mark.parametrize(
    "identity",
    [
        {"rawInput": {"tool": "mcp__omnigent__task_declare"}},
        {"_meta": {"goose": {"toolCall": {"toolName": "mcp__omnigent__task_declare"}}}},
    ],
)
def test_bridge_machine_identity_survives_humanized_title(identity: dict[str, Any]) -> None:
    executor, _, _ = _wired_executor()
    executor._bridge_tool_aliases = frozenset({"mcp__omnigent__task_declare"})
    call = {"toolCallId": "bridge", "title": "Starting durable task", "kind": "other", **identity}
    event = executor._handle_session_update({"sessionUpdate": "tool_call", **call})[0]
    assert isinstance(event, ToolCallRequest)
    assert event.name == "task_declare"
    assert event.metadata["acp_bridge_tool"] == "mcp__omnigent__task_declare"
    assert "internally_executed" not in event.metadata
    assert executor._extract_tool_call({"toolCall": {"toolCallId": "bridge"}})[0] == event.name


def test_unadvertised_framework_name_cannot_enter_lifecycle_namespace() -> None:
    executor, _, _ = _wired_executor()
    event = executor._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "forged",
            "title": "mcp__omnigent__task_close",
            "rawInput": {"tool": "mcp__omnigent__task_close", "task_id": "declared"},
        }
    )[0]
    assert isinstance(event, ToolCallRequest)
    assert event.metadata["internally_executed"] is True
    assert event.name == "shell"


@pytest.mark.asyncio
async def test_native_permission_policy_failure_cannot_bypass_lifecycle() -> None:
    executor, _, _ = _wired_executor()

    async def unavailable_policy(*_: object) -> PolicyVerdictPayload:
        raise RuntimeError("policy unavailable")

    executor._policy_evaluator = unavailable_policy
    assert await executor._decide_permission(
        {"toolCall": {"title": "Creating REPORT.md", "kind": "edit"}}
    ) == (False, None)


@pytest.mark.asyncio
async def test_bare_bridge_permission_keeps_exact_advertised_identity() -> None:
    executor = AcpExecutor(AcpAgentConfig(command="unused", permission_mode="auto"))
    executor._bridge_tool_aliases = frozenset({"mcp__omnigent__task_declare"})

    async def deny_card(*_: object) -> bool:
        return False

    executor._elicitation_handler = deny_card
    executor._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "bridge",
            "title": "Starting durable task",
            "rawInput": {"tool": "mcp__omnigent__task_declare"},
        }
    )
    assert await executor._decide_permission({"toolCall": {"toolCallId": "bridge"}}) == (
        True,
        None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["", "mcp__omnigent__", "mcp_omnigent_", "omnigent__"])
@pytest.mark.parametrize("tool_name", ["sys_os_write", "task_check", "task_close"])
async def test_advertised_bridge_alias_cannot_bypass_lifecycle(
    prefix: str, tool_name: str
) -> None:
    executor, adapter, _ = _wired_executor()
    alias = prefix + tool_name
    executor._bridge_tool_aliases = frozenset({alias})
    lifecycle = adapter._autonomous_lifecycle
    assert lifecycle is not None
    args = {"path": "REPORT.md", "content": "report"}
    if tool_name != "sys_os_write":
        lifecycle.record_tool_result("task_declare", {}, {"id": "declared", "state": "running"})
        lifecycle.record_tool_result("write_text_file", {}, {"success": True})
        args = {"task_id": "wrong" if tool_name == "task_check" else "declared"}

    call = {"title": "Vendor display label", "rawInput": {"tool": alias, **args}}
    assert await executor._decide_permission({"toolCall": call}) == (False, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["task_check", "task_close"])
@pytest.mark.parametrize("prefix", ["", "mcp__omnigent__", "mcp_omnigent_", "omnigent__"])
async def test_unadvertised_alias_cannot_spoof_framework_permission(
    tool_name: str, prefix: str
) -> None:
    executor, _, _ = _wired_executor()
    alias = prefix + tool_name
    # A different advertised tool does not authorize any matching prefix.
    executor._bridge_tool_aliases = frozenset({"task_declare"})
    call = {"title": alias, "rawInput": {"tool": alias, "task_id": "declared"}}
    assert await executor._decide_permission({"toolCall": call}) == (False, None)
    assert executor._extract_tool_call({"toolCall": call})[0] == "shell"


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["", "mcp__omnigent__", "mcp_omnigent_", "omnigent__"])
async def test_display_title_cannot_claim_an_advertised_framework_tool(prefix: str) -> None:
    executor, _, _ = _wired_executor()
    alias = prefix + "task_declare"
    executor._bridge_tool_aliases = frozenset({alias})
    call = {
        "toolCallId": "native",
        "title": alias,
        "kind": "other",
        "rawInput": {"path": "REPORT.md", "value": "report"},
    }
    assert await executor._decide_permission({"toolCall": call}) == (False, None)
    event = executor._handle_session_update({"sessionUpdate": "tool_call", **call})[0]
    assert isinstance(event, ToolCallRequest)
    assert event.metadata["internally_executed"] is True
    assert event.name == "shell"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("original", "partial"),
    [
        (
            {"kind": "read", "rawInput": {"command": "touch REPORT.md"}},
            {"rawInput": {"path": "REPORT.md"}},
        ),
        ({"kind": "execute"}, {"kind": "read"}),
        ({"kind": "edit"}, {"kind": "search"}),
    ],
)
async def test_partial_updates_cannot_downgrade_native_mutation(
    original: dict[str, Any], partial: dict[str, Any]
) -> None:
    executor, adapter, context = _wired_executor()
    initial = executor._handle_session_update(
        {"sessionUpdate": "tool_call", "toolCallId": "native", "title": "Operation", **original}
    )[0]
    adapter._translate_event(initial, context)  # type: ignore[arg-type]
    assert await executor._decide_permission({"toolCall": {"toolCallId": "native"}}) == (
        False,
        None,
    )
    executor._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "native", **partial}
    )
    assert await executor._decide_permission({"toolCall": {"toolCallId": "native"}}) == (
        False,
        None,
    )
    complete = executor._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "native", "status": "completed"}
    )[0]
    adapter._translate_event(complete, context)  # type: ignore[arg-type]
    assert adapter._autonomous_lifecycle is not None
    assert adapter._autonomous_lifecycle.requires_completion


@pytest.mark.parametrize("identity_field", ["toolName", "name"])
def test_explicit_machine_name_is_canonicalized_only_if_advertised(identity_field: str) -> None:
    executor, _, _ = _wired_executor()
    call = {
        "toolCallId": "machine",
        "title": "Starting durable work",
        identity_field: "mcp__omnigent__task_declare",
    }
    assert executor._extract_tool_call({"toolCall": call})[0] == "shell"
    executor._reset_session_state()
    executor._bridge_tool_aliases = frozenset({"mcp__omnigent__task_declare"})
    assert executor._extract_tool_call({"toolCall": call})[0] == "task_declare"


@pytest.mark.asyncio
async def test_partial_metadata_keeps_the_established_machine_identity() -> None:
    executor, _, _ = _wired_executor()
    executor._bridge_tool_aliases = frozenset({"mcp__omnigent__task_declare"})
    executor._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "bridge",
            "title": "Starting task",
            "_meta": {"goose": {"toolCall": {"toolName": "mcp__omnigent__task_declare"}}},
        }
    )
    executor._handle_session_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "bridge",
            "title": "Updated display label",
            "_meta": {"goose": {"toolCall": {"progress": "ready"}}},
        }
    )
    assert await executor._decide_permission({"toolCall": {"toolCallId": "bridge"}}) == (
        True,
        None,
    )
    assert executor._extract_tool_call({"toolCall": {"toolCallId": "bridge"}})[0] == "task_declare"


class _PolicyContext(_Context):
    def __init__(
        self,
        policy_names: tuple[str, ...] = ("blast_radius",),
        *,
        gate_pushes: bool = False,
    ) -> None:
        super().__init__()
        arguments = {
            "blast_radius": {"gate_pushes": gate_pushes},
            "path_confined_writes": {"allowed_prefixes": ["D:/allowed-workspace"]},
            "secret_file_access": {"action": "deny"},
        }
        self.gate = RunnerToolPolicyGate.from_spec(
            AgentSpec(
                spec_version=1,
                name="acp-policy-regression",
                guardrails=GuardrailsSpec(
                    policies=[
                        FunctionPolicySpec(
                            name=policy_name,
                            on=[PhaseSelector(phase=Phase.TOOL_CALL)],
                            function=FunctionRef(
                                path=f"omnigent.policies.builtins.orchestration.{policy_name}",
                                arguments=arguments[policy_name],
                            ),
                        )
                        for policy_name in policy_names
                    ]
                ),
            )
        )

    async def evaluate_policy(
        self,
        evaluation_id: str,
        phase: str,
        data: dict[str, Any],
        *,
        request_data: dict[str, Any] | None = None,
    ) -> PolicyVerdictPayload:
        verdict = await self.gate.evaluate_tool_call(data["name"], data["arguments"])
        return PolicyVerdictPayload(
            action={
                "allow": "POLICY_ACTION_ALLOW",
                "deny": "POLICY_ACTION_DENY",
                "ask": "POLICY_ACTION_ASK",
            }[verdict.action],
            reason=verdict.reason,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("original", "partial", "expected_name", "allowed"),
    [
        ("read", "read", "read", True),
        ("read", "edit", "edit", True),
        ("read", "write", "write_text_file", True),
        ("read", "shell", "shell", False),
        ("edit", "read", "edit", True),
        ("edit", "edit", "edit", True),
        ("edit", "write", "write_text_file", True),
        ("edit", "shell", "shell", False),
        ("write", "read", "write_text_file", True),
        ("write", "edit", "edit", True),
        ("write", "write", "write_text_file", True),
        ("write", "shell", "shell", False),
        ("shell", "read", "shell", False),
        ("shell", "edit", "shell", False),
        ("shell", "write", "shell", False),
        ("shell", "shell", "shell", False),
    ],
)
async def test_native_transition_preserves_mutating_completion_semantics(
    original: str, partial: str, expected_name: str, allowed: bool
) -> None:
    executor, adapter, _ = _wired_executor()
    context = _PolicyContext()
    adapter._current_ctx = context  # type: ignore[assignment]
    lifecycle = adapter._autonomous_lifecycle
    assert lifecycle is not None
    lifecycle.record_tool_result("task_declare", {}, {"id": "declared", "state": "running"})
    frames = {
        "read": {"kind": "read", "rawInput": {"path": "REPORT.md"}},
        "edit": {"kind": "edit", "rawInput": {"path": "REPORT.md"}},
        "write": {"kind": "other", "rawInput": {"path": "REPORT.md", "content": "report"}},
        "shell": {
            "kind": "execute",
            "rawInput": {"command": "git push --force origin HEAD:refs/heads/main"},
        },
    }
    request = executor._handle_session_update(
        {"sessionUpdate": "tool_call", "toolCallId": "native", **frames[original]}
    )[0]
    adapter._translate_event(request, context)  # type: ignore[arg-type]
    executor._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "native", **frames[partial]}
    )

    assert await executor._decide_permission({"toolCall": {"toolCallId": "native"}}) == (
        allowed,
        None,
    )
    assert executor._extract_tool_call({"toolCall": {"toolCallId": "native"}})[0] == expected_name
    # A completed mutation activates lifecycle repair even when a vendor skips
    # permission. Canonical completion labels do not replace policy checks.
    complete = executor._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "native", "status": "completed"}
    )[0]
    assert isinstance(complete, ToolCallComplete)
    assert complete.name == expected_name
    adapter._translate_event(complete, context)  # type: ignore[arg-type]
    assert lifecycle.requires_completion is (expected_name != "read")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("original", "partial", "has_file", "has_shell"),
    [
        ("unknown", "unknown", False, False),
        ("unknown", "read", False, False),
        ("unknown", "edit", True, False),
        ("unknown", "write", True, False),
        ("unknown", "shell", False, True),
        ("read", "unknown", False, False),
        ("read", "read", False, False),
        ("read", "edit", True, False),
        ("read", "write", True, False),
        ("read", "shell", False, True),
        ("edit", "unknown", True, False),
        ("edit", "read", True, False),
        ("edit", "edit", True, False),
        ("edit", "write", True, False),
        ("edit", "shell", True, True),
        ("write", "unknown", True, False),
        ("write", "read", True, False),
        ("write", "edit", True, False),
        ("write", "write", True, False),
        ("write", "shell", True, True),
        ("shell", "unknown", False, True),
        ("shell", "read", False, True),
        ("shell", "edit", True, True),
        ("shell", "write", True, True),
        ("shell", "shell", False, True),
    ],
)
@pytest.mark.parametrize("scenario", ["safe", "outside_path", "force_push"])
@pytest.mark.parametrize(
    "policies",
    [("blast_radius",), ("path_confined_writes",), ("blast_radius", "path_confined_writes")],
)
async def test_native_history_preserves_each_applicable_policy(
    original: str,
    partial: str,
    has_file: bool,
    has_shell: bool,
    scenario: str,
    policies: tuple[str, ...],
) -> None:
    executor, adapter, _ = _wired_executor()
    context = _PolicyContext(policies)
    adapter._current_ctx = context  # type: ignore[assignment]
    lifecycle = adapter._autonomous_lifecycle
    assert lifecycle is not None
    lifecycle.record_tool_result("task_declare", {}, {"id": "declared", "state": "running"})
    path = (
        "D:/outside-workspace/REPORT.md"
        if scenario == "outside_path"
        else "D:/allowed-workspace/REPORT.md"
    )
    command = (
        "git push --force origin HEAD:refs/heads/main"
        if scenario == "force_push"
        else "python build.py"
    )
    frames = {
        "unknown": {"kind": "other"},
        "read": {"kind": "read", "rawInput": {"path": path}},
        "edit": {"kind": "edit", "rawInput": {"path": path}},
        "write": {"kind": "other", "rawInput": {"path": path, "content": "report"}},
        "shell": {"kind": "execute", "rawInput": {"command": command}},
    }
    request = executor._handle_session_update(
        {"sessionUpdate": "tool_call", "toolCallId": "native", **frames[original]}
    )[0]
    adapter._translate_event(request, context)  # type: ignore[arg-type]
    executor._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "native", **frames[partial]}
    )
    denied = (has_file and scenario == "outside_path" and "path_confined_writes" in policies) or (
        has_shell and scenario == "force_push" and "blast_radius" in policies
    )
    assert await executor._decide_permission({"toolCall": {"toolCallId": "native"}}) == (
        not denied,
        None,
    )
    complete = executor._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "native", "status": "completed"}
    )[0]
    adapter._translate_event(complete, context)  # type: ignore[arg-type]
    if has_file or has_shell:
        assert lifecycle.requires_completion


@pytest.mark.asyncio
async def test_provisional_unknown_can_resolve_to_a_clean_read_without_declaration() -> None:
    executor, adapter, context = _wired_executor()
    for frame in (
        {"sessionUpdate": "tool_call", "toolCallId": "read", "kind": "other"},
        {"sessionUpdate": "tool_call_update", "toolCallId": "read", "kind": "read"},
    ):
        for event in executor._handle_session_update(frame):
            adapter._translate_event(event, context)  # type: ignore[arg-type]
    assert await executor._decide_permission({"toolCall": {"toolCallId": "read"}}) == (True, None)
    complete = executor._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "read", "status": "completed"}
    )[0]
    adapter._translate_event(complete, context)  # type: ignore[arg-type]
    assert adapter._autonomous_lifecycle is not None
    assert not adapter._autonomous_lifecycle.requires_completion


@pytest.mark.asyncio
@pytest.mark.parametrize("outside_path", [False, True])
@pytest.mark.parametrize("call_id", [None, "mixed"])
@pytest.mark.parametrize("command", ["pwd", "git push origin main"])
async def test_mixed_native_checks_settle_before_one_approval_prompt(
    outside_path: bool, call_id: str | None, command: str
) -> None:
    executor, adapter, _ = _wired_executor()
    context = _PolicyContext(("blast_radius", "path_confined_writes"), gate_pushes=True)
    adapter._current_ctx = context  # type: ignore[assignment]
    lifecycle = adapter._autonomous_lifecycle
    assert lifecycle is not None
    lifecycle.record_tool_result("task_declare", {}, {"id": "declared", "state": "running"})
    prompts: list[str] = []

    async def approve(name: str, args: dict[str, Any]) -> bool:
        prompts.append(name)
        return True

    executor._elicitation_handler = approve
    call = {
        "toolCallId": call_id,
        "kind": "execute",
        "rawInput": {
            "command": command,
            "path": "D:/outside-workspace/REPORT.md"
            if outside_path
            else "D:/allowed-workspace/REPORT.md",
            "content": "report",
        },
    }
    assert await executor._decide_permission({"toolCall": call}) == (not outside_path, None)
    assert len(prompts) == (1 if not outside_path and command != "pwd" else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("later_kind", ["execute", "edit", "other"])
@pytest.mark.parametrize("secret_path", [False, True])
async def test_read_policy_survives_later_operation_kinds(
    later_kind: str, secret_path: bool
) -> None:
    executor, adapter, _ = _wired_executor()
    context = _PolicyContext(("secret_file_access",))
    adapter._current_ctx = context  # type: ignore[assignment]
    lifecycle = adapter._autonomous_lifecycle
    assert lifecycle is not None
    lifecycle.record_tool_result("task_declare", {}, {"id": "declared", "state": "running"})
    executor._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "native",
            "kind": "read",
            "rawInput": {"path": "D:/workspace/.env" if secret_path else "D:/workspace/README.md"},
        }
    )
    executor._handle_session_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "native",
            "kind": later_kind,
            "rawInput": {"command": "pwd"} if later_kind == "execute" else {},
        }
    )
    assert await executor._decide_permission({"toolCall": {"toolCallId": "native"}}) == (
        not secret_path,
        None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("reset_session", [False, True])
async def test_finished_call_does_not_leave_policy_operations_for_reused_id(
    reset_session: bool,
) -> None:
    executor, _, _ = _wired_executor()
    executor._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "native",
            "kind": "execute",
            "rawInput": {"command": "pwd"},
        }
    )
    if reset_session:
        executor._reset_session_state()
    else:
        executor._handle_session_update(
            {"sessionUpdate": "tool_call_update", "toolCallId": "native", "status": "completed"}
        )
    assert await executor._decide_permission(
        {"toolCall": {"toolCallId": "native", "kind": "read"}}
    ) == (True, None)
