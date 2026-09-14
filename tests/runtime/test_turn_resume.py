"""Tests for the deterministic turn-resume planner (turn_resume.py).

The contract: completed calls replay their recorded outcome (any tier); an
interrupted SAFE call re-executes; an interrupted UNSAFE / NEEDS_RESOLUTION call
halts the plan for operator resolution; and the plan is resumable only when
nothing needs resolution.
"""

from __future__ import annotations

from omnigent.runtime.turn_resume import (
    RecordedCall,
    ResumeAction,
    plan_resume,
    plan_resume_from_items,
    recorded_calls_from_items,
)


def _call(cid: str, tool: str, completed: bool) -> RecordedCall:
    return RecordedCall(call_id=cid, tool=tool, completed=completed)


class TestPlanResume:
    def test_all_completed_is_resumable(self) -> None:
        plan = plan_resume(
            [
                _call("1", "sys_os_read", True),
                _call("2", "sys_os_write", True),  # completed → replay even though UNSAFE
                _call("3", "sys_os_shell", True),  # completed → replay (NEEDS_RESOLUTION tier)
            ]
        )
        assert plan.resumable is True
        assert plan.halt_at is None
        assert [s.action for s in plan.steps] == [ResumeAction.REPLAY_RECORDED] * 3

    def test_interrupted_safe_re_executes(self) -> None:
        plan = plan_resume(
            [
                _call("1", "sys_os_read", True),
                _call("2", "list_files", False),  # interrupted read → re-execute
            ]
        )
        assert plan.resumable is True
        assert plan.steps[-1].action is ResumeAction.RE_EXECUTE

    def test_interrupted_unsafe_halts(self) -> None:
        plan = plan_resume(
            [
                _call("1", "sys_os_read", True),
                _call("2", "sys_os_write", False),  # interrupted mutation → resolution
                _call("3", "sys_os_read", False),  # never reached
            ]
        )
        assert plan.resumable is False
        assert plan.halt_at == "2"
        assert plan.steps[-1].action is ResumeAction.NEEDS_RESOLUTION
        # The plan halts at the resolution point — step 3 is not planned.
        assert len(plan.steps) == 2

    def test_interrupted_shell_halts(self) -> None:
        plan = plan_resume([_call("1", "sys_os_shell", False)])
        assert plan.resumable is False
        assert plan.halt_at == "1"
        assert plan.steps[0].action is ResumeAction.NEEDS_RESOLUTION

    def test_unknown_tool_interrupted_halts(self) -> None:
        # Conservative default: an unrecognised interrupted tool needs resolution.
        plan = plan_resume([_call("1", "mystery_tool", False)])
        assert plan.resumable is False
        assert plan.steps[0].action is ResumeAction.NEEDS_RESOLUTION

    def test_empty_turn_is_trivially_resumable(self) -> None:
        plan = plan_resume([])
        assert plan.resumable is True
        assert plan.steps == ()

    def test_completed_after_interrupted_unsafe_not_reached(self) -> None:
        # Order matters: the halt is at the first interrupted unsafe call.
        plan = plan_resume(
            [
                _call("1", "list_files", False),  # safe re-exec
                _call("2", "sys_os_shell", False),  # halt here
                _call("3", "sys_os_read", True),  # not reached
            ]
        )
        assert [s.action for s in plan.steps] == [
            ResumeAction.RE_EXECUTE,
            ResumeAction.NEEDS_RESOLUTION,
        ]
        assert plan.halt_at == "2"


class TestParseItems:
    def test_pairs_call_and_output(self) -> None:
        items = [
            {"type": "message", "role": "user", "content": []},
            {"type": "function_call", "call_id": "a", "name": "sys_os_read"},
            {"type": "function_call_output", "call_id": "a", "output": "..."},
            {"type": "function_call", "call_id": "b", "name": "sys_os_write"},
        ]
        calls = recorded_calls_from_items(items)
        assert [(c.call_id, c.tool, c.completed) for c in calls] == [
            ("a", "sys_os_read", True),
            ("b", "sys_os_write", False),
        ]

    def test_ignores_non_call_items_and_dedupes(self) -> None:
        items = [
            {"type": "resource_event"},
            {"type": "function_call", "call_id": "a", "name": "list_files"},
            {"type": "function_call", "call_id": "a", "name": "list_files"},  # dup
            "not a dict",
        ]
        calls = recorded_calls_from_items(items)
        assert len(calls) == 1
        assert calls[0].call_id == "a"

    def test_plan_from_items_end_to_end(self) -> None:
        items = [
            {"type": "function_call", "call_id": "a", "name": "sys_os_read"},
            {"type": "function_call_output", "call_id": "a", "output": "x"},
            {"type": "function_call", "call_id": "b", "name": "sys_os_shell"},  # interrupted
        ]
        plan = plan_resume_from_items(items)
        assert plan.steps[0].action is ResumeAction.REPLAY_RECORDED
        assert plan.steps[1].action is ResumeAction.NEEDS_RESOLUTION
        assert plan.resumable is False

    def test_reused_call_id_never_completes_unsafe_ambiguous_call(self) -> None:
        items = [
            {"type": "function_call", "call_id": "same", "name": "sys_os_shell"},
            {"type": "function_call", "call_id": "same", "name": "sys_os_read"},
            {"type": "function_call_output", "call_id": "same", "output": "x"},
        ]

        plan = plan_resume_from_items(items)

        assert plan.resumable is False
        assert plan.steps[0].action is ResumeAction.NEEDS_RESOLUTION
