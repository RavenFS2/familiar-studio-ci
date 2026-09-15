"""Source contract for GitHub Education capabilities in the fs-lead bundle."""

from __future__ import annotations

from pathlib import Path

import yaml

from omnigent.policies.builtins.github import github_policy
from omnigent.spec.parser import parse
from tests.policies.builtins.helpers import tool_call_event as tc

_REPO_ROOT = Path(__file__).resolve().parents[2]
_FS_LEAD_DIR = _REPO_ROOT / "examples" / "fs-lead"
_ALLOWED_REPO = "RavenFS2/familiar-studio-platform"


def test_fs_lead_github_mcp_is_pinned_root_only_and_read_only() -> None:
    """The root gets the bounded server; child workers inherit no credential."""
    spec = parse(_FS_LEAD_DIR, expand_env=False)
    github = next(server for server in spec.mcp_servers if server.name == "github")

    assert github.transport == "stdio"
    assert github.command == "docker"
    assert github.args == [
        "run",
        "-i",
        "--rm",
        "-e",
        "GITHUB_PERSONAL_ACCESS_TOKEN",
        "-e",
        "GITHUB_TOOLSETS",
        "-e",
        "GITHUB_READ_ONLY",
        "-e",
        "GITHUB_LOCKDOWN_MODE",
        "ghcr.io/github/github-mcp-server:v1.12.1",
    ]
    assert github.env == {
        "GITHUB_TOOLSETS": "context,repos,issues,pull_requests,actions",
        "GITHUB_READ_ONLY": "1",
        "GITHUB_LOCKDOWN_MODE": "1",
    }
    assert not any((_FS_LEAD_DIR / "agents").glob("*/tools/mcp/github.yaml"))


def test_fs_lead_github_policy_is_allowlisted_and_denies_writes() -> None:
    """Configured policy permits only one repo's reads and no writes."""
    raw = yaml.safe_load((_FS_LEAD_DIR / "config.yaml").read_text(encoding="utf-8"))
    args = raw["guardrails"]["policies"]["github_guard"]["function"]["arguments"]
    assert args == {
        "read_all": False,
        "read_repos": [_ALLOWED_REPO],
        "write_repos": [],
        "allow_destructive": False,
    }

    policy = github_policy(**args)
    allowed = policy(
        tc(
            "mcp__github__get_file_contents",
            {"owner": "RavenFS2", "repo": "familiar-studio-platform"},
        )
    )
    denied_read = policy(
        tc("mcp__github__get_file_contents", {"owner": "other", "repo": "private"})
    )
    denied_write = policy(
        tc(
            "mcp__github__create_issue",
            {"owner": "RavenFS2", "repo": "familiar-studio-platform"},
        )
    )

    assert allowed is None
    assert denied_read is not None and denied_read["result"] == "DENY"
    assert denied_write is not None and denied_write["result"] == "DENY"


def test_fs_lead_without_github_token_still_parses(monkeypatch) -> None:
    """An optional entitlement cannot make the root bundle unloadable."""
    monkeypatch.delenv("GITHUB_PERSONAL_ACCESS_TOKEN", raising=False)
    spec = parse(_FS_LEAD_DIR)
    assert any(server.name == "github" for server in spec.mcp_servers)


def test_fs_lead_capability_state_contract_is_honest() -> None:
    """Prompt and seed memory distinguish entitlement from live capability."""
    config = (_FS_LEAD_DIR / "config.yaml").read_text(encoding="utf-8")
    memory = (_FS_LEAD_DIR / "memory" / "MEMORY.md").read_text(encoding="utf-8")

    for text in (config, memory):
        for state in ("entitled", "configured", "live_verified", "unavailable"):
            assert state in text
        assert "2026-09-15" in text
        assert "source" in text.lower()
        assert "live_verified" in text
        assert "не означает live_verified" in text


def test_github_education_changed_files_contain_no_secret_literal() -> None:
    """The bundle names the inherited variable but embeds no value/reference."""
    paths = [
        _FS_LEAD_DIR / "config.yaml",
        _FS_LEAD_DIR / "agents" / "copilot" / "config.yaml",
        _FS_LEAD_DIR / "tools" / "mcp" / "github.yaml",
        _FS_LEAD_DIR / "memory" / "MEMORY.md",
    ]
    joined = "\n".join(path.read_text(encoding="utf-8") for path in paths)

    assert "${GITHUB_PERSONAL_ACCESS_TOKEN}" not in joined
    assert "ghp_" not in joined
    assert "github_pat_" not in joined
    assert "Bearer " not in joined
