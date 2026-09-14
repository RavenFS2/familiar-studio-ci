from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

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
from omnigent.cloud_execution.hoplite import HopliteApiKey, HopliteCloudCodingProvider
from omnigent.cloud_execution.models import CloudTaskState, CreateCloudTask

SECRET = "hop_test_key_never_log"
BASE_URL = "https://mock.invalid"
PROJECT_ID = "prj_123"
SOURCE_ID = f"sources/hoplite/{PROJECT_ID}/acme/repo"


def _provider(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    model: str | None = None,
    reasoning_mode: str | None = None,
    speed: str | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    max_get_attempts: int = 3,
) -> HopliteCloudCodingProvider:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return HopliteCloudCodingProvider(
        api_key=HopliteApiKey(SECRET),
        client=client,
        base_url=BASE_URL,
        model=model,
        reasoning_mode=reasoning_mode,
        speed=speed,
        sleep=sleep,
        max_get_attempts=max_get_attempts,
    )


def _projects_payload(
    *,
    repos: list[dict[str, str]] | None = None,
    default_branch: str | None = "main",
    extra_projects: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    project: dict[str, Any] = {
        "id": PROJECT_ID,
        "name": "Familiar Studio",
        "previewPort": 3000,
        "defaultBranch": default_branch,
        "repos": [{"repoFullName": "acme/repo", "branch": "main"}] if repos is None else repos,
    }
    return {"ok": True, "projects": [project, *(extra_projects or [])]}


def _thread_payload(
    *,
    status: str = "queued",
    pull_requests: list[dict[str, Any]] | None = None,
    primary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "ok": True,
        "thread": {
            "id": "thr_42",
            "projectId": PROJECT_ID,
            "status": status,
            "waitingOn": [],
            "blockedOn": [],
            "pendingWakeups": 0,
            "tasks": [],
            "pullRequests": pull_requests or [],
            "primaryPullRequest": primary,
            "modelId": "gpt-6-astra",
        },
    }


def _request(
    *,
    output_mode: str = "pull_request",
    require_plan_approval: bool = False,
    branch: str = "main",
    source_id: str = SOURCE_ID,
) -> CreateCloudTask:
    return CreateCloudTask(
        prompt="Fix the focused test",
        provider_source_id=source_id,
        starting_branch=branch,
        title="Focused fix",
        require_plan_approval=require_plan_approval,
        output_mode=output_mode,
    )


@pytest.fixture(autouse=True)
def _forbid_real_http(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail_if_called(*args: object, **kwargs: object) -> httpx.Response:
        raise AssertionError("cloud execution tests must not access the network")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fail_if_called)


def test_api_key_redacts_its_value() -> None:
    key = HopliteApiKey(SECRET)
    assert SECRET not in repr(key)
    with pytest.raises(ValueError):
        HopliteApiKey("   ")


def test_capabilities_declare_pull_requests_and_no_patch() -> None:
    provider = _provider(lambda request: httpx.Response(200, json={"ok": True}))
    caps = provider.capabilities
    assert caps.patch is False
    assert caps.pull_request is True
    assert caps.branch is True
    assert caps.cancel is False
    assert caps.streaming is False
    assert caps.plan_approval is False
    assert caps.polling is True


def test_list_sources_maps_every_repository_a_project_binds() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json=_projects_payload(
                extra_projects=[
                    {
                        "id": "prj_multi",
                        "name": "two repos",
                        "previewPort": 3001,
                        "repos": [
                            {"repoFullName": "acme/one"},
                            {"repoFullName": "acme/two"},
                        ],
                    },
                    {"id": "prj_none", "name": "unconnected", "previewPort": 3002, "repos": []},
                ]
            ),
        )

    provider = _provider(handler)
    sources = asyncio.run(provider.list_sources())

    assert [source.provider_id for source in sources] == [
        SOURCE_ID,
        "sources/hoplite/prj_multi/acme/one",
        "sources/hoplite/prj_multi/acme/two",
    ]
    assert [source.display_name for source in sources[1:]] == ["acme/one", "acme/two"]
    assert sources[0].display_name == "acme/repo"
    assert sources[0].default_branch == "main"
    assert sources[0].branches == ("main",)
    assert seen[0].url.path == "/api/projects"
    assert seen[0].headers["X-Api-Key"] == SECRET


def test_list_sources_advertises_project_declared_branches() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_projects_payload(
                repos=[{"repoFullName": "acme/repo", "branch": "develop"}],
                default_branch="main",
            ),
        )

    sources = asyncio.run(_provider(handler).list_sources())
    assert set(sources[0].branches) == {"main", "develop"}


def test_create_task_requires_a_discovered_source() -> None:
    provider = _provider(lambda request: httpx.Response(200, json={"ok": True}))
    with pytest.raises(CloudNotFoundError):
        asyncio.run(provider.create_task(_request()))


def test_create_task_rejects_patch_output_and_plan_approval() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_projects_payload())

    provider = _provider(handler)
    asyncio.run(provider.list_sources())

    with pytest.raises(CloudCapabilityUnsupported) as patch_error:
        asyncio.run(provider.create_task(_request(output_mode="patch")))
    assert patch_error.value.capability == "patch"

    with pytest.raises(CloudCapabilityUnsupported) as approval_error:
        asyncio.run(provider.create_task(_request(require_plan_approval=True)))
    assert approval_error.value.capability == "plan_approval"


def test_create_task_rejects_an_undiscovered_branch() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_projects_payload())

    provider = _provider(handler)
    asyncio.run(provider.list_sources())
    with pytest.raises(CloudNotFoundError):
        asyncio.run(provider.create_task(_request(branch="nope")))


def test_create_task_posts_a_bounded_thread_and_never_auto_merges() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/projects":
            return httpx.Response(200, json=_projects_payload())
        assert request.url.path == "/api/threads"
        assert request.method == "POST"
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json=_thread_payload())

    provider = _provider(handler, model="gpt-6-astra", reasoning_mode="high", speed="standard")
    asyncio.run(provider.list_sources())
    task = asyncio.run(provider.create_task(_request()))

    assert task.provider_id == "thr_42"
    assert task.state is CloudTaskState.QUEUED
    body = bodies[0]
    assert body["projectId"] == PROJECT_ID
    assert body["prompt"] == "Fix the focused test"
    assert body["title"] == "Focused fix"
    assert body["repos"] == [{"repoFullName": "acme/repo", "branch": "main"}]
    assert body["autoFix"] is False
    assert body["autoMerge"] is False
    assert body["model"] == "gpt-6-astra"
    assert body["reasoning"] == {"mode": "high"}
    assert body["speed"] == "standard"


def test_create_task_omits_the_model_when_the_project_default_should_win() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/projects":
            return httpx.Response(200, json=_projects_payload())
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json=_thread_payload())

    provider = _provider(handler)
    asyncio.run(provider.list_sources())
    asyncio.run(provider.create_task(_request()))
    assert "model" not in bodies[0]
    assert "reasoning" not in bodies[0]


def test_create_task_never_retries_an_ambiguous_post() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/projects":
            return httpx.Response(200, json=_projects_payload())
        calls.append(request.method)
        return httpx.Response(503, json={"ok": False, "error": "unavailable"})

    provider = _provider(handler)
    asyncio.run(provider.list_sources())
    with pytest.raises(CloudTransientError):
        asyncio.run(provider.create_task(_request()))
    assert calls == ["POST"]


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("queued", CloudTaskState.QUEUED),
        ("running", CloudTaskState.RUNNING),
        ("waiting", CloudTaskState.AWAITING_INPUT),
        ("blocked", CloudTaskState.PAUSED),
        ("ready", CloudTaskState.COMPLETED),
        ("failed", CloudTaskState.FAILED),
        ("archived", CloudTaskState.UNKNOWN),
        ("something-new", CloudTaskState.UNKNOWN),
    ],
)
def test_get_task_normalizes_every_thread_status(status: str, expected: CloudTaskState) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/threads/thr_42"
        return httpx.Response(200, json=_thread_payload(status=status))

    task = asyncio.run(_provider(handler).get_task("thr_42"))
    assert task.state is expected
    if expected is CloudTaskState.FAILED:
        assert task.safe_error is not None


def test_get_task_exposes_the_pull_request_url() -> None:
    pull_request = {
        "number": 7,
        "url": "https://github.com/acme/repo/pull/7",
        "repoFullName": "acme/repo",
        "state": "open",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_thread_payload(
                status="ready", pull_requests=[pull_request], primary=pull_request
            ),
        )

    task = asyncio.run(_provider(handler).get_task("thr_42"))
    assert task.web_url == "https://github.com/acme/repo/pull/7"


def test_list_events_pages_messages_and_normalizes_them() -> None:
    pages = [
        {
            "ok": True,
            "hasMore": True,
            "messages": [
                {
                    "id": "msg_1",
                    "threadId": "thr_42",
                    "role": "assistant",
                    "kind": "chat",
                    "content": "Reading the failing test",
                    "createdAt": "2026-09-07T10:00:00Z",
                }
            ],
        },
        {
            "ok": True,
            "hasMore": False,
            "messages": [
                {
                    "id": "msg_2",
                    "threadId": "thr_42",
                    "role": "tool",
                    "kind": "tool",
                    "toolName": "bash",
                    "content": "pytest -q",
                    "createdAt": "2026-09-07T10:01:00Z",
                }
            ],
        },
    ]
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200, json=pages[min(len(seen) - 1, 1)])

    events = asyncio.run(_provider(handler).list_events("thr_42"))
    assert [event.provider_event_id for event in events] == ["msg_1", "msg_2"]
    assert events[0].originator == "assistant"
    assert "Reading the failing test" in events[0].description
    assert events[1].artifacts == ()
    assert all(event.timestamp.tzinfo is not None for event in events)
    assert "limit=" in str(seen[0])
    assert "cursor=msg_1" in str(seen[1])


def test_unsupported_operations_fail_closed() -> None:
    provider = _provider(lambda request: httpx.Response(200, json={"ok": True}))
    for call in (
        provider.send_message("thr_42", "keep going"),
        provider.approve_plan("thr_42"),
        provider.cancel_task("thr_42"),
    ):
        with pytest.raises(CloudCapabilityUnsupported):
            asyncio.run(call)


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (401, CloudAuthenticationError),
        (403, CloudAuthenticationError),
        (402, CloudQuotaRefusal),
        (404, CloudNotFoundError),
        (409, CloudConflictError),
        (429, CloudQuotaRefusal),
        (400, CloudProviderError),
        (500, CloudProviderUnavailable),
    ],
)
def test_get_maps_http_failures_to_normalized_errors(
    status_code: int, expected: type[Exception]
) -> None:
    async def no_sleep(_seconds: float) -> None:
        return None

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"ok": False, "error": "boom"})

    provider = _provider(handler, sleep=no_sleep)
    with pytest.raises(expected):
        asyncio.run(provider.get_task("thr_42"))


def test_get_task_rejects_a_traversing_thread_id() -> None:
    provider = _provider(lambda request: httpx.Response(200, json=_thread_payload()))
    with pytest.raises(ValueError):
        asyncio.run(provider.get_task("../secrets"))
