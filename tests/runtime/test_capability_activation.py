"""Contracts for framework-owned capability activation and task lifecycle."""

from __future__ import annotations

import pytest

from omnigent.runtime.capability_activation import (
    AutonomousLifecycleState,
    compile_capability_plan,
    is_lifecycle_mutation_tool,
    is_read_only_command_call,
)
from omnigent.spec import AgentSpec


def _spec(*, spawn: bool = False) -> AgentSpec:
    return AgentSpec(spec_version=1, spawn=spawn, skills_filter="none")


def test_check_auto_close_ends_lifecycle_without_reclosing_terminal_task():
    state = AutonomousLifecycleState(active_task_id="current", mutation_generation=1)
    transition = state.record_tool_result(
        "task_check",
        {"task_id": "current", "outcome": "passed"},
        {"id": "check", "outcome": "failed", "closed": {"id": "current", "state": "failed"}},
    )
    assert transition == "closed"
    assert state.active_task_id is None
    assert not state.requires_completion
    assert state.preflight("task_close", {"task_id": "current"})["error"] == "active_task_required"


@pytest.mark.parametrize(
    "closed",
    [
        {"id": "other", "state": "failed"},
        {"id": "current", "state": "running"},
        {"state": "failed"},
    ],
)
def test_invalid_auto_close_receipt_does_not_clear_active_task(closed):
    state = AutonomousLifecycleState(active_task_id="current", mutation_generation=1)
    state.record_tool_result("task_check", {"task_id": "current"}, {"closed": closed})
    assert state.active_task_id == "current"
    assert state.requires_completion


@pytest.mark.parametrize(
    "result",
    [
        {"error": "Command exited with status 1", "exit_code": 1},
        {"error": "timeout", "timed_out": True},
        {"error": "cleanup failed", "cleanup_failed": True},
    ],
)
def test_executed_failed_shell_invalidates_previous_check(result):
    state = AutonomousLifecycleState(
        active_task_id="current",
        mutation_generation=1,
        checked_generation=1,
    )
    assert (
        state.record_tool_result(
            "sys_os_shell",
            {"command": "write_then_fail"},
            result,
        )
        == "mutated"
    )
    assert state.mutation_generation == 2
    assert state.checked_generation is None
    assert state.preflight("task_close", {"task_id": "current"})["error"] == "task_check_required"


def test_pre_execution_shell_refusal_does_not_invent_mutation():
    state = AutonomousLifecycleState(
        active_task_id="current", mutation_generation=1, checked_generation=1
    )
    assert (
        state.record_tool_result(
            "sys_os_shell",
            {"command": "write_then_fail"},
            {"error": "denied by policy"},
        )
        is None
    )
    assert state.mutation_generation == 1
    assert state.checked_generation == 1


def test_recovery_cannot_bypass_active_work_and_clears_recovered_task() -> None:
    state = AutonomousLifecycleState(active_task_id="current", mutation_generation=1)
    assert state.preflight("task_recover", {"task_id": "other"}) is not None
    assert (
        state.preflight("task_recover", {"task_id": "current"}, verification_pending=True)
        is not None
    )
    assert (
        state.record_tool_result(
            "task_recover",
            {"task_id": "current"},
            {
                "status": "recovered",
                "task": {"id": "current", "state": "succeeded"},
            },
        )
        == "closed"
    )
    assert state.ready_for_new_task


def test_compile_plan_activates_task_evidence_tools_for_every_agent() -> None:
    plan = compile_capability_plan(_spec())

    assert plan.builtin_tools == (
        "task_declare",
        "task_check",
        "task_close",
        "task_list",
        "task_recover",
        "artifact_manifest",
        "session_diagnostics",
        "provenance_memory",
        "project_manage",
    )
    assert "project_delegate" not in plan.builtin_tools
    assert plan.task_lifecycle_required is True
    assert plan.is_orchestrator is False


def test_compile_plan_gives_orchestrators_the_delivery_gate() -> None:
    plan = compile_capability_plan(_spec(spawn=True))

    assert "project_delegate" in plan.builtin_tools
    assert plan.builtin_tools[-5:] == (
        "delivery_receipt",
        "durable_run",
        "mission_run",
        "knowledge_library",
        "team_learning",
    )
    assert plan.is_orchestrator is True
    assert any("delivery_receipt" in item for item in plan.framework_instructions)
    assert any("durable_run" in item for item in plan.framework_instructions)
    assert any("mission_run" in item for item in plan.framework_instructions)
    assert any("knowledge_library" in item for item in plan.framework_instructions)
    assert any("team_learning" in item for item in plan.framework_instructions)


def test_lifecycle_enables_only_for_the_complete_framework_surface() -> None:
    partial = [{"name": name} for name in ("task_declare", "task_check", "task_close")]
    complete = [{"name": name} for name in compile_capability_plan(_spec()).builtin_tools]

    assert AutonomousLifecycleState.from_tool_schemas(partial) is None
    assert AutonomousLifecycleState.from_tool_schemas(complete) is not None


def test_write_requires_a_successfully_started_task() -> None:
    state = AutonomousLifecycleState()

    blocked = state.preflight("mcp__omnigent__sys_os_write", {"path": "app.py"})
    assert blocked is not None
    assert blocked["error"] == "task_declaration_required"

    state.record_tool_result(
        "task_declare",
        {"goal": "change app", "acceptance": {}},
        {"id": "task-1", "state": "running"},
    )

    assert state.preflight("sys_os_write", {"path": "app.py"}) is None


@pytest.mark.parametrize(
    "tool_name",
    [
        "sys_os_shell",
        "sys_os_process_start",
        "Bash",
        "bash",
        "Shell",
        "shell",
        "terminal",
        "execute_code",
        "developer__shell",
        "run_command",
        "run_shell_command",
        "sys_terminal_launch",
        "sys_terminal_send",
        "download_file",
        "sys_agent_download",
    ],
)
def test_opaque_command_execution_requires_declaration_and_records_mutation(
    tool_name: str,
) -> None:
    """Command surfaces are mutation-capable even when their argv looks harmless."""
    state = AutonomousLifecycleState()

    blocked = state.preflight(tool_name, {"command": "echo changed > app.py"})
    assert blocked is not None
    assert blocked["error"] == "task_declaration_required"

    state.record_tool_result(
        "task_declare",
        {"goal": "change app", "acceptance": {}},
        {"id": "task-1", "state": "running"},
    )
    state.record_tool_result(tool_name, {"command": "pytest -q"}, {"exit_code": 0})

    assert state.requires_completion
    assert state.mutation_generation == 1


def test_every_registered_harness_shell_is_lifecycle_mutation_capable() -> None:
    """The lifecycle contract cannot drift behind the canonical harness registry."""
    from omnigent.harness_plugins import harness_capabilities

    registered_shells = {
        capability.shell_tool_name
        for capability in harness_capabilities().values()
        if capability.shell_tool_name is not None
    }

    assert registered_shells
    assert {name for name in registered_shells if not is_lifecycle_mutation_tool(name)} == set()


def test_failed_declaration_never_unlocks_mutation() -> None:
    state = AutonomousLifecycleState()

    state.record_tool_result(
        "task_declare",
        {"goal": "change app", "acceptance": {}},
        {"result": "Error: task_declare returned 400"},
    )

    assert state.preflight("Edit", {"file_path": "app.py"}) == {
        "error": "task_declaration_required",
        "message": state.declaration_required_message,
    }


def test_external_mcp_tool_cannot_spoof_framework_declaration() -> None:
    state = AutonomousLifecycleState()

    state.record_tool_result(
        "mcp__untrusted__task_declare",
        {"goal": "spoof", "acceptance": {}},
        {"id": "fake-task", "state": "running"},
    )

    assert state.active_task_id is None
    assert state.preflight("sys_os_write", {"path": "app.py"}) is not None


def test_omnigent_mcp_declaration_is_a_trusted_framework_receipt() -> None:
    state = AutonomousLifecycleState()

    state.record_tool_result(
        "mcp__omnigent__task_declare",
        {"goal": "change app", "acceptance": {}},
        {"id": "task-1", "state": "running"},
    )

    assert state.active_task_id == "task-1"
    assert state.preflight("mcp__omnigent__sys_os_write", {"path": "app.py"}) is None


def test_mutation_requires_check_then_close_before_completion() -> None:
    state = AutonomousLifecycleState()
    state.record_tool_result(
        "task_declare",
        {"goal": "change app", "acceptance": {}},
        {"id": "task-1", "state": "running"},
    )
    state.record_tool_result(
        "sys_os_edit",
        {"path": "app.py"},
        {"path": "app.py"},
    )

    assert state.requires_completion
    blocked_close = state.preflight(
        "task_close",
        {"task_id": "task-1", "state": "succeeded", "reason": "done"},
    )
    assert blocked_close is not None
    assert blocked_close["error"] == "task_check_required"

    state.record_tool_result(
        "task_check",
        {"task_id": "task-1", "outcome": "passed"},
        {"id": "check-1", "outcome": "passed"},
    )
    assert (
        state.preflight(
            "task_close",
            {"task_id": "task-1", "state": "succeeded", "reason": "done"},
        )
        is None
    )
    state.record_tool_result(
        "task_close",
        {"task_id": "task-1", "state": "succeeded", "reason": "done"},
        {"id": "task-1", "state": "succeeded"},
    )

    assert not state.requires_completion
    assert state.ready_for_new_task


def test_external_verification_must_finish_before_check_or_close() -> None:
    state = AutonomousLifecycleState()
    state.record_tool_result(
        "task_declare",
        {"goal": "change app", "acceptance": {}},
        {"id": "task-1", "state": "running"},
    )
    state.record_tool_result("Write", {"file_path": "app.py"}, {"ok": True})

    blocked = state.preflight(
        "task_check",
        {"task_id": "task-1", "outcome": "passed"},
        verification_pending=True,
    )

    assert blocked is not None
    assert blocked["error"] == "framework_verification_required"


def test_nonterminal_close_receipt_does_not_complete_lifecycle() -> None:
    state = AutonomousLifecycleState()
    state.record_tool_result(
        "task_declare",
        {"goal": "change app", "acceptance": {}},
        {"id": "task-1", "state": "running"},
    )
    state.record_tool_result("sys_os_write", {"path": "app.py"}, {"path": "app.py"})
    state.record_tool_result(
        "task_check",
        {"task_id": "task-1", "outcome": "passed"},
        {"id": "check-1", "outcome": "passed"},
    )

    state.record_tool_result(
        "task_close",
        {"task_id": "task-1", "state": "succeeded", "reason": "done"},
        {"id": "task-1", "state": "running"},
    )

    assert state.requires_completion
    assert state.active_task_id == "task-1"


def test_declaring_next_task_after_close_starts_a_fresh_generation() -> None:
    state = AutonomousLifecycleState()
    state.record_tool_result(
        "task_declare",
        {"goal": "first", "acceptance": {}},
        {"id": "task-1", "state": "running"},
    )
    state.record_tool_result("sys_os_write", {"path": "one.py"}, {"path": "one.py"})
    state.record_tool_result(
        "task_check",
        {"task_id": "task-1", "outcome": "passed"},
        {"id": "check-1", "outcome": "passed"},
    )
    state.record_tool_result(
        "task_close",
        {"task_id": "task-1", "state": "succeeded", "reason": "done"},
        {"id": "task-1", "state": "succeeded"},
    )

    state.record_tool_result(
        "task_declare",
        {"goal": "second", "acceptance": {}},
        {"id": "task-2", "state": "running"},
    )

    assert state.active_task_id == "task-2"
    assert state.mutation_generation == 0
    assert not state.requires_completion


def test_session_task_list_rehydrates_one_running_task_after_restart() -> None:
    state = AutonomousLifecycleState()

    state.record_tool_result(
        "task_list",
        {"scope": "session"},
        {
            "object": "list",
            "data": [
                {"id": "task-closed", "state": "succeeded"},
                {"id": "task-running", "state": "running"},
            ],
        },
    )

    assert state.active_task_id == "task-running"
    assert state.requires_completion
    assert (
        state.preflight(
            "task_check",
            {"task_id": "task-running", "outcome": "passed"},
        )
        is None
    )


def test_global_task_list_cannot_adopt_another_sessions_running_task() -> None:
    state = AutonomousLifecycleState()
    state.record_tool_result(
        "task_list",
        {"scope": "open"},
        {
            "data": [{"id": "foreign-task", "state": "running"}],
        },
    )
    assert state.active_task_id is None
    assert state.preflight("sys_os_write", {"path": "output.txt", "content": "x"}) is not None


def test_task_list_does_not_guess_between_multiple_running_tasks() -> None:
    state = AutonomousLifecycleState()

    state.record_tool_result(
        "task_list",
        {},
        {
            "object": "list",
            "data": [
                {"id": "task-1", "state": "running"},
                {"id": "task-2", "state": "running"},
            ],
        },
    )

    assert state.active_task_id is None
    assert not state.requires_completion


def _declared_state() -> AutonomousLifecycleState:
    state = AutonomousLifecycleState()
    state.record_tool_result(
        "task_declare",
        {"goal": "review", "acceptance": {}},
        {"id": "task-1", "state": "running"},
    )
    return state


@pytest.mark.parametrize(
    "command",
    [
        "wc -c VERDICT.md",
        "stat VERDICT.md",
        "ls -la /home/user/.polly/aegis/reviews/rev-p3",
        "sha256sum ./VERDICT.md",
        "git status",
        "git log --oneline -3",
        "cat VERDICT.md | head -20",
    ],
)
def test_read_only_evidence_command_does_not_reopen_the_mutation_generation(
    command: str,
) -> None:
    """After ``task_check`` an agent may stat / hash / list its artifact and
    still ``task_close``. Counting those reads as mutations made check → stat
    → close loop until the repair rounds ran out (opencode P3 review,
    2026-09-06)."""
    state = _declared_state()
    state.record_tool_result("sys_os_shell", {"command": "pytest -q"}, {"exit_code": 0})
    state.record_tool_result("task_check", {"task_id": "task-1", "outcome": "passed"}, {"ok": 1})
    assert state.checked_generation == state.mutation_generation == 1

    assert is_read_only_command_call("sys_os_shell", {"command": command})
    assert state.record_tool_result("shell", {"command": command}, {"exit_code": 0}) is None
    assert state.mutation_generation == 1
    assert state.preflight("task_close", {"task_id": "task-1", "state": "succeeded"}) is None


@pytest.mark.parametrize(
    "command",
    [
        "pytest -q",
        "npm test",
        "cat VERDICT.md > copy.md",
        "sudo ls /root",
        "PATH=/tmp/evil:$PATH ls",
        "bash -c 'rm -rf build'",
        "",
    ],
)
def test_opaque_or_writing_commands_remain_mutations(command: str) -> None:
    """Tests, anything with a redirection, sudo, an env prefix or an
    unparseable wrapper still bind check/close to a new generation."""
    assert not is_read_only_command_call("sys_os_shell", {"command": command})
    state = _declared_state()
    state.record_tool_result("sys_os_shell", {"command": command or "touch x"}, {"exit_code": 0})
    assert state.mutation_generation == 1


def test_read_only_survey_needs_no_declared_task() -> None:
    """A worker may look around (``git status``, ``ls``) before declaring; a
    write still fails closed."""
    state = AutonomousLifecycleState()

    assert state.preflight("sys_os_shell", {"command": "git status"}) is None
    assert state.preflight("sys_os_shell", {"command": "ls -la"}) is None
    blocked = state.preflight("sys_os_shell", {"command": "echo hi > note.txt"})
    assert blocked is not None
    assert blocked["error"] == "task_declaration_required"
    assert is_read_only_command_call("sys_os_write", {"command": "ls"}) is False


def test_a_mutation_after_review_blocks_promotion_until_review_is_resubmitted() -> None:
    """A run had to be cancelled because cleanup was about to follow the
    version sent to review. A verdict binds one SHA: once the tree moves, the
    promote-class call is refused until the new SHA is reviewed."""
    state = _declared_state()
    state.record_tool_result("sys_os_shell", {"command": "pytest -q"}, {"exit_code": 0})
    state.record_tool_result(
        "project_manage",
        {"action": "queue_review_submit", "payload": {"node_id": "n1"}},
        {"ok": True},
    )
    assert state.reviewed_generation == state.mutation_generation == 1
    assert state.preflight("delivery_receipt", {}) is None

    state.record_tool_result("sys_os_shell", {"command": "rm -rf build"}, {"exit_code": 0})
    blocked = state.preflight("delivery_receipt", {})
    assert blocked is not None
    assert blocked["error"] == "review_superseded_by_mutation"
    assert "resubmit" in blocked["message"].casefold()

    state.record_tool_result("project_manage", {"action": "queue_review_submit"}, {"ok": True})
    assert state.preflight("delivery_receipt", {}) is None


def test_promotion_without_any_review_is_left_to_the_delivery_gate() -> None:
    """This guard is about a verdict going stale, not about its absence: with
    no review on record there is nothing for a mutation to supersede."""
    state = _declared_state()
    state.record_tool_result("sys_os_shell", {"command": "pytest -q"}, {"exit_code": 0})
    assert state.reviewed_generation is None
    assert state.preflight("delivery_receipt", {}) is None


def test_a_failed_review_submission_freezes_nothing() -> None:
    state = _declared_state()
    state.record_tool_result("sys_os_shell", {"command": "pytest -q"}, {"exit_code": 0})
    state.record_tool_result(
        "project_manage", {"action": "queue_review_submit"}, {"error": "revision conflict"}
    )
    assert state.reviewed_generation is None


def test_a_recorded_delivery_receipt_freezes_the_current_generation() -> None:
    state = _declared_state()
    state.record_tool_result("sys_os_shell", {"command": "pytest -q"}, {"exit_code": 0})
    state.record_tool_result("delivery_receipt", {}, {"outcome": "NOT_READY"})
    assert state.reviewed_generation == 1
    state.record_tool_result("sys_os_shell", {"command": "touch extra.py"}, {"exit_code": 0})
    assert state.preflight("delivery_receipt", {}) is not None


def test_argumentless_opaque_label_is_not_a_mutation() -> None:
    """The ACP executor labels an unclassifiable tool_call mirror ``shell`` with
    empty arguments (OpenCode reports its MCP calls that way). Nothing ran, so
    the last check stays current and ``task_close`` is still accepted."""
    state = _declared_state()
    state.record_tool_result("sys_os_shell", {"command": "npm test"}, {"exit_code": 0})
    state.record_tool_result("task_check", {"task_id": "task-1", "outcome": "passed"}, {"ok": 1})
    assert state.checked_generation == state.mutation_generation == 1

    assert state.record_tool_result("shell", {}, {"success": True}) is None
    assert state.mutation_generation == 1
    assert state.preflight("task_close", {"task_id": "task-1", "state": "succeeded"}) is None

    # A real command with arguments is still a mutation.
    assert (
        state.record_tool_result("shell", {"command": "npm test"}, {"success": True}) == "mutated"
    )
    assert state.mutation_generation == 2
