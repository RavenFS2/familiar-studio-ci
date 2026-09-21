"""A failed request records what it actually got, safely.

The incident
------------

A deployment check made an HTTP request that failed and recorded the
words ``HTTPError`` and nothing else. No status, no body, no URL. The
report built on that record stated the service was down; it was in fact
answering 404 from a route that had never been published, which is a
different problem with a different fix. The overstatement had to be
corrected afterwards, and correcting a report is far more expensive than
recording a status code.

What is recorded
----------------

One flat, JSON-serialisable record per request: the URL with its query
string dropped, the method, the status, the elapsed milliseconds, the
response's content type and length, an allowlisted subset of headers, and
a bounded head of the body with its digest. Plus the identity a reader
needs to place it: which attempt, which deployed revision.

What is never recorded
----------------------

Query strings (tokens ride there), request headers, cookies, and any
header outside the allowlist — the allowlist is a whitelist precisely so
a new header cannot leak by default. Body text is scrubbed for
credential-shaped runs before it is stored, and it is truncated to
:data:`MAX_BODY_CHARS`: a diagnostic needs the first error line, not a
whole page.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit, urlunsplit

#: Response headers worth keeping. A whitelist: anything not named here
#: is dropped, so a header added by some future proxy cannot leak by
#: being unanticipated. ``set-cookie`` is deliberately absent.
SAFE_RESPONSE_HEADERS: frozenset[str] = frozenset(
    {
        "content-type",
        "content-length",
        "location",
        "server",
        "retry-after",
        "cache-control",
        "x-request-id",
        "x-correlation-id",
        "x-served-by",
        "via",
        "date",
    }
)

#: How much of a response body is kept.
MAX_BODY_CHARS = 2000

#: Credential-shaped runs scrubbed from any body before it is stored.
#: Deliberately crude and over-eager: a redacted diagnostic is still a
#: diagnostic, a leaked token is not recoverable.
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(?:bearer|token|api[_-]?key|secret|password|passwd|pwd)\b[\"'\s:=]+\S+"),
    re.compile(r"\b(?:gh[pousr]|github_pat)_[A-Za-z0-9_]{10,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)
_REDACTED = "[redacted]"


def redact(text: str) -> str:
    """Scrub credential-shaped runs from *text*.

    :param text: Any text about to be stored in a record.
    :returns: The text with recognized secrets replaced.
    """
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(_REDACTED, text)
    return text


def safe_url(url: str) -> str:
    """Drop the query string and any userinfo from *url*.

    Tokens ride in query strings and in ``user:pass@`` prefixes, and a
    diagnostic never needs either — the path is what identifies the
    route.

    :param url: The requested URL.
    :returns: Scheme, host, port and path only.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return _REDACTED
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def safe_headers(headers: Any) -> dict[str, str]:
    """Keep only the allowlisted response headers.

    :param headers: A mapping of response headers, any case.
    :returns: The allowlisted subset, lower-cased, values bounded.
    """
    try:
        items = list(headers.items())
    except AttributeError:
        return {}
    return {
        str(name).lower(): redact(str(value))[:200]
        for name, value in items
        if str(name).lower() in SAFE_RESPONSE_HEADERS
    }


@dataclass(frozen=True, slots=True)
class HttpDiagnostic:
    """One request, recorded so a later reader need not have been there.

    :param url: The requested URL, query string removed.
    :param method: The HTTP method.
    :param status: The status code, or ``None`` when no response arrived.
    :param elapsed_ms: How long the attempt took.
    :param error: The transport failure, when no response arrived —
        ``"ConnectTimeout: timed out"``, never a bare ``HTTPError``.
    :param headers: Allowlisted response headers.
    :param body_head: A bounded, scrubbed head of the body.
    :param body_chars: The body's full length, so truncation is visible.
    :param body_sha256: Digest of the full body, so two runs can be
        compared without storing either.
    :param attempt: The task attempt this request belongs to.
    :param deployed_sha: The revision the target was meant to be running.
    """

    url: str
    method: str = "GET"
    status: int | None = None
    elapsed_ms: int | None = None
    error: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    body_head: str = ""
    body_chars: int = 0
    body_sha256: str | None = None
    attempt: int | None = None
    deployed_sha: str | None = None

    def as_detail(self) -> dict[str, Any]:
        """:returns: The flat JSON record stored on the check."""
        record: dict[str, Any] = {
            "url": self.url,
            "method": self.method,
            "status": self.status,
            "elapsed_ms": self.elapsed_ms,
            "body_chars": self.body_chars,
        }
        if self.error is not None:
            record["error"] = self.error
        if self.headers:
            record["headers"] = self.headers
        if self.body_head:
            record["body_head"] = self.body_head
        if self.body_sha256 is not None:
            record["body_sha256"] = self.body_sha256
        if self.attempt is not None:
            record["attempt"] = self.attempt
        if self.deployed_sha is not None:
            record["deployed_sha"] = self.deployed_sha
        return record

    @property
    def summary(self) -> str:
        """:returns: One line naming the outcome precisely."""
        if self.status is not None:
            return f"{self.method} {self.url} -> {self.status}"
        return f"{self.method} {self.url} -> {self.error or 'no response'}"


def record_response(
    url: str,
    response: Any,
    *,
    method: str = "GET",
    elapsed_ms: int | None = None,
    attempt: int | None = None,
    deployed_sha: str | None = None,
) -> HttpDiagnostic:
    """Build a diagnostic from a response object.

    :param url: The requested URL.
    :param response: Anything with ``status_code``, ``headers`` and
        ``text``.
    :param method: The HTTP method used.
    :param elapsed_ms: Measured duration.
    :param attempt: The task attempt.
    :param deployed_sha: The revision under test.
    :returns: The record.
    """
    body = getattr(response, "text", "") or ""
    if not isinstance(body, str):
        body = str(body)
    scrubbed = redact(body)
    return HttpDiagnostic(
        url=safe_url(url),
        method=method,
        status=getattr(response, "status_code", None),
        elapsed_ms=elapsed_ms,
        headers=safe_headers(getattr(response, "headers", {})),
        body_head=scrubbed[:MAX_BODY_CHARS],
        body_chars=len(body),
        body_sha256=hashlib.sha256(body.encode("utf-8", errors="replace")).hexdigest(),
        attempt=attempt,
        deployed_sha=deployed_sha,
    )


def record_error(
    url: str,
    error: BaseException,
    *,
    method: str = "GET",
    elapsed_ms: int | None = None,
    attempt: int | None = None,
    deployed_sha: str | None = None,
) -> HttpDiagnostic:
    """Build a diagnostic from a transport failure.

    The type is always named: ``HTTPError`` alone is what made the
    original report wrong, and the exception class is the one fact that
    distinguishes "nothing is listening" from "the name does not
    resolve".

    :param url: The requested URL.
    :param error: The raised exception.
    :param method: The HTTP method used.
    :param elapsed_ms: Measured duration.
    :param attempt: The task attempt.
    :param deployed_sha: The revision under test.
    :returns: The record.
    """
    text = redact(str(error))[:500]
    return HttpDiagnostic(
        url=safe_url(url),
        method=method,
        elapsed_ms=elapsed_ms,
        error=f"{type(error).__name__}: {text}" if text else type(error).__name__,
        attempt=attempt,
        deployed_sha=deployed_sha,
    )


__all__ = [
    "MAX_BODY_CHARS",
    "SAFE_RESPONSE_HEADERS",
    "HttpDiagnostic",
    "record_error",
    "record_response",
    "redact",
    "safe_headers",
    "safe_url",
]
