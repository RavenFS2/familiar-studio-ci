"""Tests for the tool replay-safety taxonomy (omnigent/runtime/replay_safety.py).

The contract: reads classify SAFE, mutations UNSAFE, unknowable-outcome tools
NEEDS_RESOLUTION, and — the load-bearing property — anything unrecognised
defaults to NEEDS_RESOLUTION so a resumer never blindly re-runs an unknown tool.
"""

from __future__ import annotations

import pytest

from omnigent.runtime import replay_safety as rs
from omnigent.runtime.replay_safety import ReplaySafety


class TestKnownClassifications:
    @pytest.mark.parametrize(
        "tool",
        [
            "sys_os_read",
            "list_files",
            "search_conversations",
            "sys_session_get_history",
            "web_fetch",
            "web_search",
            "github_trending",
            "hindsight_recall",
            "browser_snapshot",
        ],
    )
    def test_reads_are_safe(self, tool: str) -> None:
        assert rs.classify(tool).safety is ReplaySafety.SAFE
        assert rs.is_replay_safe(tool) is True

    @pytest.mark.parametrize(
        "tool",
        [
            "sys_os_write",
            "sys_os_edit",
            "memory_manage",
            "sys_add_policy",
            "sys_scheduled_task_create",
            "sys_session_create",
            "update_comment",
            "delivery_receipt",
            "browser_click",
        ],
    )
    def test_mutations_are_unsafe(self, tool: str) -> None:
        assert rs.classify(tool).safety is ReplaySafety.UNSAFE
        assert rs.is_replay_safe(tool) is False
        assert rs.requires_resolution(tool) is False

    @pytest.mark.parametrize(
        "tool",
        [
            "sys_os_shell",
            "upload_file",
            "download_file",
            "sys_session_send",
            "spawn",
            "sys_council_send",
        ],
    )
    def test_unknowable_outcomes_need_resolution(self, tool: str) -> None:
        assert rs.classify(tool).safety is ReplaySafety.NEEDS_RESOLUTION
        assert rs.requires_resolution(tool) is True
        assert rs.is_replay_safe(tool) is False


class TestConservativeDefault:
    def test_unknown_tool_defaults_to_needs_resolution(self) -> None:
        c = rs.classify("some_tool_that_does_not_exist")
        assert c.safety is rs.DEFAULT_SAFETY
        assert c.safety is ReplaySafety.NEEDS_RESOLUTION
        assert rs.is_replay_safe("some_tool_that_does_not_exist") is False
        assert rs.requires_resolution("some_tool_that_does_not_exist") is True

    def test_shell_is_never_safe(self) -> None:
        # The archetypal Jixu case: an interrupted arbitrary command.
        assert rs.is_replay_safe("sys_os_shell") is False


class TestRegistryIntegrity:
    def test_every_entry_has_a_rationale(self) -> None:
        for name, c in rs.classified_tools().items():
            assert c.rationale.strip(), f"{name} has no rationale"

    def test_registry_is_copied_not_shared(self) -> None:
        reg = rs.classified_tools()
        reg["injected"] = rs.ToolClassification(ReplaySafety.SAFE, "x")
        assert "injected" not in rs.classified_tools()

    def test_no_tool_is_both_read_and_write_shaped(self) -> None:
        # A sanity net: obvious write verbs must not be classified SAFE.
        for name, c in rs.classified_tools().items():
            if c.safety is ReplaySafety.SAFE:
                assert not any(
                    name.endswith(v) or f"_{v}_" in name
                    for v in ("write", "create", "delete", "update", "send")
                ), f"{name} looks mutating but is classified SAFE"
