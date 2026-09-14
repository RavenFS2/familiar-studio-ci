"""Tests for the framework-owned solo K7 verification state machine.

Pins the existing evidence rules (exit 0 = pass, non-zero / non-int = fail,
new mutation invalidates old evidence) and the required-evidence marker:
an exit-0 verification whose output lacks the configured marker is a
FAILURE, not a pass. The marker exists because "exit 0" alone is exactly
how a gate passes while running nothing — a shard that collected zero
tests, a wrapper with `|| true` — the platform's own recorded failure
mode. Doctrine adapted from HKUDS/CLI-Anything (Apache-2.0) HARNESS.md
Phase 5: "Never trust that export worked because it exited 0."
"""

from __future__ import annotations

import pytest

from omnigent.runtime.solo_verification import (
    SOLO_VERIFICATION_COMMAND_ENV,
    SOLO_VERIFICATION_EXPECT_ENV,
    SoloVerificationState,
    solo_verification_framework_instructions,
)


def _state(command: str = "pytest -q", expect: str | None = None) -> SoloVerificationState:
    return SoloVerificationState(command=command, expect_pattern=expect)


# ── existing evidence rules (regression pins) ────────────────────────────────


def test_exit_zero_verifies_current_generation() -> None:
    state = _state()
    state.record_mutation()
    state.record_verification(exit_code=0, stdout="3 passed", stderr="")
    assert state.is_verified
    assert not state.requires_verification


def test_nonzero_exit_is_failure() -> None:
    state = _state()
    state.record_mutation()
    state.record_verification(exit_code=1, stdout="", stderr="boom")
    assert not state.is_verified
    assert state.requires_verification


def test_new_mutation_invalidates_old_evidence() -> None:
    state = _state()
    state.record_mutation()
    state.record_verification(exit_code=0, stdout="ok", stderr="")
    state.record_mutation()
    assert not state.is_verified


def test_non_integer_exit_code_is_failure() -> None:
    state = _state()
    state.record_mutation()
    state.record_tool_result({"stdout": "looks fine"})
    assert not state.is_verified
    assert state.last_evidence is not None
    assert state.last_evidence.exit_code == 1


# ── required-evidence marker (CLI-Anything doctrine) ─────────────────────────


def test_exit_zero_with_matching_marker_verifies() -> None:
    state = _state(expect=r"\d+ passed")
    state.record_mutation()
    state.record_verification(exit_code=0, stdout="12 passed in 0.4s", stderr="")
    assert state.is_verified


def test_exit_zero_without_marker_is_failure() -> None:
    # The exact "gate passes while running nothing" hole: clean exit, no
    # evidence of work in the output.
    state = _state(expect=r"\d+ passed")
    state.record_mutation()
    state.record_verification(exit_code=0, stdout="no tests ran", stderr="")
    assert not state.is_verified
    assert state.requires_verification


def test_marker_found_in_stderr_counts() -> None:
    # pytest and friends write summaries to either stream depending on
    # configuration — the marker must match the combined output.
    state = _state(expect=r"\d+ passed")
    state.record_mutation()
    state.record_verification(exit_code=0, stdout="", stderr="7 passed")
    assert state.is_verified


def test_marker_does_not_rescue_nonzero_exit() -> None:
    state = _state(expect=r"\d+ passed")
    state.record_mutation()
    state.record_verification(exit_code=2, stdout="5 passed, 1 failed", stderr="")
    assert not state.is_verified


def test_silent_pass_repair_message_names_the_marker() -> None:
    # repair_message must work for the exit-0-without-marker case (the old
    # guard raised unless exit_code != 0) and tell the agent WHY a clean
    # exit was rejected.
    state = _state(expect=r"\d+ passed")
    state.record_mutation()
    state.record_verification(exit_code=0, stdout="did nothing", stderr="")
    message = state.repair_message()
    assert "passed" in message["content"]  # the pattern itself is quoted
    assert "exit code 0" in message["content"]
    assert message["metadata"]["solo_verification_repair"] is True


def test_repair_message_still_requires_failed_evidence() -> None:
    state = _state(expect=r"\d+ passed")
    state.record_mutation()
    state.record_verification(exit_code=0, stdout="12 passed", stderr="")
    with pytest.raises(RuntimeError):
        state.repair_message()


def test_invalid_regex_falls_back_to_literal_substring() -> None:
    # A broken pattern must not crash session init (from_environment runs
    # during adapter construction) and must not silently disable the gate —
    # it degrades to literal substring matching.
    state = _state(expect="passed (")
    state.record_mutation()
    state.record_verification(exit_code=0, stdout="all passed (3 files)", stderr="")
    assert state.is_verified
    state.record_mutation()
    state.record_verification(exit_code=0, stdout="nothing to do", stderr="")
    assert not state.is_verified


# ── environment plumbing ─────────────────────────────────────────────────────


def test_from_environment_reads_expect_pattern(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(SOLO_VERIFICATION_COMMAND_ENV, "pytest -q")
    monkeypatch.setenv(SOLO_VERIFICATION_EXPECT_ENV, r"\d+ passed")
    state = SoloVerificationState.from_environment()
    assert state is not None
    assert state.expect_pattern == r"\d+ passed"


def test_from_environment_without_expect_disables_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(SOLO_VERIFICATION_COMMAND_ENV, "pytest -q")
    monkeypatch.delenv(SOLO_VERIFICATION_EXPECT_ENV, raising=False)
    state = SoloVerificationState.from_environment()
    assert state is not None
    assert state.expect_pattern is None


def test_framework_instructions_mention_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(SOLO_VERIFICATION_COMMAND_ENV, "pytest -q")
    monkeypatch.setenv(SOLO_VERIFICATION_EXPECT_ENV, r"\d+ passed")
    (instruction,) = solo_verification_framework_instructions()
    assert "pytest -q" in instruction
    assert r"\d+ passed" in instruction
