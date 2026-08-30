from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import Any, cast

import httpx
import pytest

from omnigent.cloud_execution.adapter import (
    CloudAuthenticationError,
    CloudCapabilityUnsupported,
    CloudConflictError,
    CloudNotFoundError,
    CloudProviderError,
    CloudProviderUnavailable,
    CloudQuotaRefusal,
    CloudTransientError,
)
from omnigent.cloud_execution.jules import JulesApiKey, JulesCloudCodingProvider
from omnigent.cloud_execution.models import CloudTaskState, CreateCloudTask

SECRET = "jules-test-api-key-never-log"
BASE_URL = "https://mock.invalid/v1alpha"


def _provider(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    max_get_attempts: int = 3,
) -> JulesCloudCodingProvider:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return JulesCloudCodingProvider(
        api_key=JulesApiKey(SECRET),
        client=client,
        base_url=BASE_URL,
        sleep=sleep,
        max_get_attempts=max_get_attempts,
    )


def _request() -> CreateCloudTask:
    return CreateCloudTask(
        prompt="Fix the focused test",
        provider_source_id="sources/github/acme/repo",
        starting_branch="main",
        title="Focused fix",
        require_plan_approval=True,
        output_mode="patch",
    )


@pytest.fixture(autouse=True)
def _forbid_real_http(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail_if_called(*args: object, **kwargs: object) -> httpx.Response:
        raise AssertionError("cloud execution tests must not access the network")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fail_if_called)


def test_jules_capabilities_exclude_streaming_cancel_and_automatic_pr() -> None:
    capabilities = JulesCloudCodingProvider(api_key=JulesApiKey("test-secret")).capabilities
    assert capabilities.private_github is True
    assert capabilities.polling is True
    assert capabilities.streaming is False
    assert capabilities.cancel is False
    assert capabilities.patch is True
    assert capabilities.branch is False
    assert capabilities.pull_request is False
    assert capabilities.artifacts is True
    assert capabilities.logs is True


def test_package_exports_jules_secret_boundary_and_provider() -> None:
    import omnigent.cloud_execution as cloud_execution

    assert cloud_execution.JulesApiKey is JulesApiKey
    assert cloud_execution.JulesCloudCodingProvider is JulesCloudCodingProvider


def test_api_key_cannot_be_serialized_as_a_dataclass_dto() -> None:
    key = JulesApiKey(SECRET)

    with pytest.raises(TypeError):
        asdict(cast(Any, key))


async def test_list_sources_follows_pagination_with_exact_auth_header() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["X-Goog-Api-Key"] == SECRET
        if request.url.params.get("pageToken") == "next-source-page":
            return httpx.Response(
                200,
                json={
                    "sources": [
                        {
                            "name": "sources/github/acme/second",
                            "id": "github/acme/second",
                            "githubRepo": {"owner": "acme", "repo": "second"},
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "sources": [
                    {
                        "name": "sources/github/acme/repo",
                        "id": "github/acme/repo",
                        "githubRepo": {"owner": "acme", "repo": "repo"},
                    }
                ],
                "nextPageToken": "next-source-page",
            },
        )

    provider = _provider(handler)
    sources = await provider.list_sources()

    assert [(source.provider_id, source.display_name) for source in sources] == [
        ("sources/github/acme/repo", "acme/repo"),
        ("sources/github/acme/second", "acme/second"),
    ]
    assert [
        (request.method, request.url.path, dict(request.url.params)) for request in requests
    ] == [
        ("GET", "/v1alpha/sources", {}),
        ("GET", "/v1alpha/sources", {"pageToken": "next-source-page"}),
    ]
    await provider.aclose()


async def test_list_sources_maps_private_default_branch_and_branch_names() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "sources": [
                    {
                        "name": "sources/github/acme/repo",
                        "githubRepo": {
                            "owner": "acme",
                            "repo": "repo",
                            "isPrivate": True,
                            "defaultBranch": "main",
                            "branches": [
                                {"name": "main"},
                                {"name": "release"},
                            ],
                        },
                    }
                ]
            },
        )

    provider = _provider(handler)
    source = (await provider.list_sources())[0]

    assert source.private is True
    assert source.default_branch == "main"
    assert source.branches == ("main", "release")
    await provider.aclose()


async def test_create_rejects_branch_not_advertised_by_source_without_post() -> None:
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        return httpx.Response(
            200,
            json={
                "sources": [
                    {
                        "name": "sources/github/acme/repo",
                        "githubRepo": {"branches": [{"name": "main"}]},
                    }
                ]
            },
        )

    provider = _provider(handler)
    await provider.list_sources()

    with pytest.raises(CloudNotFoundError, match="starting branch"):
        await provider.create_task(
            CreateCloudTask(
                prompt="Fix it",
                provider_source_id="sources/github/acme/repo",
                starting_branch="missing",
            )
        )
    assert methods == ["GET"]
    await provider.aclose()


@pytest.mark.parametrize(
    ("repo_metadata", "starting_branch", "allowed"),
    [
        ({}, "main", False),
        ({"defaultBranch": "main"}, "release", False),
        ({"defaultBranch": "main"}, "main", True),
    ],
)
async def test_create_fails_closed_for_empty_discovered_branch_metadata(
    repo_metadata: dict[str, object], starting_branch: str, allowed: bool
) -> None:
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "sources": [
                        {
                            "name": "sources/github/acme/repo",
                            "githubRepo": repo_metadata,
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"id": "123", "state": "QUEUED"})

    provider = _provider(handler)
    await provider.list_sources()
    request = CreateCloudTask(
        prompt="Fix it",
        provider_source_id="sources/github/acme/repo",
        starting_branch=starting_branch,
    )
    if allowed:
        assert (await provider.create_task(request)).provider_id == "123"
        assert methods == ["GET", "POST"]
    else:
        with pytest.raises(CloudNotFoundError, match="starting branch"):
            await provider.create_task(request)
        assert methods == ["GET"]
    await provider.aclose()


async def test_list_sources_rejects_sticky_pagination_token() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        payload: dict[str, object] = {"sources": []}
        if calls < 4:
            payload["nextPageToken"] = "sticky"
        return httpx.Response(200, json=payload)

    provider = _provider(handler)

    with pytest.raises(CloudProviderError, match=r"^Jules pagination safety limit exceeded$"):
        await provider.list_sources()
    assert calls == 2
    await provider.aclose()


async def test_list_events_rejects_alternating_pagination_cycle() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        tokens = ("token-a", "token-b", "token-a", None)
        payload: dict[str, object] = {"activities": []}
        token = tokens[calls - 1]
        if token is not None:
            payload["nextPageToken"] = token
        return httpx.Response(200, json=payload)

    provider = _provider(handler)

    with pytest.raises(CloudProviderError, match=r"^Jules pagination safety limit exceeded$"):
        await provider.list_events("123")
    assert calls == 3
    await provider.aclose()


async def test_list_sources_stops_at_page_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    import omnigent.cloud_execution.jules as jules

    monkeypatch.setattr(jules, "MAX_JULES_PAGINATION_PAGES", 2, raising=False)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={"sources": [], "nextPageToken": f"page-{calls}"} if calls < 3 else {},
        )

    provider = _provider(handler)

    with pytest.raises(CloudProviderError, match=r"^Jules pagination safety limit exceeded$"):
        await provider.list_sources()
    assert calls == 2
    await provider.aclose()


async def test_list_sources_stops_before_item_aggregation_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import omnigent.cloud_execution.jules as jules

    monkeypatch.setattr(jules, "MAX_JULES_PAGINATION_ITEMS", 1, raising=False)

    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        payload: dict[str, object] = {"sources": [{"name": f"sources/github/acme/repo-{calls}"}]}
        if calls == 1:
            payload["nextPageToken"] = "next"
        return httpx.Response(200, json=payload)

    provider = _provider(handler)

    with pytest.raises(CloudProviderError, match=r"^Jules pagination safety limit exceeded$"):
        await provider.list_sources()
    assert calls == 2
    await provider.aclose()


async def test_list_events_stops_before_aggregate_payload_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import omnigent.cloud_execution.jules as jules

    first_page = b'{"activities":[],"nextPageToken":"next","padding":"xxxxxxxxxx"}'
    second_page = b'{"activities":[],"padding":"xxxxxxxxxx"}'
    monkeypatch.setattr(
        jules, "MAX_JULES_PAGINATION_BYTES", len(first_page) + len(second_page) - 1
    )
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, content=first_page if calls == 1 else second_page)

    provider = _provider(handler)

    with pytest.raises(CloudProviderError, match=r"^Jules pagination safety limit exceeded$"):
        await provider.list_events("123")
    assert calls == 2
    await provider.aclose()


async def test_create_session_uses_discovered_source_and_never_enables_pr() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "sources": [
                        {
                            "name": "sources/github/acme/repo",
                            "id": "github/acme/repo",
                            "githubRepo": {
                                "owner": "acme",
                                "repo": "repo",
                                "defaultBranch": "main",
                            },
                        }
                    ]
                },
            )
        assert request.headers["X-Goog-Api-Key"] == SECRET
        assert request.url.path == "/v1alpha/sessions"
        assert request.read().decode() == (
            '{"prompt":"Fix the focused test","sourceContext":'
            '{"source":"sources/github/acme/repo","githubRepoContext":'
            '{"startingBranch":"main"}},"automationMode":"AUTOMATION_MODE_UNSPECIFIED",'
            '"title":"Focused fix","requirePlanApproval":true}'
        )
        return httpx.Response(
            200,
            json={
                "name": "sessions/123",
                "id": "123",
                "state": "QUEUED",
                "url": "https://jules.google.com/session/123",
            },
        )

    provider = _provider(handler)
    await provider.list_sources()
    task = await provider.create_task(_request())

    assert task.provider_id == "123"
    assert task.state is CloudTaskState.QUEUED
    assert task.web_url == "https://jules.google.com/session/123"
    assert [request.method for request in requests] == ["GET", "POST"]
    await provider.aclose()


async def test_create_rejects_source_that_was_not_discovered_without_http() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500)

    provider = _provider(handler)

    with pytest.raises(CloudNotFoundError, match="discovered"):
        await provider.create_task(_request())
    assert calls == 0
    await provider.aclose()


@pytest.mark.parametrize(
    ("provider_state", "normalized"),
    [
        ("STATE_UNSPECIFIED", CloudTaskState.UNKNOWN),
        ("QUEUED", CloudTaskState.QUEUED),
        ("PLANNING", CloudTaskState.PLANNING),
        ("AWAITING_PLAN_APPROVAL", CloudTaskState.AWAITING_APPROVAL),
        ("AWAITING_USER_FEEDBACK", CloudTaskState.AWAITING_INPUT),
        ("IN_PROGRESS", CloudTaskState.RUNNING),
        ("PAUSED", CloudTaskState.PAUSED),
        ("FAILED", CloudTaskState.FAILED),
        ("COMPLETED", CloudTaskState.COMPLETED),
        ("NEW_FUTURE_STATE", CloudTaskState.UNKNOWN),
    ],
)
async def test_get_task_maps_every_jules_state(
    provider_state: str, normalized: CloudTaskState
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/v1alpha/sessions/123"
        return httpx.Response(
            200,
            json={"name": "sessions/123", "id": "123", "state": provider_state},
        )

    provider = _provider(handler)
    task = await provider.get_task("123")

    assert task.state is normalized
    await provider.aclose()


async def test_get_task_maps_safe_failure_and_provider_outputs() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "name": "sessions/123",
                "id": "123",
                "state": "FAILED",
                "outputs": [
                    {
                        "pullRequest": {
                            "url": "https://github.com/acme/repo/pull/7",
                            "title": "Provider-created output",
                            "description": "Existing provider output",
                        }
                    }
                ],
            },
        )

    provider = _provider(handler)
    task = await provider.get_task("123")

    assert task.safe_error == "Jules task failed"
    assert task.outputs == ()
    await provider.aclose()


async def test_create_http_5xx_is_ambiguous_and_never_retried() -> None:
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "sources": [
                        {
                            "name": "sources/github/acme/repo",
                            "githubRepo": {"defaultBranch": "main"},
                        }
                    ]
                },
            )
        return httpx.Response(503, json={"error": {"message": SECRET}})

    provider = _provider(handler)
    await provider.list_sources()
    with pytest.raises(CloudTransientError, match="outcome is unknown") as caught:
        await provider.create_task(_request())
    assert SECRET not in str(caught.value)
    assert methods == ["GET", "POST"]
    await provider.aclose()


async def test_messages_and_plan_approval_use_exact_post_paths_and_payloads() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(200, json={})
        return httpx.Response(
            200,
            json={"name": "sessions/123", "id": "123", "state": "IN_PROGRESS"},
        )

    provider = _provider(handler)
    messaged = await provider.send_message("123", "Use the narrow fix")
    approved = await provider.approve_plan("123")

    assert messaged.state is approved.state is CloudTaskState.RUNNING
    assert [(request.method, request.url.path) for request in requests] == [
        ("POST", "/v1alpha/sessions/123:sendMessage"),
        ("GET", "/v1alpha/sessions/123"),
        ("POST", "/v1alpha/sessions/123:approvePlan"),
        ("GET", "/v1alpha/sessions/123"),
    ]
    assert json.loads(requests[0].content) == {"prompt": "Use the narrow fix"}
    assert json.loads(requests[2].content) == {}
    await provider.aclose()


async def test_paginated_activities_map_patch_base_commit_and_bash_output() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("pageToken") == "activity-page-2":
            return httpx.Response(
                200,
                json={
                    "activities": [
                        {
                            "name": "sessions/123/activities/a2",
                            "id": "a2",
                            "createTime": "2026-08-25T12:01:00Z",
                            "originator": "agent",
                            "description": "Tests passed",
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "activities": [
                    {
                        "name": "sessions/123/activities/a1",
                        "id": "a1",
                        "createTime": "2026-08-25T12:00:00Z",
                        "originator": "agent",
                        "description": "Created changes",
                        "artifacts": [
                            {
                                "changeSet": {
                                    "source": "sources/github/acme/repo",
                                    "gitPatch": {
                                        "baseCommitId": "abc123",
                                        "unidiffPatch": "diff --git a/a.py b/a.py",
                                        "suggestedCommitMessage": "Fix a",
                                    },
                                }
                            },
                            {
                                "bashOutput": {
                                    "command": "pytest -q",
                                    "output": "1 passed",
                                    "exitCode": 0,
                                }
                            },
                        ],
                    }
                ],
                "nextPageToken": "activity-page-2",
            },
        )

    provider = _provider(handler)
    events = await provider.list_events("123")

    assert [event.provider_event_id for event in events] == ["a1", "a2"]
    patch, log = events[0].artifacts
    assert patch.kind == "patch"
    assert patch.media_type == "text/x-diff"
    assert patch.base_commit == "abc123"
    assert patch.checksum == "e50bcdc9109629154778f44e6dbc671e4aa7f5252fe5f55eb7a0b435c98cca72"
    assert patch.patch == "diff --git a/a.py b/a.py"
    assert log.kind == "log"
    assert log.media_type == "text/plain"
    assert log.text == "$ pytest -q\n1 passed\n[exit code: 0]"
    await provider.aclose()


async def test_api_key_is_redacted_from_repr_errors_and_request_repr() -> None:
    captured_request: httpx.Request | None = None

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_request
        captured_request = request
        return httpx.Response(
            400,
            json={"error": {"message": f"bad credential {SECRET}"}},
        )

    provider = _provider(handler, max_get_attempts=1)

    with pytest.raises(CloudProviderError) as caught:
        await provider.get_task("123")
    assert SECRET not in repr(provider)
    assert SECRET not in repr(provider.api_key)
    assert SECRET not in str(caught.value)
    assert SECRET not in repr(caught.value)
    assert captured_request is not None
    assert SECRET not in repr(captured_request)
    await provider.aclose()


async def test_transport_error_is_typed_and_does_not_leak_api_key() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"connection rejected {SECRET}", request=request)

    provider = _provider(handler, max_get_attempts=1)

    with pytest.raises(CloudTransientError) as caught:
        await provider.get_task("123")
    assert SECRET not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    await provider.aclose()


async def test_get_retries_boundedly_for_provider_unavailable() -> None:
    attempts = 0
    sleeps: list[float] = []

    async def sleep(delay: float) -> None:
        sleeps.append(delay)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return httpx.Response(503, json={"error": {"message": SECRET}})
        return httpx.Response(
            200,
            json={"name": "sessions/123", "id": "123", "state": "COMPLETED"},
        )

    provider = _provider(handler, sleep=sleep)
    task = await provider.get_task("123")

    assert task.state is CloudTaskState.COMPLETED
    assert attempts == 3
    assert sleeps == [0.1, 0.2]
    await provider.aclose()


async def test_create_post_is_never_retried() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "sources": [
                        {
                            "name": "sources/github/acme/repo",
                            "githubRepo": {
                                "owner": "acme",
                                "repo": "repo",
                                "defaultBranch": "main",
                            },
                        }
                    ]
                },
            )
        assert "Idempotency-Key" not in request.headers
        assert "X-Goog-Request-Id" not in request.headers
        return httpx.Response(503, json={"error": {"message": SECRET}})

    provider = _provider(handler)
    await provider.list_sources()

    with pytest.raises(CloudTransientError, match="outcome is unknown"):
        await provider.create_task(_request())
    assert attempts == 2
    await provider.aclose()


async def test_create_post_transport_failure_reports_unknown_outcome_without_retry() -> None:
    post_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_attempts
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "sources": [
                        {
                            "name": "sources/github/acme/repo",
                            "githubRepo": {"defaultBranch": "main"},
                        }
                    ]
                },
            )
        post_attempts += 1
        raise httpx.ReadError("connection lost after request send", request=request)

    provider = _provider(handler)
    await provider.list_sources()

    with pytest.raises(
        CloudTransientError,
        match=r"^Jules POST outcome is unknown; request was not retried$",
    ):
        await provider.create_task(_request())
    assert post_attempts == 1
    await provider.aclose()


async def test_429_fails_closed_without_retry_or_fallback() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, json={"error": {"message": "upgrade account"}})

    provider = _provider(handler)

    with pytest.raises(CloudQuotaRefusal, match="quota"):
        await provider.get_task("123")
    assert attempts == 1
    await provider.aclose()


async def test_quota_shaped_403_fails_closed_without_retry_or_fallback() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            403,
            json={"error": {"status": "RESOURCE_EXHAUSTED", "message": "upgrade account"}},
        )

    provider = _provider(handler)

    with pytest.raises(CloudQuotaRefusal, match="quota"):
        await provider.get_task("123")
    assert attempts == 1
    await provider.aclose()


async def test_default_client_has_an_explicit_finite_timeout() -> None:
    provider = JulesCloudCodingProvider(api_key=JulesApiKey(SECRET))

    assert provider._client.timeout.connect == 30.0
    assert provider._client.timeout.read == 30.0
    assert provider._client.timeout.write == 30.0
    assert provider._client.timeout.pool == 30.0
    await provider.aclose()


async def test_jules_rejects_unbounded_patch_activity() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "activities": [
                    {
                        "id": "activity-1",
                        "createTime": "2026-08-25T00:00:00Z",
                        "artifacts": [{"changeSet": {"gitPatch": {"unidiffPatch": "x" * 65_537}}}],
                    }
                ]
            },
        )

    provider = _provider(handler)

    with pytest.raises(CloudProviderError, match="patch payload limit"):
        await provider.list_events("123")
    await provider.aclose()


@pytest.mark.parametrize(
    ("status", "error_type"),
    [
        (401, CloudAuthenticationError),
        (403, CloudAuthenticationError),
        (404, CloudNotFoundError),
        (409, CloudConflictError),
        (500, CloudProviderUnavailable),
        (400, CloudProviderError),
    ],
)
async def test_http_failures_are_normalized(status: int, error_type: type[Exception]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": {"message": SECRET}})

    provider = _provider(handler, max_get_attempts=1)

    with pytest.raises(error_type) as caught:
        await provider.get_task("123")
    assert SECRET not in str(caught.value)
    await provider.aclose()


async def test_jules_cancel_is_typed_unsupported_without_http() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500)

    provider = _provider(handler)

    with pytest.raises(CloudCapabilityUnsupported, match="cancel"):
        await provider.cancel_task("123")
    assert calls == 0
    await provider.aclose()
