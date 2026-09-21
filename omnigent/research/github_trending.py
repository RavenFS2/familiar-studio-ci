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

The scan itself is stateless, but a *daily* radar is not: it has to
remember what it already evaluated. That journal lives in a durable home
under the user's profile (see :func:`journal_home`) and NOT in the
product checkout — a journal inside a checkout is restored by every
branch switch, which silently makes the radar re-propose repositories it
already scored.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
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

# ── Dedup journal ─────────────────────────────────────────────────────────────

# Overrides :func:`journal_home`. Needed because one machine can run more
# than one server instance, and two instances sharing one journal would
# each hide the other's candidates.
JOURNAL_HOME_ENV_VAR = "OMNIGENT_RESEARCH_HOME"

# Default home, beside the rest of the platform's per-user state
# (``omnigent.cli`` keeps its state in ``~/.omnigent``).
_JOURNAL_DIR = ".omnigent"
_JOURNAL_SUBDIR = "research"
JOURNAL_FILENAME = "seen.json"


def journal_home() -> Path:
    """
    Durable directory for the radar's cross-run state.

    Deliberately outside any git checkout. The journal used to live at
    ``reports/seen.json`` inside the ``fs-research`` bundle, so a branch
    switch, reset or fresh worktree restored it to whatever the commit
    pinned and the radar re-proposed repositories it had already scored —
    with nothing in the output saying so.

    ``~`` in the override is expanded, which is the form an operator
    writes; a blank or whitespace-only value is treated as unset rather
    than as "the filesystem root".

    :returns: Absolute, normalised directory path. Not created here —
        :func:`record_seen` creates it on first write.
    """
    override = os.environ.get(JOURNAL_HOME_ENV_VAR, "").strip()
    if override:
        return Path(os.path.expanduser(override)).resolve(strict=False)
    return (Path(os.path.expanduser("~")) / _JOURNAL_DIR / _JOURNAL_SUBDIR).resolve(strict=False)


def journal_path() -> Path:
    """
    Full path of the dedup journal.

    :returns: ``<journal_home()>/seen.json``.
    """
    return journal_home() / JOURNAL_FILENAME


def load_seen(path: Path | None = None) -> dict[str, Any]:
    """
    Read the journal: repository full name → date first evaluated.

    An absent journal is an empty one — that is a first run, not a fault.
    An journal that exists but cannot be read as a JSON object raises:
    returning ``{}`` there would make the radar re-propose everything it
    ever scored while reporting success, which is the failure shape of a
    check that passes because it is not working.

    :param path: Override for the journal location.
    :returns: The journal contents, ``{}`` when the file does not exist.
    :raises ValueError: If the file exists but is not a JSON object of
        strings.
    """
    target = journal_path() if path is None else path
    if not target.is_file():
        return {}
    raw = target.read_text(encoding="utf-8")
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"{target} is not readable as {JOURNAL_FILENAME}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(
            f"{target} is not readable as {JOURNAL_FILENAME}: expected a JSON object, "
            f"got {type(parsed).__name__}",
        )
    # The bundle's current schema stores an object per repository
    # ({"first_seen": ..., "stars_at_review": ...}); older journals store the
    # first-seen date as a bare string. Both are preserved as written so a
    # merge never flattens a structured entry into its repr.
    return {
        str(key): (value if isinstance(value, dict) else str(value))
        for key, value in parsed.items()
    }


def record_seen(entries: Mapping[str, Any], path: Path | None = None) -> Path:
    """
    Merge *entries* into the journal, creating its home if needed.

    Existing keys are **kept**, not overwritten: the journal records when
    a repository was *first* evaluated, and the bundle's rubric re-scores
    one only when its stars have doubled since that date. Refreshing the
    date on every sighting would make each repeat look new and quietly
    defeat the rule.

    :param entries: Repository full name → date first evaluated, e.g.
        ``{"owner/name": "2026-09-02"}``.
    :param path: Override for the journal location.
    :returns: The path written.
    :raises ValueError: If the existing journal cannot be read (see
        :func:`load_seen`) — a write must not silently discard state it
        could not parse.
    """
    target = journal_path() if path is None else path
    merged = load_seen(path=target)
    for key, value in entries.items():
        merged.setdefault(str(key), value if isinstance(value, dict) else str(value))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(merged, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return target


# Seconds between keyword requests. GitHub's search endpoint enforces a
# secondary rate limit that back-to-back bursts trip even with a token —
# observed live: two sweeps minutes apart, then ten straight HTTP 403s.
# Pacing costs a few seconds on a daily scan and buys the whole result.
DEFAULT_MIN_INTERVAL_S = 2.0

# Longest wait the scan will actually spend on a server-stated reset
# before giving the keyword up as a warning.
DEFAULT_MAX_RATE_LIMIT_WAIT_S = 90.0


class GithubSearchError(RuntimeError):
    """A GitHub search request failed in a way the caller should surface."""


class GithubRateLimitError(GithubSearchError):
    """
    The search API refused the request as rate-limited.

    Subclasses :class:`GithubSearchError` so existing callers keep
    catching it, and carries the server's own hint about when to come
    back so the scan can decide whether waiting fits its budget.

    :param retry_after_s: Seconds to wait, derived from ``Retry-After``
        or ``X-RateLimit-Reset``; ``None`` when the server said nothing
        usable.
    """

    def __init__(self, message: str, *, retry_after_s: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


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


def _rate_limit_wait_seconds(response: httpx.Response, *, wall_now: float) -> float | None:
    """
    Extract how long the server wants us to wait, if it said.

    Prefers ``Retry-After`` (delta seconds) and falls back to
    ``X-RateLimit-Reset`` (epoch seconds) minus the current wall clock.
    An unparsable or negative value reads as "no usable hint".

    :param response: The 403/429 response.
    :param wall_now: Current wall-clock epoch seconds.
    :returns: Non-negative seconds to wait, or ``None``.
    """
    raw_after = response.headers.get("retry-after")
    if raw_after:
        try:
            return max(0.0, float(raw_after.strip()))
        except ValueError:
            pass
    raw_reset = response.headers.get("x-ratelimit-reset")
    if raw_reset:
        try:
            delta = float(raw_reset.strip()) - wall_now
        except ValueError:
            return None
        if delta >= 0:
            return delta
    return None


def _search_one_keyword(
    client: httpx.Client,
    *,
    keyword: str,
    since: str,
    min_stars: int,
    per_page: int,
    token: str | None,
    timeout: float,
    wall_now: float = 0.0,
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
    :param wall_now: Current wall-clock epoch seconds, used to turn an
        ``X-RateLimit-Reset`` header into a wait.
    :returns: Parsed findings for this keyword.
    :raises GithubRateLimitError: When the API refuses the request as
        rate-limited; carries the server's reset hint when it gave one.
    :raises GithubSearchError: On HTTP/network failure or a malformed
        response.
    """
    query = f"{keyword} created:>={since} stars:>={min_stars} archived:false is:public"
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
        wait_s = _rate_limit_wait_seconds(response, wall_now=wall_now)
        hint = f" Server says retry in {wait_s:.0f}s." if wait_s is not None else ""
        raise GithubRateLimitError(
            f"GitHub search rate limit hit (HTTP {response.status_code}).{hint} "
            "Set GH_TOKEN/GITHUB_TOKEN for a higher limit, or retry later.",
            retry_after_s=wait_s,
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
    min_interval_s: float = DEFAULT_MIN_INTERVAL_S,
    max_rate_limit_wait_s: float = DEFAULT_MAX_RATE_LIMIT_WAIT_S,
    sleep: Callable[[float], None] = time.sleep,
    wall_clock: Callable[[], float] = time.time,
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
    :param min_interval_s: Pause between keyword requests, so a burst
        does not trip GitHub's secondary rate limit. ``0`` disables
        pacing; never applied before the first request.
    :param max_rate_limit_wait_s: Longest server-stated reset the scan
        will actually wait out before giving that keyword up.
    :param sleep: Injectable sleep, so tests record waits instead of
        spending them.
    :param wall_clock: Injectable epoch clock, used to turn an
        ``X-RateLimit-Reset`` header into a wait.
    :returns: A :class:`TrendingScan` with ranked findings + warnings.
    :raises GithubSearchError: When every keyword failed.
    :raises ValueError: On out-of-range ``days``/``limit``/
        ``deadline_seconds``/``min_interval_s`` or empty ``keywords``.
    """
    if not 1 <= days <= MAX_DAYS:
        raise ValueError(f"days must be within 1..{MAX_DAYS}")
    if limit <= 0:
        raise ValueError("limit must be positive")
    if deadline_seconds <= 0:
        raise ValueError("deadline_seconds must be positive")
    if min_interval_s < 0:
        raise ValueError("min_interval_s must not be negative")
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
        for index, keyword in enumerate(keyword_list):
            # Pace between keywords (never before the first): a burst is
            # what trips the secondary limit in the first place.
            if index and min_interval_s > 0:
                sleep(min_interval_s)

            def attempt(current: str = keyword) -> list[RepoFinding]:
                remaining = deadline - time.monotonic()
                if remaining <= _MIN_REQUEST_TIMEOUT_S:
                    raise GithubSearchError(f"scan deadline ({deadline_seconds:g}s) exhausted")
                return _search_one_keyword(
                    client,
                    keyword=current,
                    since=since,
                    min_stars=min_stars,
                    per_page=per_page,
                    token=token,
                    timeout=min(timeout, remaining),
                    wall_now=wall_clock(),
                )

            try:
                findings = attempt()
            except GithubRateLimitError as exc:
                wait_s = exc.retry_after_s
                budget = min(
                    max_rate_limit_wait_s,
                    max(0.0, deadline - time.monotonic()),
                )
                if wait_s is None or wait_s > budget:
                    detail = (
                        f" (server asked for {wait_s:.0f}s, budget {budget:.0f}s)"
                        if wait_s is not None
                        else ""
                    )
                    warnings.append(f"keyword {keyword!r} failed: {exc}{detail}")
                    continue
                # One bounded retry, exactly as the server asked.
                sleep(wait_s)
                try:
                    findings = attempt()
                except GithubSearchError as retry_exc:
                    warnings.append(
                        f"keyword {keyword!r} failed after a {wait_s:.0f}s wait: {retry_exc}"
                    )
                    continue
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
