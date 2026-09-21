"""A failed request records a status and a body, and never a secret.

One HTTP failure was recorded as the word ``HTTPError``. The report built
on it said the service was down; it was answering 404 from an
unpublished route. Correcting a report costs more than recording a
status code.
"""

from __future__ import annotations

import json

import pytest

from omnigent.runtime.http_diagnostics import (
    MAX_BODY_CHARS,
    SAFE_RESPONSE_HEADERS,
    record_error,
    record_response,
    redact,
    safe_headers,
    safe_url,
)


class _Response:
    def __init__(self, status: int, text: str, headers: dict[str, str] | None = None) -> None:
        self.status_code = status
        self.text = text
        self.headers = headers or {}


def test_a_response_is_recorded_with_its_status_and_body() -> None:
    diagnostic = record_response(
        "https://x.example/health",
        _Response(404, "<html>Not Found</html>", {"content-type": "text/html"}),
        elapsed_ms=41,
        attempt=2,
        deployed_sha="abc1234",
    )
    record = diagnostic.as_detail()
    assert record["status"] == 404
    assert record["body_head"] == "<html>Not Found</html>"
    assert record["body_chars"] == 22
    assert record["headers"] == {"content-type": "text/html"}
    assert record["elapsed_ms"] == 41
    assert record["attempt"] == 2 and record["deployed_sha"] == "abc1234"
    assert record["body_sha256"], "two runs can be compared without storing either body"


def test_a_transport_failure_names_the_exception_type() -> None:
    diagnostic = record_error("https://x.example/health", TimeoutError("timed out"))
    assert diagnostic.error == "TimeoutError: timed out"
    assert diagnostic.status is None
    assert "TimeoutError" in diagnostic.summary


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://x.example/health?token=abc", "https://x.example/health"),
        ("https://user:pw@x.example/h", "https://x.example/h"),
        ("https://x.example:8443/h?a=1&b=2", "https://x.example:8443/h"),
        ("https://x.example/h#frag", "https://x.example/h"),
    ],
)
def test_the_query_string_and_userinfo_never_survive(url: str, expected: str) -> None:
    assert safe_url(url) == expected


def test_only_allowlisted_headers_are_kept() -> None:
    kept = safe_headers(
        {
            "Content-Type": "application/json",
            "Set-Cookie": "session=abc",
            "Authorization": "Bearer nope",
            "X-Custom-Internal": "leak",
            "Location": "https://login.example/",
        }
    )
    assert kept == {"content-type": "application/json", "location": "https://login.example/"}
    assert "set-cookie" not in SAFE_RESPONSE_HEADERS


@pytest.mark.parametrize(
    "body",
    [
        '{"api_key": "sk-abcdefghijklmnopqrstuvwx"}',
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abcdefghijk",
        "export GITHUB_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123456789",
        "password: hunter2-very-secret",
        "aws key AKIAIOSFODNN7EXAMPLE found",
    ],
)
def test_credential_shaped_text_is_scrubbed_from_a_recorded_body(body: str) -> None:
    diagnostic = record_response("https://x.example/h", _Response(500, body))
    blob = json.dumps(diagnostic.as_detail())
    for secret in ("sk-abcdefghijklmnopqrstuvwx", "ghp_abcdefghij", "hunter2", "AKIAIOSFODNN7"):
        assert secret not in blob
    assert "[redacted]" in diagnostic.body_head or diagnostic.body_head == ""


def test_a_long_body_is_truncated_but_its_length_stays_visible() -> None:
    diagnostic = record_response("https://x.example/h", _Response(500, "y" * 50_000))
    assert len(diagnostic.body_head) == MAX_BODY_CHARS
    assert diagnostic.body_chars == 50_000, "truncation is visible, not silent"


def test_redact_is_idempotent_on_clean_text() -> None:
    assert redact("plain diagnostic text") == "plain diagnostic text"


def test_a_malformed_url_is_not_echoed_back() -> None:
    assert safe_url("http://[::1") == "[redacted]"
