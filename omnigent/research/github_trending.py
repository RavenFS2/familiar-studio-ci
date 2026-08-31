"""GitHub trending scan — find new, fast-rising AI repositories.

GitHub has no official "trending" API, so this module approximates it
deterministically with the REST search API: repositories *created*
inside a recent window, above a star floor, matching AI-flavored
keywords, sorted by stars. That surfaces genuinely new projects that
gained traction fast — the useful slice of the trending page for
technology-radar purposes — without scraping HTML.

Robustness contract: one search per keyword under a shared monotonic
deadline; a failing keyword records a warning instead of discarding
the requests already paid for, and the call raises only when *every*
keyword failed. Archived repos are excluded in the query itself.
Results are capped per keyword by GitHub's page size (no pagination),
so fewer than ``limit`` findings can return — by design, not error.

Auth is optional: anonymous search allows 10 requests/minute, which
covers a daily scan of a handful of keywords. When ``GH_TOKEN`` /
``GITHUB_TOKEN`` is set (the same env convention the Copilot
integration uses), it is sent as a bearer token for the higher limit.

Network is injectable (``transport=``) so tests run hermetically.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx

_API_URL = "https://api.github.com/search/repositories"
_API_VERSION = "2022-11-28"
_USER_AGENT = "omnigent-research"

# One search request per keyword — keep the default list short enough
# that an anonymous daily scan stays far under the 10 req/min limit.
DEFAULT_KEYWORDS: tuple[str, ...] = ("ai agent", "llm", "mcp", "ai")

DEFAULT_DAYS = 14
MAX_DAYS = 3650
DEFAULT_MIN_STARS = 100
DEFAULT_LIMIT = 25
DEFAULT_DEADLINE_S = 120.0
_PER_PAGE_MAX = 50
_MIN_REQUEST_TIMEOUT_S = 0.001


class GithubSearchError(RuntimeError):
    """A GitHub search request failed in a way the caller should surface."""


@dataclass(frozen=True)
class RepoFinding:
    """
    One repository surfaced by the trending scan.

    :param full_name: ``owner/name``.
    :param url: HTML URL of the repository.
    :param description: Repo description ('' when absent).
    :param stars: Current stargazer count.
    :param language: Primary language ('' when GitHub reports none).
    :param topics: Repository topics.
    :param license_id: SPDX id of the license ('' when absent/unknown).
    :param created_at: ISO timestamp the repo was created.
    :param pushed_at: ISO timestamp of the last push.
    :param archived: Whether the repo is archived.
    :param matched_keywords: Which scan keywords surfaced this repo.
    """

    full_name: str
    url: str
    description: str
    stars: int
    language: str
    topics: tuple[str, ...] = ()
    license_id: str = ""
    created_at: str = ""
    pushed_at: str = ""
    archived: bool = False
    matched_keywords: tuple[str, ...] = field(default=(), compare=False)

    def to_dict(self) -> dict[str, Any]:
        """
        :returns: A JSON-serializable dict of this finding.
        """
        return {
            "full_name": self.full_name,
            "url": self.url,
            "description": self.description,
            "stars": self.stars,
            "language": self.language,
            "topics": list(self.topics),
            "license": self.license_id,
            "created_at": self.created_at,
            "pushed_at": self.pushed_at,
            "archived": self.archived,
            "matched_keywords": list(self.matched_keywords),
        }


@dataclass(frozen=True)
class TrendingScan:
    """
    Result of one trending scan.

    :param findings: Ranked findings (stars descending, capped).
    :param warnings: Per-keyword failures that did not abort the scan,
        e.g. a rate-limited or timed-out keyword.
    """

    findings: tuple[RepoFinding, ...]
    warnings: tuple[str, ...] = ()


def _headers(token: str | None) -> dict[str, str]:
    """
    Build request headers, adding auth only when a token exists.

    :param token: Optional GitHub token.
    :returns: Header dict for the search request.
    """
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": _USER_AGENT,
        "X-GitHub-Api-Version": _API_VERSION,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _parse_item(item: dict[str, Any], keyword: str) -> RepoFinding:
    """
    Convert one GitHub search item into a :class:`RepoFinding`.

    Defensive against odd payloads: absent/null fields degrade to
    empty values instead of raising.

    :param item: One entry of the search response's ``items`` array.
    :param keyword: The scan keyword that produced this item.
    :returns: The parsed finding.
    """
    license_info = item.get("license") or {}
    try:
        stars = int(item.get("stargazers_count") or 0)
    except (TypeError, ValueError):
        stars = 0
    return RepoFinding(
        full_name=str(item.get("full_name") or ""),
        url=str(item.get("html_url") or ""),
        description=str(item.get("description") or ""),
        stars=stars,
        language=str(item.get("language") or ""),
        topics=tuple(str(t) for t in item.get("topics") or ()),
        license_id=str(license_info.get("spdx_id") or "")
        if isinstance(license_info, dict)
        else "",
        created_at=str(item.get("created_at") or ""),
        pushed_at=str(item.get("pushed_at") or ""),
        archived=bool(item.get("archived", False)),
        matched_keywords=(keyword,),
    )


def _search_one_keyword(
    client: httpx.Client,
    *,
    keyword: str,
    since: str,
    min_stars: int,
    per_page: int,
    token: str | None,
    timeout: float,
) -> list[RepoFinding]:
    """
    Run one keyword search and parse its items.

    :param client: The shared httpx client.
    :param keyword: The search keyword.
    :param since: ISO date lower bound for ``created:``.
    :param min_stars: Star floor.
    :param per_page: Page size for this request.
    :param token: Optional GitHub token.
    :param timeout: Per-request timeout (already deadline-clamped).
    :returns: Parsed findings for this keyword.
    :raises GithubSearchError: On HTTP/network failure or a malformed
        response.
    """
    query = f"{keyword} created:>={since} stars:>={min_stars} archived:false"
    params = {
        "q": query,
        "sort": "stars",
        "order": "desc",
        "per_page": str(per_page),
    }
    try:
        response = client.get(_API_URL, params=params, headers=_headers(token), timeout=timeout)
    except httpx.HTTPError as exc:
        raise GithubSearchError(f"GitHub search request failed: {exc}") from exc

    if response.status_code in (403, 429):
        raise GithubSearchError(
            f"GitHub search rate limit hit (HTTP {response.status_code}). "
            "Set GH_TOKEN/GITHUB_TOKEN for a higher limit, or retry later."
        )
    if response.status_code != 200:
        raise GithubSearchError(
            f"GitHub search returned HTTP {response.status_code}: {response.text[:200]}"
        )

    try:
        payload = response.json()
    except ValueError as exc:
        raise GithubSearchError(f"GitHub search returned non-JSON body: {exc}") from exc
    if not isinstance(payload, dict):
        raise GithubSearchError("GitHub search response is not a JSON object")
    items = payload.get("items")
    if not isinstance(items, list):
        raise GithubSearchError("GitHub search response missing 'items' array")

    findings = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        finding = _parse_item(raw, keyword)
        if finding.full_name and not finding.archived:
            findings.append(finding)
    return findings


def fetch_trending(
    *,
    days: int = DEFAULT_DAYS,
    keywords: tuple[str, ...] | list[str] = DEFAULT_KEYWORDS,
    min_stars: int = DEFAULT_MIN_STARS,
    limit: int = DEFAULT_LIMIT,
    token: str | None = None,
    today: date | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout: float = 30.0,
    deadline_seconds: float = DEFAULT_DEADLINE_S,
) -> TrendingScan:
    """
    Scan GitHub for new, fast-rising repositories.

    Issues one search per keyword under a shared monotonic deadline,
    merges the results, deduplicates by repository (keeping every
    keyword that matched), and returns the top ``limit`` by stars. A
    keyword whose request fails becomes a warning; the scan raises
    only when every keyword failed.

    :param days: Creation window in days, ``1..3650``.
    :param keywords: Search keywords; one request each.
    :param min_stars: Star floor for a repo to qualify.
    :param limit: Maximum findings returned after the merge (per
        keyword, at most one page of ``min(limit, 50)`` is fetched —
        no pagination, so results can come up short of ``limit``).
    :param token: Optional GitHub token (higher rate limit).
    :param today: Injectable current date for tests; defaults to the
        current UTC date.
    :param transport: Injectable httpx transport for tests.
    :param timeout: Per-request timeout ceiling in seconds.
    :param deadline_seconds: Total budget for the whole scan; keywords
        that don't fit become warnings.
    :returns: A :class:`TrendingScan` with ranked findings + warnings.
    :raises GithubSearchError: When every keyword failed.
    :raises ValueError: On out-of-range ``days``/``limit``/
        ``deadline_seconds`` or empty ``keywords``.
    """
    if not 1 <= days <= MAX_DAYS:
        raise ValueError(f"days must be within 1..{MAX_DAYS}")
    if limit <= 0:
        raise ValueError("limit must be positive")
    if deadline_seconds <= 0:
        raise ValueError("deadline_seconds must be positive")
    keyword_list = [k.strip() for k in keywords if k and k.strip()]
    if not keyword_list:
        raise ValueError("keywords must contain at least one non-empty entry")
    # ':' and '"' are GitHub search-operator syntax — a keyword carrying
    # them could widen the query (e.g. inject its own qualifiers).
    if any(":" in k or '"' in k for k in keyword_list):
        raise ValueError("keywords must not contain search operators (':' or '\"')")

    effective_today = today or datetime.now(tz=timezone.utc).date()
    since = (effective_today - timedelta(days=days)).isoformat()
    per_page = min(limit, _PER_PAGE_MAX)
    deadline = time.monotonic() + deadline_seconds

    merged: dict[str, RepoFinding] = {}
    warnings: list[str] = []
    succeeded = 0

    with httpx.Client(transport=transport, timeout=timeout) as client:
        for keyword in keyword_list:
            remaining = deadline - time.monotonic()
            if remaining <= _MIN_REQUEST_TIMEOUT_S:
                warnings.append(
                    f"keyword {keyword!r} skipped: scan deadline ({deadline_seconds:g}s) exhausted"
                )
                continue
            try:
                findings = _search_one_keyword(
                    client,
                    keyword=keyword,
                    since=since,
                    min_stars=min_stars,
                    per_page=per_page,
                    token=token,
                    timeout=min(timeout, remaining),
                )
            except GithubSearchError as exc:
                warnings.append(f"keyword {keyword!r} failed: {exc}")
                continue
            succeeded += 1
            for finding in findings:
                existing = merged.get(finding.full_name)
                if existing is None:
                    merged[finding.full_name] = finding
                else:
                    merged[finding.full_name] = replace(
                        existing,
                        matched_keywords=(
                            *existing.matched_keywords,
                            *finding.matched_keywords,
                        ),
                    )

    if succeeded == 0:
        raise GithubSearchError(
            "every keyword failed: " + "; ".join(warnings) if warnings else "no keywords ran"
        )

    ranked = sorted(merged.values(), key=lambda f: f.stars, reverse=True)
    return TrendingScan(findings=tuple(ranked[:limit]), warnings=tuple(warnings))
