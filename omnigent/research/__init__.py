"""Automated technology-research helpers (GitHub trending scans)."""

from omnigent.research.github_trending import (
    DEFAULT_KEYWORDS,
    GithubSearchError,
    RepoFinding,
    TrendingScan,
    fetch_trending,
)

__all__ = [
    "DEFAULT_KEYWORDS",
    "GithubSearchError",
    "RepoFinding",
    "TrendingScan",
    "fetch_trending",
]
