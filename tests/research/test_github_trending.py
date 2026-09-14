"""Tests for the GitHub trending scan (hermetic via MockTransport)."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import httpx
import pytest

from omnigent.research.github_trending import (
    GithubSearchError,
    fetch_trending,
)

_TODAY = date(2026, 8, 30)


def _item(full_name: str, stars: int, **overrides: Any) -> dict[str, Any]:
    """Build one GitHub search-response item."""
    base: dict[str, Any] = {
        "full_name": full_name,
        "html_url": f"https://github.com/{full_name}",
        "description": f"About {full_name}",
        "stargazers_count": stars,
        "language": "Python",
        "topics": ["ai"],
        "license": {"spdx_id": "MIT"},
        "created_at": "2026-08-20T00:00:00Z",
        "pushed_at": "2026-08-29T00:00:00Z",
        "archived": False,
    }
    base.update(overrides)
    return base


def _transport(handler_map: dict[str, list[dict[str, Any]]], seen: list[httpx.Request]):
    """MockTransport returning items keyed by the keyword prefix of ``q``."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        q = request.url.params.get("q", "")
        for keyword, items in handler_map.items():
            if q.startswith(keyword):
                return httpx.Response(200, json={"items": items})
        return httpx.Response(200, json={"items": []})

    return httpx.MockTransport(handler)


class TestQueryConstruction:
    def test_one_request_per_keyword_with_window_floor_and_archived(self) -> None:
        seen: list[httpx.Request] = []
        fetch_trending(
            min_interval_s=0,
            days=14,
            keywords=["llm", "mcp"],
            min_stars=100,
            today=_TODAY,
            transport=_transport({}, seen),
        )
        assert len(seen) == 2
        queries = [r.url.params.get("q") for r in seen]
        assert "llm created:>=2026-08-16 stars:>=100 archived:false is:public" in queries
        assert "mcp created:>=2026-08-16 stars:>=100 archived:false is:public" in queries
        for request in seen:
            assert request.url.params.get("sort") == "stars"
            assert "Authorization" not in request.headers
            assert request.headers["User-Agent"]

    def test_token_sent_as_bearer(self) -> None:
        seen: list[httpx.Request] = []
        fetch_trending(
            min_interval_s=0,
            keywords=["llm"],
            token="ghp_test",
            today=_TODAY,
            transport=_transport({}, seen),
        )
        assert seen[0].headers["Authorization"] == "Bearer ghp_test"

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"days": 0},
            {"days": 4000},
            {"limit": 0},
            {"keywords": ["  "]},
            {"keywords": ["llm stars:>1"]},
            {"keywords": ['"phrase"']},
            {"deadline_seconds": 0},
        ],
    )
    def test_invalid_inputs_rejected(self, kwargs: dict[str, Any]) -> None:
        with pytest.raises(ValueError):
            fetch_trending(
                min_interval_s=0,
                today=_TODAY,
                transport=httpx.MockTransport(lambda r: None),
                **kwargs,
            )


class TestMergeAndRanking:
    def test_dedupes_across_keywords_and_keeps_all_matches(self) -> None:
        transport = _transport(
            {
                "llm": [_item("a/hot", 900), _item("b/shared", 500)],
                "mcp": [_item("b/shared", 500), _item("c/small", 120)],
            },
            [],
        )
        scan = fetch_trending(
            min_interval_s=0, keywords=["llm", "mcp"], today=_TODAY, transport=transport
        )
        names = [f.full_name for f in scan.findings]
        assert names == ["a/hot", "b/shared", "c/small"]
        assert scan.findings[1].matched_keywords == ("llm", "mcp")
        assert scan.warnings == ()

    def test_limit_cuts_after_ranking(self) -> None:
        transport = _transport(
            {"llm": [_item("a/one", 100), _item("b/two", 300), _item("c/three", 200)]},
            [],
        )
        scan = fetch_trending(
            min_interval_s=0, keywords=["llm"], limit=2, today=_TODAY, transport=transport
        )
        assert [f.full_name for f in scan.findings] == ["b/two", "c/three"]

    def test_archived_and_null_star_items_survive_parsing(self) -> None:
        transport = _transport(
            {
                "llm": [
                    _item("a/dead", 999, archived=True),
                    _item("b/null-stars", 0, stargazers_count=None),
                    _item("c/live", 10),
                ]
            },
            [],
        )
        scan = fetch_trending(
            min_interval_s=0, keywords=["llm"], min_stars=1, today=_TODAY, transport=transport
        )
        names = [f.full_name for f in scan.findings]
        assert "a/dead" not in names
        assert {"b/null-stars", "c/live"} == set(names)

    def test_to_dict_is_json_serializable(self) -> None:
        transport = _transport({"llm": [_item("a/one", 100)]}, [])
        scan = fetch_trending(
            min_interval_s=0, keywords=["llm"], today=_TODAY, transport=transport
        )
        payload = json.dumps([f.to_dict() for f in scan.findings])
        assert "a/one" in payload


class TestErrorsAndPartialResults:
    def test_rate_limit_on_one_keyword_becomes_warning(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.params.get("q", "").startswith("bad"):
                return httpx.Response(403, json={})
            return httpx.Response(200, json={"items": [_item("a/one", 100)]})

        scan = fetch_trending(
            min_interval_s=0,
            keywords=["llm", "bad"],
            today=_TODAY,
            transport=httpx.MockTransport(handler),
        )
        assert [f.full_name for f in scan.findings] == ["a/one"]
        assert len(scan.warnings) == 1
        assert "rate limit" in scan.warnings[0]

    def test_all_keywords_failed_raises(self) -> None:
        transport = httpx.MockTransport(lambda r: httpx.Response(403, json={}))
        with pytest.raises(GithubSearchError, match="every keyword failed"):
            fetch_trending(min_interval_s=0, keywords=["llm"], today=_TODAY, transport=transport)

    def test_http_error_surfaces_status(self) -> None:
        transport = httpx.MockTransport(lambda r: httpx.Response(500, text="boom"))
        with pytest.raises(GithubSearchError, match="HTTP 500"):
            fetch_trending(min_interval_s=0, keywords=["llm"], today=_TODAY, transport=transport)

    @pytest.mark.parametrize("body", [{"nope": 1}, [1, 2, 3]], ids=["missing-items", "json-array"])
    def test_malformed_payload_rejected(self, body: Any) -> None:
        transport = httpx.MockTransport(lambda r: httpx.Response(200, json=body))
        with pytest.raises(GithubSearchError):
            fetch_trending(min_interval_s=0, keywords=["llm"], today=_TODAY, transport=transport)

    def test_network_failure_wrapped(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("no route", request=request)

        with pytest.raises(GithubSearchError, match="request failed"):
            fetch_trending(
                min_interval_s=0,
                keywords=["llm"],
                today=_TODAY,
                transport=httpx.MockTransport(handler),
            )

    def test_deadline_skips_remaining_keywords(self, monkeypatch) -> None:
        import omnigent.research.github_trending as gt

        clock = {"now": 0.0}

        def fake_monotonic() -> float:
            return clock["now"]

        def handler(request: httpx.Request) -> httpx.Response:
            clock["now"] += 10.0
            return httpx.Response(200, json={"items": [_item("a/one", 100)]})

        monkeypatch.setattr(gt.time, "monotonic", fake_monotonic)
        scan = fetch_trending(
            min_interval_s=0,
            keywords=["k1", "k2", "k3"],
            today=_TODAY,
            transport=httpx.MockTransport(handler),
            deadline_seconds=15.0,
        )
        assert len(scan.warnings) == 1
        assert "deadline" in scan.warnings[0]
