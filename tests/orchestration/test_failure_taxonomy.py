"""Whose failure was it? (remediation item 15)

Every sample below is the shape of a failure this platform recorded, or
the error text of a tool it runs. The point of the axis is that only the
first group may be read as "the work is wrong".
"""

from __future__ import annotations

import pytest

from omnigent.orchestration.failure_taxonomy import (
    ENVIRONMENT,
    EXTERNAL,
    FAILURE_CLASSES,
    HARNESS,
    PRODUCT,
    UNKNOWN,
    classify_failure,
)


def _command(**detail: object) -> dict:
    base = {
        "command": "pytest -q",
        "expected_exit_code": 0,
        "exit_code": 1,
        "timed_out": False,
        "stdout_head": "",
        "stdout_tail": "",
        "stderr_head": "",
        "stderr_tail": "",
    }
    base.update(detail)
    return base


@pytest.mark.parametrize(
    "detail",
    [
        _command(stdout_tail="1 failed, 240 passed in 12.4s"),
        _command(exit_code=2, stderr_tail="AssertionError: expected 3, got 4"),
        _command(stdout_tail="error  no-unused-vars  src/app.ts:12"),
        {"path": "report.md", "exists": False, "reason": "artifact does not exist"},
        {
            "path": "out.bin",
            "exists": True,
            "sha256": "a" * 64,
            "expected_sha256": "b" * 64,
            "reason": "sha256 mismatch",
        },
    ],
)
def test_a_check_that_ran_and_judged_the_work_is_product(detail: dict) -> None:
    assert classify_failure(detail).failure_class == PRODUCT


@pytest.mark.parametrize(
    "detail",
    [
        _command(stderr_tail="/usr/bin/bash: line 1: rg: command not found"),
        _command(stderr_tail="'pnpm' is not recognized as an internal or external command"),
        _command(stderr_tail="ModuleNotFoundError: No module named 'httpx'"),
        _command(stderr_tail="ImportError: cannot import name 'foo' from 'bar'"),
        _command(
            stderr_tail="Error: ENOENT: no such file or directory, open 'frontend/package.json'"
        ),
        _command(stderr_tail="PermissionError: [Errno 13] Permission denied: '/srv/app'"),
        _command(stderr_tail="OSError: [Errno 28] No space left on device"),
        _command(
            stderr_tail='doc: failed to determine GOROOT: exec: "go": executable file not found'
        ),
    ],
)
def test_a_machine_that_cannot_support_the_check_is_environment(detail: dict) -> None:
    """The three real incidents: a missing binary, a module that is not
    installed, and a file this checkout never had. None says the work is
    wrong, and all three used to read as product RED."""
    assert classify_failure(detail).failure_class == ENVIRONMENT


@pytest.mark.parametrize(
    "detail",
    [
        {"command": "pytest", "reason": "no OS environment"},
        {"command": "pytest", "reason": "shell execution failed: OSError: broken pipe"},
        _command(cleanup_failed=True, reason="command cleanup is not confirmed"),
        {"command": "pytest", "reason": "command produced no exit code"},
        {"command": "deploy", "reason": "policy evaluation unavailable: ConnectError"},
        {"path": "out.txt", "reason": "relative path with no session workspace"},
        {"path": "out.txt", "exists": True, "reason": "artifact unreadable: [Errno 13]"},
    ],
)
def test_the_platforms_own_machinery_breaking_is_harness(detail: dict) -> None:
    assert classify_failure(detail).failure_class == HARNESS


@pytest.mark.parametrize(
    "detail",
    [
        _command(stderr_tail="curl: (7) Failed to connect: Connection refused"),
        _command(stderr_tail="requests.exceptions.ConnectionError: [Errno ECONNRESET]"),
        _command(stderr_tail="getaddrinfo ENOTFOUND api.example.invalid"),
        _command(stderr_tail="Temporary failure in name resolution"),
        _command(stderr_tail="HTTP 503 Service Unavailable from the upstream route"),
        _command(stderr_tail="429 rate limit exceeded, retry after 60s"),
    ],
)
def test_something_off_this_machine_is_external(detail: dict) -> None:
    assert classify_failure(detail).failure_class == EXTERNAL


def test_a_harness_break_outranks_an_exit_code() -> None:
    """A command can write and then lose its cleanup: the exit code is real
    but the platform cannot vouch for what happened, so the harness class
    wins and the work is not blamed."""
    verdict = classify_failure(_command(exit_code=1, cleanup_failed=True))
    assert verdict.failure_class == HARNESS


def test_an_environment_gap_outranks_the_exit_code_it_caused() -> None:
    verdict = classify_failure(_command(exit_code=127, stderr_tail="pnpm: command not found"))
    assert verdict.failure_class == ENVIRONMENT
    assert "command not found" in (verdict.signal or "")
    assert verdict.field == "stderr_tail"


def test_a_timeout_stays_unknown() -> None:
    """Slow work, a loaded machine and a vanished route look identical from
    here; naming one of them would be a guess that costs somebody a replan."""
    assert classify_failure(_command(timed_out=True, exit_code=None)).failure_class == UNKNOWN


@pytest.mark.parametrize("detail", [None, {}, {"command": "x"}, "not a mapping", 7])
def test_an_unrecognized_failure_is_never_blamed_on_the_work(detail: object) -> None:
    assert classify_failure(detail).failure_class == UNKNOWN  # type: ignore[arg-type]


def test_the_verdict_carries_the_evidence_it_used() -> None:
    verdict = classify_failure(_command(stderr_tail="ModuleNotFoundError: No module named 'x'"))
    assert verdict.as_detail() == {
        "class": ENVIRONMENT,
        "signal": "stderr_tail: ModuleNotFoundError",
        "field": "stderr_tail",
    }


def test_every_class_is_declared() -> None:
    assert set(FAILURE_CLASSES) == {PRODUCT, ENVIRONMENT, HARNESS, EXTERNAL, UNKNOWN}
