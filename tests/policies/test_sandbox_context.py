"""The session's sandbox posture reaches function policies through the event context."""

from __future__ import annotations

from types import SimpleNamespace

from omnigent.policies.function import _build_event
from omnigent.policies.sandbox_context import confines_writes, sandbox_context
from omnigent.policies.types import EvaluationContext, Phase


def test_sandbox_context_summarizes_the_agent_os_env() -> None:
    assert sandbox_context(None) == {"type": "none", "confines_writes": False}
    assert sandbox_context(SimpleNamespace(sandbox=None)) == {
        "type": "none",
        "confines_writes": False,
    }
    assert sandbox_context(SimpleNamespace(sandbox=SimpleNamespace(type="none"))) == {
        "type": "none",
        "confines_writes": False,
    }
    assert sandbox_context(SimpleNamespace(sandbox=SimpleNamespace(type="linux_bwrap"))) == {
        "type": "linux_bwrap",
        "confines_writes": True,
    }
    assert sandbox_context(SimpleNamespace(sandbox=SimpleNamespace(type="darwin_seatbelt")))[
        "confines_writes"
    ]
    assert not sandbox_context(SimpleNamespace(sandbox=SimpleNamespace(type="caller_process")))[
        "confines_writes"
    ]


def test_confines_writes_reads_only_an_explicit_true() -> None:
    assert confines_writes({"sandbox": {"type": "linux_bwrap", "confines_writes": True}})
    assert not confines_writes({"sandbox": {"type": "linux_bwrap", "confines_writes": "yes"}})
    assert not confines_writes({"sandbox": {"type": "linux_bwrap"}})
    assert not confines_writes({"sandbox": {}})
    assert not confines_writes({})
    assert not confines_writes(None)
    assert not confines_writes("linux_bwrap")


def test_build_event_carries_the_sandbox_posture() -> None:
    ctx = EvaluationContext(
        phase=Phase.TOOL_CALL,
        content={"name": "sys_os_shell", "arguments": {"command": "python x.py"}},
        tool_name="sys_os_shell",
        sandbox={"type": "linux_bwrap", "confines_writes": True},
    )
    event = _build_event(ctx)
    assert event["context"]["sandbox"] == {"type": "linux_bwrap", "confines_writes": True}
    bare = _build_event(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            content={"name": "sys_os_shell", "arguments": {}},
            tool_name="sys_os_shell",
        )
    )
    assert bare["context"]["sandbox"] == {}
