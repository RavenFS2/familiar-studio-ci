"""A repeat must name the cause it answers (remediation item 7).

The incident these rules encode: a deploy failed with a 404 on the
external route, the agent changed the container's HEALTHCHECK, and the
second deploy returned the same 404 — a whole attempt spent on a change
that could not address what was observed.
"""

from __future__ import annotations

import pytest

from omnigent.orchestration.failure_signature import (
    CAUSE_LINKAGE_MISMATCH,
    CAUSE_LINKAGE_MISSING,
    MAX_CHANGE_CHARS,
    evaluate_repeat,
    failed_signatures,
    parse_cause_linkage,
    signature_of,
)
from omnigent.orchestration.failure_taxonomy import ENVIRONMENT, EXTERNAL, PRODUCT


def _detail(**extra: object) -> dict:
    base: dict = {
        "command": "bash deploy.sh",
        "exit_code": 1,
        "reason": "exit 1, expected 0",
        "failure_class": {"class": PRODUCT},
    }
    base.update(extra)
    return base


def test_the_same_failure_twice_has_one_signature() -> None:
    first = signature_of(_detail(reason="route /health returned 404 after 12.4s at 10:31:02"))
    second = signature_of(_detail(reason="route /health returned 404 after 9.1s at 11:04:55"))
    assert first is not None and first == second, "durations and clock times are not the cause"


def test_a_different_cause_has_a_different_signature() -> None:
    route = signature_of(_detail(reason="route returned 404", failure_class={"class": EXTERNAL}))
    missing = signature_of(
        _detail(reason="pnpm: command not found", failure_class={"class": ENVIRONMENT})
    )
    assert route != missing


def test_a_different_exit_code_or_command_is_a_different_cause() -> None:
    assert signature_of(_detail()) != signature_of(_detail(exit_code=2))
    assert signature_of(_detail()) != signature_of(_detail(command="bash rollback.sh"))


def test_a_detail_with_nothing_identifying_has_no_signature() -> None:
    """An unfingerprintable failure must not collide with every other one."""
    assert signature_of({}) is None
    assert signature_of(None) is None
    assert signature_of({"stdout_tail": "noise"}) is None


def test_a_first_attempt_answers_to_nothing() -> None:
    assert evaluate_repeat(previous_signature=None, previous_summary=None, detail={}).allowed


def test_a_repeat_without_a_stated_cause_is_refused_before_anything_runs() -> None:
    verdict = evaluate_repeat(
        previous_signature="abc123",
        previous_summary="route /health returned 404",
        detail={"note": "tried again"},
    )
    assert not verdict.allowed
    assert verdict.reason_code == CAUSE_LINKAGE_MISSING
    assert verdict.signature == "abc123"
    assert "abc123" in (verdict.message or "")
    assert "404" in (verdict.message or ""), "the caller can answer without another read"
    assert "no attempt has been spent" in (verdict.message or "")


def test_a_repeat_aimed_at_a_different_failure_is_refused() -> None:
    verdict = evaluate_repeat(
        previous_signature="abc123",
        previous_summary="route /health returned 404",
        detail={"cause_fix": {"addresses": "deadbeef", "change": "changed the HEALTHCHECK"}},
    )
    assert not verdict.allowed
    assert verdict.reason_code == CAUSE_LINKAGE_MISMATCH
    assert "deadbeef" in (verdict.message or "") and "abc123" in (verdict.message or "")


def test_a_repeat_that_names_the_recorded_cause_proceeds() -> None:
    verdict = evaluate_repeat(
        previous_signature="abc123",
        previous_summary="route /health returned 404",
        detail={
            "cause_fix": {
                "addresses": "abc123",
                "change": "published the route in the ingress; the container was always healthy",
            }
        },
    )
    assert verdict.allowed and verdict.signature == "abc123"


@pytest.mark.parametrize(
    "claim",
    [
        None,
        "abc123",
        {"addresses": "abc123"},
        {"change": "something"},
        {"addresses": "  ", "change": "x"},
        {"addresses": "abc123", "change": "   "},
        {"addresses": 7, "change": "x"},
    ],
)
def test_a_malformed_linkage_counts_as_absent(claim: object) -> None:
    assert parse_cause_linkage({"cause_fix": claim}) is None


def test_the_stated_change_is_bounded() -> None:
    linkage = parse_cause_linkage({"cause_fix": {"addresses": "a", "change": "x" * 5000}})
    assert linkage is not None and len(linkage.change) == MAX_CHANGE_CHARS


def test_only_failed_checks_from_earlier_attempts_count() -> None:
    checks = [
        {"attempt": 1, "outcome": "failed", "detail": _detail(reason="first cause")},
        {"attempt": 1, "outcome": "passed", "detail": _detail(reason="ignored")},
        {"attempt": 2, "outcome": "failed", "detail": _detail(reason="second cause")},
        {"attempt": 2, "outcome": "failed", "detail": {}},
    ]
    signatures = failed_signatures(checks, before_attempt=2)
    assert signatures == [signature_of(_detail(reason="first cause"))]
