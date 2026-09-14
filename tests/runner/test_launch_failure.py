"""Tests for the harness launch-failure classifier."""

from __future__ import annotations

import pytest

from omnigent.runner.launch_failure import (
    FailureDiagnosis,
    classify_terminal_failure,
    describe_failure_code,
)

# The tail Claude Code prints when refusing --dangerously-skip-permissions as
# root — the exact scenario a root container hits.
_ROOT_REFUSAL_OUTPUT = (
    "--dangerously-skip-permissions cannot be run with root privileges for security reasons"
)


def test_classifies_root_permission_failure() -> None:
    diagnosis = classify_terminal_failure(
        command="claude",
        exit_status=1,
        output=_ROOT_REFUSAL_OUTPUT,
    )
    assert diagnosis is not None
    assert diagnosis.title == "Claude Code can't run as root"
    assert "root" in diagnosis.cause.lower()
    assert diagnosis.remediation is not None
    assert "non-root" in diagnosis.remediation.lower()


def test_root_failure_survives_mid_word_truncation() -> None:
    # The pane snapshot may be clipped to "...for secuRITY REASONS" — the
    # matcher keys on "security reasons", which line-boundary trimming keeps.
    diagnosis = classify_terminal_failure(
        command="claude",
        exit_status=1,
        output="root privileges\nfor security reasons",
    )
    assert diagnosis is not None
    assert diagnosis.title == "Claude Code can't run as root"


@pytest.mark.parametrize(
    "output",
    [
        "Not logged in · Please run /login",
        "Error: Invalid API key",
        "authentication_error: 401 Unauthorized",
    ],
)
def test_classifies_auth_failure(output: str) -> None:
    diagnosis = classify_terminal_failure(command="codex", exit_status=1, output=output)
    assert diagnosis is not None
    assert diagnosis.title == "Agent isn't signed in"
    assert diagnosis.remediation is not None


def test_classifies_missing_binary_by_exit_code() -> None:
    diagnosis = classify_terminal_failure(command="qwen", exit_status=127, output="")
    assert diagnosis is not None
    assert diagnosis.title == "Agent command not found"


def test_classifies_missing_binary_by_output() -> None:
    diagnosis = classify_terminal_failure(
        command="qwen",
        exit_status=None,
        output="bash: qwen: command not found",
    )
    assert diagnosis is not None
    assert diagnosis.title == "Agent command not found"


def test_root_wins_over_generic_auth_when_both_markers_present() -> None:
    # Ordering guard: the root case also reads like a permission problem, so it
    # must be matched before any broader rule.
    diagnosis = classify_terminal_failure(
        command="claude",
        exit_status=1,
        output="not logged in\nroot privileges\nfor security reasons",
    )
    assert diagnosis is not None
    assert diagnosis.title == "Claude Code can't run as root"


def test_unclassified_failure_returns_none() -> None:
    assert (
        classify_terminal_failure(
            command="worker-cli",
            exit_status=1,
            output="startup failed\ncomplete setup first",
        )
        is None
    )


def test_none_inputs_do_not_raise() -> None:
    assert classify_terminal_failure(command=None, exit_status=None, output=None) is None


def test_command_path_is_matched_by_basename() -> None:
    # A full path shouldn't defeat the (currently command-agnostic) matchers.
    diagnosis = classify_terminal_failure(
        command="/usr/local/bin/claude",
        exit_status=1,
        output=_ROOT_REFUSAL_OUTPUT,
    )
    assert isinstance(diagnosis, FailureDiagnosis)


@pytest.mark.parametrize(
    ("code", "expected_substring"),
    [
        ("required_terminal_exited", "terminal exited"),
        ("terminal_launch_failed", "couldn't be started"),
        ("runner_error", "setting up the turn"),
        ("runner_disconnected", "host dropped"),
        ("connection_error", "connection"),
        ("context_length_exceeded", "context window"),
    ],
)
def test_describe_failure_code_known(code: str, expected_substring: str) -> None:
    description = describe_failure_code(code)
    assert description is not None
    assert expected_substring in description


@pytest.mark.parametrize("code", [None, "", "some_unknown_code"])
def test_describe_failure_code_unknown(code: str | None) -> None:
    assert describe_failure_code(code) is None


# --- provider session/usage-limit classification (dogfood F7, 2026-08-24) --------

from datetime import datetime, timezone  # noqa: E402

from omnigent.runner.launch_failure import (  # noqa: E402
    PROVIDER_LIMIT_CODE,
    PROVIDER_LIMIT_MAX_WAIT_SECONDS,
    classify_provider_limit,
    seconds_until_reset,
)


def test_provider_limit_parses_the_reset_clock_time() -> None:
    info = classify_provider_limit("You've hit your session limit · resets 1:10pm (UTC)")
    assert info is not None
    assert info.has_reset_time
    assert (info.resets_hour, info.resets_minute, info.resets_tz) == (13, 10, "UTC")
    assert info.resets_at == "13:10 UTC"


def test_provider_limit_without_reset_time_still_classifies() -> None:
    info = classify_provider_limit("usage limit reached, try again later")
    assert info is not None
    assert not info.has_reset_time
    assert info.resets_at == ""


def test_ordinary_failures_are_not_provider_limits() -> None:
    assert classify_provider_limit("connection reset by peer") is None
    assert classify_provider_limit("") is None
    assert classify_provider_limit(None) is None


def test_seconds_until_reset_is_bounded_and_rolls_over_midnight() -> None:
    info = classify_provider_limit("session limit · resets 1:10pm (UTC)")
    assert info is not None
    before = datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc)
    assert seconds_until_reset(info, before) == 70 * 60
    after = datetime(2026, 9, 2, 20, 0, tzinfo=timezone.utc)
    # Already past 13:10 today: the next occurrence is tomorrow, clamped to the ceiling.
    assert seconds_until_reset(info, after) == PROVIDER_LIMIT_MAX_WAIT_SECONDS
    unknown = classify_provider_limit("usage limit reached")
    assert unknown is not None
    assert seconds_until_reset(unknown, before) == PROVIDER_LIMIT_MAX_WAIT_SECONDS


def test_provider_limit_code_is_described() -> None:
    assert PROVIDER_LIMIT_CODE == "provider_limit"
    description = describe_failure_code(PROVIDER_LIMIT_CODE)
    assert description is not None and "limit" in description.lower()
