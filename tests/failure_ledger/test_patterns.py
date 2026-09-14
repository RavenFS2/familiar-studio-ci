"""Tests for the grounded failure-pattern layer."""

from __future__ import annotations

import pytest

from omnigent.failure_ledger.normalization import normalize_message
from omnigent.failure_ledger.patterns import (
    RETRY_AFTER_RESET,
    RETRY_NEVER,
    RETRY_NOW,
    RETRY_UNKNOWN,
    SURFACE_CREDENTIALS,
    SURFACE_HARNESS_CONCURRENCY,
    SURFACE_HARNESS_PROTOCOL,
    SURFACE_HARNESS_STARTUP,
    SURFACE_HARNESS_UNSUPPORTED,
    SURFACE_MODEL_ROUTING,
    SURFACE_PROVIDER_QUOTA,
    SURFACE_UNATTRIBUTED,
    SURFACE_WATCHDOG,
    UNMATCHED,
    PatternMatch,
    match_pattern,
    pattern_inventory,
)
from omnigent.runtime.failure_classification import FailureNature


def _match(raw: str) -> PatternMatch:
    return match_pattern(normalize_message(raw))


@pytest.mark.parametrize(
    ("raw", "surface", "retry"),
    [
        (
            "inner executor error: You've hit your session limit · resets 6:10pm (UTC)",
            SURFACE_PROVIDER_QUOTA,
            RETRY_AFTER_RESET,
        ),
        (
            "inner executor error: Agent is already processing. Specify streamingBehavior",
            SURFACE_HARNESS_CONCURRENCY,
            RETRY_NEVER,
        ),
        (
            "inner executor error: Codex native executor error: {'code': -32600, 'message': 'x'}",
            SURFACE_HARNESS_PROTOCOL,
            RETRY_NEVER,
        ),
        (
            "turn exceeded the 600s harness idle watchdog (no events for 600s)",
            SURFACE_WATCHDOG,
            RETRY_AFTER_RESET,
        ),
        (
            "turn exceeded the 3600s harness absolute watchdog (total turn duration cap)",
            SURFACE_WATCHDOG,
            RETRY_AFTER_RESET,
        ),
        (
            "inner executor error: Timeout waiting for ACP response",
            SURFACE_HARNESS_PROTOCOL,
            RETRY_NOW,
        ),
        (
            "inner executor error: Failed to authenticate: OAuth session expired",
            SURFACE_CREDENTIALS,
            RETRY_AFTER_RESET,
        ),
        (
            "inner executor error: Failed to refresh OAuth token: another process is refreshing",
            SURFACE_CREDENTIALS,
            RETRY_NOW,
        ),
        (
            "inner executor error: Codex native thread never started a thread (startup timed out)",
            SURFACE_HARNESS_STARTUP,
            RETRY_NOW,
        ),
        ("timed out during handshake", SURFACE_HARNESS_STARTUP, RETRY_NOW),
        (
            "inner executor error: There's an issue with the selected model (codex).",
            SURFACE_MODEL_ROUTING,
            RETRY_NEVER,
        ),
    ],
)
def test_observed_messages_are_attributed(raw: str, surface: str, retry: str) -> None:
    matched = _match(raw)
    assert matched.surface == surface
    assert matched.retry == retry
    assert matched.key


def test_quota_wall_gets_no_forced_nature() -> None:
    # A provider session limit is neither infra-transient (retrying now
    # fails for certain) nor a policy DENY. Forcing either would
    # mislead triage, so the hint stays open.
    assert _match("You've hit your session limit · resets 6:10pm").nature_hint is None


def test_model_unavailable_gets_no_forced_nature() -> None:
    assert _match("issue with the selected model (gpt)").nature_hint is None


def test_oauth_expiry_is_named_a_platform_refusal() -> None:
    # The classifier's own docstring assigns auth refusals to
    # PLATFORM_REFUSAL; it just cannot see one in a stored record.
    matched = _match("Failed to authenticate: OAuth session expired")
    assert matched.nature_hint is FailureNature.PLATFORM_REFUSAL


def test_transient_shaped_failures_are_hinted_transient() -> None:
    for raw in (
        "Timeout waiting for ACP response",
        "Upstream error from Nvidia: Service temporarily overloaded",
        "turn exceeded the 600s harness idle watchdog",
        "Failed to refresh OAuth token: another process is refreshing",
        "timed out during handshake",
    ):
        assert _match(raw).nature_hint is FailureNature.TRANSIENT, raw


def test_uninformative_messages_stay_unattributed() -> None:
    # "Internal error" and "ERROR" are real observed messages that say
    # nothing. Inventing a surface for them would be a lie with a
    # confidence tier attached.
    for raw in ("inner executor error: Internal error", "inner executor error: ERROR"):
        matched = _match(raw)
        assert matched.key == ""
        assert matched.surface == SURFACE_UNATTRIBUTED
        assert matched.retry == RETRY_UNKNOWN
        assert matched.nature_hint is None


def test_unmatched_sentinel_is_the_unattributed_shape() -> None:
    assert UNMATCHED.surface == SURFACE_UNATTRIBUTED
    assert UNMATCHED.retry == RETRY_UNKNOWN
    assert UNMATCHED.nature_hint is None
    assert UNMATCHED.key == ""


def test_non_string_input_is_a_programming_error() -> None:
    with pytest.raises(TypeError):
        match_pattern(None)  # type: ignore[arg-type]


def test_every_pattern_cites_a_real_observation() -> None:
    inventory = pattern_inventory()
    assert inventory, "the pattern set must not be empty"
    for key, surface, retry, grounded in inventory:
        assert key, "every pattern needs a key"
        assert surface != SURFACE_UNATTRIBUTED, f"{key} must attribute a surface"
        assert retry != RETRY_UNKNOWN, f"{key} must state a retry disposition"
        assert len(grounded) > 25, f"{key} has no real grounding message"


def test_pattern_keys_are_unique() -> None:
    keys = [item[0] for item in pattern_inventory()]
    assert len(keys) == len(set(keys))


# ── the desktop host's own failures ──────────────────────────────


@pytest.mark.parametrize(
    ("raw", "surface", "retry"),
    [
        (
            "Native Codex terminal (tmux/PTY) is not supported on Windows. Use an "
            "SDK-based harness (e.g. claude-sdk, cursor, copilot, or codex) for this "
            "agent, or run it on Linux/macOS.",
            SURFACE_HARNESS_UNSUPPORTED,
            RETRY_NEVER,
        ),
        (
            "Native Claude terminal (tmux/PTY) is not supported on Windows.",
            SURFACE_HARNESS_UNSUPPORTED,
            RETRY_NEVER,
        ),
        (
            "Claude SDK client connect timed out after 60s. CLI stderr tail: "
            "(no CLI stderr captured)",
            SURFACE_HARNESS_STARTUP,
            RETRY_NOW,
        ),
        (
            "inner executor error: Claude SDK provider authentication failed "
            "(authentication_failed, status=401). Check your Claude CLI login status",
            SURFACE_CREDENTIALS,
            RETRY_AFTER_RESET,
        ),
    ],
)
def test_desktop_host_failures_are_attributed(raw: str, surface: str, retry: str) -> None:
    match = _match(raw)
    assert (match.surface, match.retry) == (surface, retry)


def test_an_unsupported_harness_is_a_platform_refusal_not_an_attempt() -> None:
    # Nothing was ever dispatched: the platform declined to start the
    # harness on this host, and the fix is a roster change, not a retry.
    match = _match("Native OpenCode terminal (tmux/PTY) is not supported on Windows.")
    assert match.nature_hint is FailureNature.PLATFORM_REFUSAL
    assert match.surface != SURFACE_HARNESS_STARTUP


def test_messages_that_cannot_state_a_retry_stay_unattributed() -> None:
    # A bare exit code says nothing about whether a second attempt would
    # fare differently, and the pattern set refuses to guess.
    for raw in (
        "Claude SDK connect failed: Command failed with exit code 1 (exit code: 1)",
        "runner process exited with code 1 (log on host: /tmp/runner-x.log)",
    ):
        assert _match(raw) == UNMATCHED
