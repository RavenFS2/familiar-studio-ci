"""Focused contract tests for runner turn-error normalization."""

from __future__ import annotations

from omnigent.runner.app import _normalize_turn_error


def test_explicit_semantic_code_wins_over_legacy_exception_type() -> None:
    """Harness ``ErrorDetail.code`` must survive runner status publication."""

    assert _normalize_turn_error(
        {
            "code": "rate_limit_exceeded",
            "type": "RuntimeError",
            "message": "provider rate limit",
        }
    ) == {
        "code": "rate_limit_exceeded",
        "message": "provider rate limit",
    }


def test_legacy_type_remains_the_code_fallback() -> None:
    """Older producers that only send ``type`` keep their existing behavior."""

    assert _normalize_turn_error(
        {"type": "terminal_launch_failed", "message": "terminal unavailable"}
    ) == {
        "code": "terminal_launch_failed",
        "message": "terminal unavailable",
    }


def test_malformed_explicit_code_falls_back_to_legacy_type() -> None:
    """A malformed new field must not erase a valid legacy identifier."""

    assert _normalize_turn_error(
        {"code": 503, "type": "server_error", "message": "provider unavailable"}
    ) == {
        "code": "server_error",
        "message": "provider unavailable",
    }


def test_missing_identifiers_and_message_keep_generic_fallbacks() -> None:
    """The existing status-based message and generic code remain stable."""

    assert _normalize_turn_error({"code": "", "type": None, "status": 502}) == {
        "code": "runner_error",
        "message": "turn failed (status 502)",
    }


def test_provider_limit_in_the_generic_bucket_is_reclassified() -> None:
    """A session/usage-limit refusal is named for what it is, with the reset time."""

    message = "inner executor error: You've hit your session limit · resets 1:10pm (UTC)"
    assert _normalize_turn_error({"message": message}) == {
        "code": "provider_limit",
        "message": message,
        "resets_at": "13:10 UTC",
    }


def test_provider_limit_without_a_parseable_reset_has_no_resets_at() -> None:
    assert _normalize_turn_error({"type": "executor_error", "message": "usage limit reached"}) == {
        "code": "provider_limit",
        "message": "usage limit reached",
    }


def test_explicit_semantic_codes_are_never_reclassified_as_provider_limit() -> None:
    """Only the generic buckets are re-read; a harness that already named the failure wins."""

    assert _normalize_turn_error(
        {"code": "rate_limit_exceeded", "message": "You've hit your session limit"}
    ) == {"code": "rate_limit_exceeded", "message": "You've hit your session limit"}
