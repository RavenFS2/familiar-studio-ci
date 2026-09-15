"""Tests for rate-limit resilience in the trending scan.

Grounded in a live failure: two radar sweeps minutes apart burned the
GitHub search quota and the second one lost all ten keyword requests to
HTTP 403 with no pacing and no retry. A daily scheduled scan hits the
same wall, so the scanner has to pace itself and honor what the server
says about when to come back. Contract mirrors the litellm router
cooldown already ported in ``omnigent/orchestration/provider_cooldown``:
read the reset hint, wait only if the wait fits the budget, never spin.
"""

from __future__ import annotations

import json

import httpx
import pytest

from omnigent.research.github_trending import (
    GithubRateLimitError,
    GithubSearchError,
    fetch_trending,
)


def _repo(name: str, stars: int = 500) -> dict:
    return {
        "full_name": name,
        "html_url": f"https://github.com/{name}",
        "description": "x",
        "stargazers_count": stars,
        "language": "Python",
        "topics": [],
        "license": {"spdx_id": "MIT"},
        "created_at": "2026-08-20T00:00:00Z",
        "pushed_at": "2026-08-30T00:00:00Z",
        "archived": False,
    }


def _ok(name: str) -> httpx.Response:
    return httpx.Response(200, json={"items": [_repo(name)]})


def _limited(headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(
        403,
        headers=headers or {},
        content=json.dumps({"message": "rate limit exceeded"}).encode(),
    )


class _Recorder:
    """Injectable sleep that records waits instead of spending them."""

    def __init__(self) -> None:
        self.waits: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.waits.append(round(seconds, 3))


def _transport(responses: list[httpx.Response]) -> httpx.MockTransport:
    queue = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        return queue.pop(0) if queue else _ok("fallback/repo")

    return httpx.MockTransport(handler)


# ── pacing ───────────────────────────────────────────────────────────────────


def test_requests_are_paced_between_keywords() -> None:
    sleeper = _Recorder()
    scan = fetch_trending(
        keywords=["one", "two", "three"],
        transport=_transport([_ok("a/a"), _ok("b/b"), _ok("c/c")]),
        sleep=sleeper,
        min_interval_s=1.5,
    )
    assert len(scan.findings) == 3
    # Paced between keywords, not before the first one.
    assert sleeper.waits == [1.5, 1.5]


def test_pacing_can_be_disabled() -> None:
    sleeper = _Recorder()
    fetch_trending(
        keywords=["one", "two"],
        transport=_transport([_ok("a/a"), _ok("b/b")]),
        sleep=sleeper,
        min_interval_s=0,
    )
    assert sleeper.waits == []


def test_single_keyword_never_paces() -> None:
    sleeper = _Recorder()
    fetch_trending(
        keywords=["one"],
        transport=_transport([_ok("a/a")]),
        sleep=sleeper,
        min_interval_s=2,
    )
    assert sleeper.waits == []


# ── retry-after / reset handling ─────────────────────────────────────────────


def test_retry_after_seconds_is_honored_once() -> None:
    sleeper = _Recorder()
    scan = fetch_trending(
        keywords=["one"],
        transport=_transport([_limited({"Retry-After": "3"}), _ok("a/a")]),
        sleep=sleeper,
        min_interval_s=0,
    )
    assert [f.full_name for f in scan.findings] == ["a/a"]
    assert sleeper.waits == [3.0]
    assert scan.warnings == ()


def test_rate_limit_reset_header_is_honored() -> None:
    sleeper = _Recorder()
    scan = fetch_trending(
        keywords=["one"],
        transport=_transport([_limited({"X-RateLimit-Reset": "1800000060"}), _ok("a/a")]),
        sleep=sleeper,
        min_interval_s=0,
        wall_clock=lambda: 1800000000.0,
    )
    assert sleeper.waits == [60.0]
    assert [f.full_name for f in scan.findings] == ["a/a"]


def test_wait_longer_than_the_budget_is_not_taken() -> None:
    sleeper = _Recorder()
    scan = fetch_trending(
        keywords=["one", "two"],
        transport=_transport([_ok("a/a"), _limited({"Retry-After": "900"})]),
        sleep=sleeper,
        min_interval_s=0,
        max_rate_limit_wait_s=60,
    )
    # No wait spent, and the warning says what it would have cost.
    assert sleeper.waits == []
    assert scan.warnings
    assert "900" in scan.warnings[0]
    assert [f.full_name for f in scan.findings] == ["a/a"]


def test_a_second_rate_limit_is_not_retried_again() -> None:
    sleeper = _Recorder()
    scan = fetch_trending(
        keywords=["one", "two"],
        transport=_transport(
            [_ok("a/a"), _limited({"Retry-After": "1"}), _limited({"Retry-After": "1"})]
        ),
        sleep=sleeper,
        min_interval_s=0,
    )
    # Exactly one retry, then it gives up instead of spinning.
    assert sleeper.waits == [1.0]
    assert len(scan.warnings) == 1


def test_rate_limit_without_a_hint_becomes_a_warning() -> None:
    sleeper = _Recorder()
    scan = fetch_trending(
        keywords=["one", "two"],
        transport=_transport([_ok("a/a"), _limited()]),
        sleep=sleeper,
        min_interval_s=0,
    )
    assert sleeper.waits == []
    assert scan.warnings
    assert "rate limit" in scan.warnings[0].lower()


def test_partial_results_survive_one_limited_keyword() -> None:
    scan = fetch_trending(
        keywords=["one", "two"],
        transport=_transport([_ok("a/a"), _limited()]),
        sleep=_Recorder(),
        min_interval_s=0,
    )
    assert [f.full_name for f in scan.findings] == ["a/a"]
    assert len(scan.warnings) == 1


def test_every_keyword_limited_still_raises() -> None:
    with pytest.raises(GithubSearchError):
        fetch_trending(
            keywords=["one", "two"],
            transport=_transport([_limited(), _limited()]),
            sleep=_Recorder(),
            min_interval_s=0,
        )


def test_rate_limit_error_is_a_search_error() -> None:
    # Callers that already catch GithubSearchError keep working.
    assert issubclass(GithubRateLimitError, GithubSearchError)
    err = GithubRateLimitError("limited", retry_after_s=12.0)
    assert err.retry_after_s == 12.0


def test_malformed_retry_after_is_ignored_not_fatal() -> None:
    sleeper = _Recorder()
    scan = fetch_trending(
        keywords=["one", "two"],
        transport=_transport([_ok("a/a"), _limited({"Retry-After": "soon"})]),
        sleep=sleeper,
        min_interval_s=0,
    )
    assert sleeper.waits == []
    assert len(scan.warnings) == 1


def test_negative_pacing_is_rejected() -> None:
    with pytest.raises(ValueError):
        fetch_trending(keywords=["one"], transport=_transport([_ok("a/a")]), min_interval_s=-1)
