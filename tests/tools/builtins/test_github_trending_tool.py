"""Tests for the github_trending builtin tool."""

from __future__ import annotations

import json

import httpx
import pytest

from omnigent.tools.base import ToolContext
from omnigent.tools.builtins import get_builtin_tool
from omnigent.tools.builtins import github_trending as _gt_module
from omnigent.tools.builtins.github_trending import GithubTrendingTool

_CTX = ToolContext(task_id="task_1", agent_id="ag_1")

# The real helper, captured before the autouse fixture patches the module name.
_REAL_GH_CLI_TOKEN = _gt_module._gh_cli_token


@pytest.fixture(autouse=True)
def _no_ambient_tokens(monkeypatch) -> None:
    for var in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    # Neutralise the gh-CLI fallback by default so tests stay hermetic (no
    # shelling out to a real gh); tests that exercise it patch it explicitly.
    monkeypatch.setattr(_gt_module, "_gh_cli_token", lambda: None)


def _transport(items: list[dict[str, object]]) -> httpx.MockTransport:
    return httpx.MockTransport(lambda r: httpx.Response(200, json={"items": items}))


_ITEM: dict[str, object] = {
    "full_name": "acme/agentkit",
    "html_url": "https://github.com/acme/agentkit",
    "description": "Agent toolkit",
    "stargazers_count": 512,
    "language": "Python",
    "topics": ["ai", "agents"],
    "license": {"spdx_id": "Apache-2.0"},
    "created_at": "2026-08-20T00:00:00Z",
    "pushed_at": "2026-08-29T00:00:00Z",
    "archived": False,
}


class TestRegistry:
    def test_enablable_via_builtin_registry(self) -> None:
        tool = get_builtin_tool("github_trending")
        assert isinstance(tool, GithubTrendingTool)

    def test_schema_matches_name(self) -> None:
        tool = GithubTrendingTool()
        schema = tool.get_schema()
        assert schema["function"]["name"] == "github_trending"
        assert "days" in schema["function"]["parameters"]["properties"]


class TestInvoke:
    def test_returns_json_findings_and_warnings(self) -> None:
        tool = GithubTrendingTool(transport=_transport([_ITEM]))
        result = tool.invoke(json.dumps({"keywords": ["agents"], "limit": 5}), _CTX)
        payload = json.loads(result)
        assert payload["count"] == 1
        assert payload["findings"][0]["full_name"] == "acme/agentkit"
        assert payload["findings"][0]["license"] == "Apache-2.0"
        assert payload["warnings"] == []

    def test_defaults_used_when_no_arguments(self) -> None:
        tool = GithubTrendingTool(transport=_transport([]))
        payload = json.loads(tool.invoke("", _CTX))
        assert payload["count"] == 0
        assert payload["window_days"] > 0

    def test_config_token_wins_over_env(self, monkeypatch) -> None:
        monkeypatch.setenv("GITHUB_TOKEN", "env-token")
        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(200, json={"items": []})

        tool = GithubTrendingTool(
            config={"token": "config-token"}, transport=httpx.MockTransport(handler)
        )
        tool.invoke(json.dumps({"keywords": ["x"]}), _CTX)
        assert captured[0].headers["Authorization"] == "Bearer config-token"

    def test_copilot_token_env_convention_honored(self, monkeypatch) -> None:
        monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "copilot-token")
        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(200, json={"items": []})

        tool = GithubTrendingTool(transport=httpx.MockTransport(handler))
        tool.invoke(json.dumps({"keywords": ["x"]}), _CTX)
        assert captured[0].headers["Authorization"] == "Bearer copilot-token"

    def test_all_keywords_failing_becomes_error_string(self) -> None:
        transport = httpx.MockTransport(lambda r: httpx.Response(403, json={}))
        tool = GithubTrendingTool(transport=transport)
        result = tool.invoke(json.dumps({"keywords": ["x"]}), _CTX)
        assert result.startswith("ERROR:")
        assert "rate limit" in result

    def test_bool_and_bad_argument_types_rejected(self) -> None:
        tool = GithubTrendingTool(transport=_transport([]))
        assert tool.invoke(json.dumps({"days": True}), _CTX).startswith("ERROR:")
        assert tool.invoke(json.dumps({"days": "seven"}), _CTX).startswith("ERROR:")
        assert tool.invoke(json.dumps({"keywords": [1]}), _CTX).startswith("ERROR:")

    def test_out_of_range_ints_clamped_not_crashing(self) -> None:
        tool = GithubTrendingTool(transport=_transport([]))
        payload = json.loads(tool.invoke(json.dumps({"days": 10_000_000, "limit": 999}), _CTX))
        assert payload["window_days"] <= 3650

    def test_keyword_count_capped(self) -> None:
        tool = GithubTrendingTool(transport=_transport([]))
        result = tool.invoke(json.dumps({"keywords": [f"k{i}" for i in range(9)]}), _CTX)
        assert result.startswith("ERROR:")
        assert "at most" in result

    def test_unexpected_exception_becomes_error_string(self, monkeypatch) -> None:
        import omnigent.tools.builtins.github_trending as tool_module

        def boom(**_: object) -> None:
            raise AttributeError("surprise")

        monkeypatch.setattr(tool_module, "fetch_trending", boom)
        tool = GithubTrendingTool(transport=_transport([]))
        result = tool.invoke("", _CTX)
        assert result.startswith("ERROR: unexpected AttributeError")


class TestGhCliTokenFallback:
    def test_gh_token_used_when_no_env(self, monkeypatch) -> None:
        monkeypatch.setattr(_gt_module, "_gh_cli_token", lambda: "gh-cli-token")
        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(200, json={"items": []})

        tool = GithubTrendingTool(transport=httpx.MockTransport(handler))
        tool.invoke(json.dumps({"keywords": ["x"]}), _CTX)
        assert captured[0].headers["Authorization"] == "Bearer gh-cli-token"

    def test_env_token_wins_over_gh_cli(self, monkeypatch) -> None:
        monkeypatch.setenv("GH_TOKEN", "env-token")
        monkeypatch.setattr(_gt_module, "_gh_cli_token", lambda: "gh-cli-token")
        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(200, json={"items": []})

        tool = GithubTrendingTool(transport=httpx.MockTransport(handler))
        tool.invoke(json.dumps({"keywords": ["x"]}), _CTX)
        assert captured[0].headers["Authorization"] == "Bearer env-token"

    def test_no_token_stays_anonymous(self, monkeypatch) -> None:
        # Autouse fixture already forces _gh_cli_token -> None.
        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(200, json={"items": []})

        tool = GithubTrendingTool(transport=httpx.MockTransport(handler))
        tool.invoke(json.dumps({"keywords": ["x"]}), _CTX)
        assert "Authorization" not in captured[0].headers


class TestGhCliTokenHelper:
    def test_returns_none_when_gh_missing(self, monkeypatch) -> None:
        monkeypatch.setattr(_gt_module, "_find_gh", lambda: None)
        assert _REAL_GH_CLI_TOKEN() is None

    def test_parses_password_line(self, monkeypatch) -> None:
        monkeypatch.setattr(_gt_module, "_find_gh", lambda: "/usr/bin/gh")

        class _Proc:
            returncode = 0
            stdout = "protocol=https\nhost=github.com\nusername=x\npassword=ghp_secret\n"

        monkeypatch.setattr(_gt_module.subprocess, "run", lambda *a, **k: _Proc())
        assert _REAL_GH_CLI_TOKEN() == "ghp_secret"

    def test_nonzero_return_is_none(self, monkeypatch) -> None:
        monkeypatch.setattr(_gt_module, "_find_gh", lambda: "/usr/bin/gh")

        class _Proc:
            returncode = 1
            stdout = ""

        monkeypatch.setattr(_gt_module.subprocess, "run", lambda *a, **k: _Proc())
        assert _REAL_GH_CLI_TOKEN() is None

    def test_no_password_line_is_none(self, monkeypatch) -> None:
        monkeypatch.setattr(_gt_module, "_find_gh", lambda: "/usr/bin/gh")

        class _Proc:
            returncode = 0
            stdout = "protocol=https\nhost=github.com\n"

        monkeypatch.setattr(_gt_module.subprocess, "run", lambda *a, **k: _Proc())
        assert _REAL_GH_CLI_TOKEN() is None

    def test_subprocess_error_is_none(self, monkeypatch) -> None:
        monkeypatch.setattr(_gt_module, "_find_gh", lambda: "/usr/bin/gh")

        def _boom(*a, **k):
            raise OSError("no exec")

        monkeypatch.setattr(_gt_module.subprocess, "run", _boom)
        assert _REAL_GH_CLI_TOKEN() is None
