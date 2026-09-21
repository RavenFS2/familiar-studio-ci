"""Built-in tool: scan GitHub for new, fast-rising AI repositories.

User-enablable via ``tools.builtins`` (name ``github_trending``) and
runner-dispatched via the ``_RESEARCH_TOOLS`` branch. Thin LLM-facing
wrapper around :func:`omnigent.research.github_trending.fetch_trending`;
the daily research agent (``examples/fs-research``) calls it, evaluates
the findings against its rubric, and writes the day's report.

Token resolution: explicit ``token`` in the tool's spec config wins,
then the Copilot integration's env-var convention
(``COPILOT_GITHUB_TOKEN`` / ``GH_TOKEN`` / ``GITHUB_TOKEN``), then the
machine's ``gh`` CLI credential (so a host already signed in with ``gh``
gets GitHub's authenticated 5000/hour limit instead of the 60/hour
anonymous limit that was causing HTTP 403s on multi-keyword scans).
Anonymous works too, at GitHub's lower rate limit.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any

import httpx

from omnigent.research.github_trending import (
    DEFAULT_DAYS,
    DEFAULT_KEYWORDS,
    DEFAULT_LIMIT,
    DEFAULT_MIN_STARS,
    MAX_DAYS,
    GithubSearchError,
    fetch_trending,
)
from omnigent.tools.base import Tool, ToolContext
from omnigent.tools.builtins._arguments import (
    parse_bounded_int,
    parse_json_object_arguments,
)


def _find_gh() -> str | None:
    """Locate the ``gh`` CLI, tolerating a thin subprocess ``PATH``.

    A runner subprocess may not inherit the login-shell ``PATH`` where ``gh``
    lives (commonly ``~/.local/bin``), so fall back to well-known locations
    when ``shutil.which`` misses.
    """
    found = shutil.which("gh")
    if found:
        return found
    for candidate in (
        os.path.expanduser("~/.local/bin/gh"),
        "/usr/local/bin/gh",
        "/usr/bin/gh",
        "/opt/homebrew/bin/gh",
    ):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _gh_cli_token() -> str | None:
    """Return the ``gh`` CLI's stored GitHub token, or ``None``.

    Uses ``gh``'s git-credential protocol — the same mechanism git uses to let
    ``gh`` act as a credential helper — because ``gh auth token`` can return
    empty when the credential lives in an OS keyring. Best-effort: any failure
    (gh absent, not signed in, timeout) yields ``None`` and the caller falls
    back to anonymous access. The token is returned for immediate use in a
    request header and is never stored or logged.
    """
    gh = _find_gh()
    if gh is None:
        return None
    try:
        proc = subprocess.run(
            [gh, "auth", "git-credential", "get"],
            input="protocol=https\nhost=github.com\n\n",
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        if line.startswith("password="):
            token = line[len("password=") :].strip()
            return token or None
    return None


_MAX_LIMIT = 50
_MAX_KEYWORDS = 8


class GithubTrendingTool(Tool):
    """
    Search GitHub for recently created repositories gaining stars fast.

    :param config: Spec-level tool config; supports ``token``.
    :param transport: Injectable httpx transport for tests.
    """

    def __init__(
        self,
        config: dict[str, str] | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._config = config or {}
        self._transport = transport

    @classmethod
    def name(cls) -> str:
        """
        :returns: ``"github_trending"``.
        """
        return "github_trending"

    @classmethod
    def description(cls) -> str:
        """
        :returns: Human-readable description of the tool.
        """
        return (
            "Scan GitHub for new repositories that gained stars fast "
            "(trending approximation via the search API: created inside a "
            "recent window, above a star floor, AI-flavored keywords). "
            "Returns JSON findings with stars, topics, license, and dates, "
            "plus warnings for keywords that failed or hit the rate limit."
        )

    def get_schema(self) -> dict[str, Any]:
        """
        Return the OpenAI-format tool schema.

        :returns: A tool schema dict.
        """
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "days": {
                            "type": "integer",
                            "description": (
                                f"Creation window in days, 1..{MAX_DAYS} (default {DEFAULT_DAYS})."
                            ),
                        },
                        "keywords": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                f"Search keywords, one GitHub search each, at most "
                                f"{_MAX_KEYWORDS} (default: {', '.join(DEFAULT_KEYWORDS)})."
                            ),
                        },
                        "min_stars": {
                            "type": "integer",
                            "description": (
                                f"Star floor for a repo to qualify (default {DEFAULT_MIN_STARS})."
                            ),
                        },
                        "limit": {
                            "type": "integer",
                            "description": (
                                f"Max findings returned (default {DEFAULT_LIMIT}, "
                                f"cap {_MAX_LIMIT})."
                            ),
                        },
                    },
                    "required": [],
                },
            },
        }

    def _resolve_token(self) -> str | None:
        """
        Resolve the GitHub token: spec config, then env, then the machine's
        ``gh`` CLI credential.

        Env precedence reuses the Copilot integration's canonical tuple so the
        two never drift. When neither is set, fall back to the ``gh`` CLI's
        stored credential (``gh auth git-credential``) so a machine already
        signed in with ``gh`` gets GitHub's authenticated rate limit
        (5000/hour vs 60 anonymous) without a separately configured token —
        anonymous scans were hitting HTTP 403 rate limits. The token is read
        from ``gh`` at call time and only used for the request header; it is
        never stored or logged.

        :returns: The token, or ``None`` for anonymous access.
        """
        token = self._config.get("token")
        if token:
            return token
        from omnigent.inner.copilot_executor import GITHUB_TOKEN_ENV_VARS

        for var in GITHUB_TOKEN_ENV_VARS:
            value = os.environ.get(var)
            if value:
                return value
        return _gh_cli_token()

    def invoke(self, arguments: str, ctx: ToolContext) -> str:
        """
        Run one trending scan.

        :param arguments: JSON arguments from the LLM.
        :param ctx: Execution context (unused).
        :returns: A JSON string ``{"count": N, "window_days": D,
            "findings": [...], "warnings": [...]}`` or an
            ``ERROR: ...`` string — never an exception.
        """
        del ctx
        parsed, error = parse_json_object_arguments(arguments)
        if error is not None or parsed is None:
            return f"ERROR: {error}"

        days, error = parse_bounded_int(
            parsed.get("days"), name="days", default=DEFAULT_DAYS, minimum=1, maximum=MAX_DAYS
        )
        if error is not None or days is None:
            return f"ERROR: {error}"
        min_stars, error = parse_bounded_int(
            parsed.get("min_stars"),
            name="min_stars",
            default=DEFAULT_MIN_STARS,
            minimum=0,
            maximum=10_000_000,
        )
        if error is not None or min_stars is None:
            return f"ERROR: {error}"
        limit, error = parse_bounded_int(
            parsed.get("limit"), name="limit", default=DEFAULT_LIMIT, minimum=1, maximum=_MAX_LIMIT
        )
        if error is not None or limit is None:
            return f"ERROR: {error}"

        keywords = parsed.get("keywords") or list(DEFAULT_KEYWORDS)
        if not isinstance(keywords, list) or not all(isinstance(k, str) for k in keywords):
            return "ERROR: keywords must be an array of strings"
        if len(keywords) > _MAX_KEYWORDS:
            return f"ERROR: at most {_MAX_KEYWORDS} keywords per scan"

        try:
            scan = fetch_trending(
                days=days,
                keywords=keywords,
                min_stars=min_stars,
                limit=limit,
                token=self._resolve_token(),
                transport=self._transport,
            )
        except (GithubSearchError, ValueError) as exc:
            return f"ERROR: {exc}"
        except Exception as exc:
            return f"ERROR: unexpected {type(exc).__name__}: {exc}"

        return json.dumps(
            {
                "count": len(scan.findings),
                "window_days": days,
                "findings": [f.to_dict() for f in scan.findings],
                "warnings": list(scan.warnings),
            },
            ensure_ascii=False,
        )
