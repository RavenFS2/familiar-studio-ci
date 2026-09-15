"""Hoplite REST implementation of the cloud coding provider contract.

Hoplite is a cloud coding-agent platform: a *thread* is created against a
*project* (a Hoplite object already bound to a GitHub repository), runs in
Hoplite's own sandbox, and delivers its work as a **pull request**. Three
consequences shape this adapter:

- There is no patch output. Where Jules hands Studio a unidiff, Hoplite hands
  it a PR URL, so :attr:`HopliteCloudCodingProvider.capabilities` advertises
  ``patch=False`` / ``pull_request=True`` and ``create_task`` refuses a
  patch-mode request outright rather than pretending.
- The public API is fire-and-read: it exposes thread creation and reads, but no
  follow-up message, no plan approval and no cancel. Those three contract
  operations fail closed with :class:`CloudCapabilityUnsupported`.
- A project can bind several GitHub repositories while a thread runs against
  exactly one of them, so Studio sees one source per (project, repository)
  pair and the source id carries both.

The adapter never merges anything: every created thread pins ``autoFix`` and
``autoMerge`` to ``False`` so a human always decides what lands.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import httpx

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
from omnigent.cloud_execution.models import (
    MAX_CLOUD_TEXT_PAYLOAD,
    CloudCapabilities,
    CloudEvent,
    CloudSource,
    CloudTask,
    CloudTaskState,
    CreateCloudTask,
)

DEFAULT_HOPLITE_BASE_URL = "https://api.hoplite.sh"
DEFAULT_HOPLITE_TIMEOUT_SECONDS = 30.0
HOPLITE_SOURCE_PREFIX = "sources/hoplite/"
MESSAGE_PAGE_LIMIT = 200
MAX_HOPLITE_PAGINATION_PAGES = 50
MAX_HOPLITE_PAGINATION_ITEMS = 5_000
MAX_HOPLITE_PAGINATION_BYTES = 8 * 1024 * 1024
_PAGINATION_SAFETY_ERROR = "Hoplite pagination safety limit exceeded"
_REASONING_MODES = frozenset({"off", "none", "minimal", "low", "medium", "high", "xhigh", "max"})
_SPEEDS = frozenset({"standard", "fast"})
# Hoplite thread statuses (OpenAPI ``ThreadStatus``). ``archived`` is deliberately
# NOT mapped to COMPLETED: an archived thread may have been closed without ever
# delivering, and claiming success for it would be the one lie that matters.
_STATE_MAP = {
    "queued": CloudTaskState.QUEUED,
    "running": CloudTaskState.RUNNING,
    "waiting": CloudTaskState.AWAITING_INPUT,
    "blocked": CloudTaskState.PAUSED,
    "ready": CloudTaskState.COMPLETED,
    "failed": CloudTaskState.FAILED,
    "archived": CloudTaskState.UNKNOWN,
}


class HopliteApiKey:
    """Secret-bearing Hoplite credential boundary."""

    __slots__ = ("__value",)

    def __init__(self, value: str) -> None:
        if not value.strip():
            raise ValueError("Hoplite API key must not be blank")
        self.__value = value

    def __repr__(self) -> str:
        return "HopliteApiKey([REDACTED])"

    def _header_value(self) -> str:
        return self.__value


class HopliteCloudCodingProvider:
    """Hoplite REST adapter with normalized tasks, events, and failures."""

    def __init__(
        self,
        *,
        api_key: HopliteApiKey,
        client: httpx.AsyncClient | None = None,
        base_url: str = DEFAULT_HOPLITE_BASE_URL,
        model: str | None = None,
        reasoning_mode: str | None = None,
        speed: str | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        max_get_attempts: int = 3,
    ) -> None:
        if max_get_attempts < 1:
            raise ValueError("max_get_attempts must be positive")
        if model is not None and not model.strip():
            raise ValueError("Hoplite model must not be blank when given")
        if reasoning_mode is not None and reasoning_mode not in _REASONING_MODES:
            raise ValueError("Hoplite reasoning mode is not one the API accepts")
        if speed is not None and speed not in _SPEEDS:
            raise ValueError("Hoplite agent speed is not one the API accepts")
        self._api_key = api_key
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(DEFAULT_HOPLITE_TIMEOUT_SECONDS)
        )
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._reasoning_mode = reasoning_mode
        self._speed = speed
        self._sleep = sleep
        self._max_get_attempts = max_get_attempts
        # Discovery state, mirroring the Jules adapter: a task may only be
        # created against a source this process has actually seen, so a caller
        # cannot dispatch work at an arbitrary project id.
        self._known_projects: dict[str, str] = {}
        self._known_source_branches: dict[str, frozenset[str]] = {}

    def __repr__(self) -> str:
        return f"HopliteCloudCodingProvider(base_url={self._base_url!r})"

    @property
    def api_key(self) -> HopliteApiKey:
        return self._api_key

    @property
    def model(self) -> str | None:
        return self._model

    @property
    def capabilities(self) -> CloudCapabilities:
        return CloudCapabilities(
            private_github=True,
            polling=True,
            streaming=False,
            cancel=False,
            patch=False,
            branch=True,
            pull_request=True,
            artifacts=False,
            logs=True,
            plan_approval=False,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def list_sources(self) -> tuple[CloudSource, ...]:
        """Expose every repository a Hoplite project binds as one cloud source.

        A thread runs against exactly one repository, so a project binding
        several is not ambiguous: it is several sources, one per repository,
        each carrying its project in the source id. A repository whose full
        name is not ``owner/name`` is skipped rather than reported with an
        identity that would be a guess, and a project binding none simply
        contributes no source.
        """
        data, _ = await self._request_json("GET", "/api/projects")
        sources: list[CloudSource] = []
        for raw_project in _list_of_dicts(data.get("projects")):
            project_id = raw_project.get("id")
            if not isinstance(project_id, str) or not project_id:
                raise CloudProviderError("Hoplite project omitted its ID")
            if "/" in project_id:
                continue
            raw_default = raw_project.get("defaultBranch")
            default_branch = raw_default if isinstance(raw_default, str) and raw_default else None
            for raw_repo in _list_of_dicts(raw_project.get("repos")):
                repo_full_name = raw_repo.get("repoFullName")
                if not isinstance(repo_full_name, str) or repo_full_name.count("/") != 1:
                    continue
                owner, name = repo_full_name.split("/")
                if not owner or not name:
                    continue
                repo_branch = raw_repo.get("branch")
                branches = tuple(
                    dict.fromkeys(
                        branch
                        for branch in (
                            default_branch,
                            repo_branch if isinstance(repo_branch, str) else None,
                        )
                        if branch
                    )
                )
                sources.append(
                    CloudSource(
                        provider_id=f"{HOPLITE_SOURCE_PREFIX}{project_id}/{repo_full_name}",
                        display_name=repo_full_name,
                        private=None,
                        default_branch=default_branch,
                        branches=branches,
                    )
                )
        self._known_projects.update(
            (source.provider_id, source.display_name) for source in sources
        )
        self._known_source_branches.update(
            (
                source.provider_id,
                frozenset(
                    source.branches
                    or ((source.default_branch,) if source.default_branch is not None else ())
                ),
            )
            for source in sources
        )
        return tuple(sources)

    async def create_task(self, request: CreateCloudTask) -> CloudTask:
        repo_full_name = self._known_projects.get(request.provider_source_id)
        if repo_full_name is None:
            raise CloudNotFoundError("Hoplite project must be discovered before task creation")
        if request.output_mode != "pull_request":
            # Hoplite has no patch endpoint at all: its deliverable is a PR.
            raise CloudCapabilityUnsupported(request.output_mode)
        if request.require_plan_approval:
            raise CloudCapabilityUnsupported("plan_approval")
        branches = self._known_source_branches.get(request.provider_source_id, frozenset())
        if request.starting_branch not in branches:
            raise CloudNotFoundError("Hoplite starting branch was not declared by the project")
        payload: dict[str, Any] = {
            "projectId": _project_id(request.provider_source_id),
            "prompt": request.prompt,
            "repos": [{"repoFullName": repo_full_name, "branch": request.starting_branch}],
            # A cloud agent never lands work on its own here: the human reviews
            # and merges the pull request it opens.
            "autoFix": False,
            "autoMerge": False,
        }
        if request.title is not None:
            payload["title"] = request.title
        if self._model is not None:
            payload["model"] = self._model
        if self._reasoning_mode is not None:
            payload["reasoning"] = {"mode": self._reasoning_mode}
        if self._speed is not None:
            payload["speed"] = self._speed
        # Hoplite documents no create-thread idempotency key, so an uncertain
        # POST is never retried: a lost response may have created the thread.
        data, _ = await self._request_json("POST", "/api/threads", json_body=payload)
        return _map_task(_required_dict(data, "thread"))

    async def get_task(self, provider_id: str) -> CloudTask:
        thread_id = _thread_id(provider_id)
        data, _ = await self._request_json("GET", f"/api/threads/{thread_id}")
        return _map_task(_required_dict(data, "thread"))

    async def list_events(self, provider_id: str) -> tuple[CloudEvent, ...]:
        thread_id = _thread_id(provider_id)
        events: list[CloudEvent] = []
        cursor: str | None = None
        pages = 0
        aggregate_bytes = 0
        while True:
            if pages >= MAX_HOPLITE_PAGINATION_PAGES:
                raise CloudProviderError(_PAGINATION_SAFETY_ERROR)
            params = {"limit": str(MESSAGE_PAGE_LIMIT)}
            if cursor is not None:
                params["cursor"] = cursor
            data, payload_bytes = await self._request_json(
                "GET",
                f"/api/threads/{thread_id}/messages",
                params=params,
                max_response_bytes=MAX_HOPLITE_PAGINATION_BYTES - aggregate_bytes,
            )
            pages += 1
            aggregate_bytes += payload_bytes
            page = _list_of_dicts(data.get("messages"))
            if not page:
                # A truthful ``hasMore`` with an empty page would otherwise spin.
                return tuple(events)
            if len(events) + len(page) > MAX_HOPLITE_PAGINATION_ITEMS:
                raise CloudProviderError(_PAGINATION_SAFETY_ERROR)
            events.extend(_map_event(message) for message in page)
            if data.get("hasMore") is not True:
                return tuple(events)
            next_cursor = events[-1].provider_event_id
            if next_cursor == cursor:
                raise CloudProviderError(_PAGINATION_SAFETY_ERROR)
            cursor = next_cursor

    async def send_message(self, provider_id: str, message: str) -> CloudTask:
        del provider_id, message
        # The public API exposes message reads only; a thread is one-shot.
        raise CloudCapabilityUnsupported("send_message")

    async def approve_plan(self, provider_id: str) -> CloudTask:
        del provider_id
        raise CloudCapabilityUnsupported("plan_approval")

    async def cancel_task(self, provider_id: str) -> CloudTask:
        del provider_id
        raise CloudCapabilityUnsupported("cancel")

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        max_response_bytes: int | None = None,
    ) -> tuple[dict[str, Any], int]:
        response_limit = (
            MAX_HOPLITE_PAGINATION_BYTES if max_response_bytes is None else max_response_bytes
        )
        attempts = self._max_get_attempts if method == "GET" else 1
        for attempt in range(attempts):
            response: httpx.Response | None = None
            value: object | None = None
            payload_bytes = 0
            try:
                request = self._client.build_request(
                    method,
                    f"{self._base_url}{path}",
                    headers={"X-Api-Key": self._api_key._header_value()},
                    params=params,
                    json=json_body,
                )
                response = await self._client.send(request, stream=True)
                value, payload_bytes = await _read_bounded_json(response, response_limit)
            except (httpx.TimeoutException, httpx.TransportError):
                if method == "GET" and attempt + 1 < attempts:
                    await self._sleep(_retry_delay(attempt))
                    continue
            finally:
                if response is not None:
                    await response.aclose()
            if response is None or value is None:
                if method == "POST":
                    raise CloudTransientError(
                        "Hoplite POST outcome is unknown; request was not retried"
                    )
                raise CloudTransientError("Hoplite transport request failed")

            if response.status_code < 400:
                if payload_bytes == 0:
                    return {}, 0
                if not isinstance(value, dict):
                    raise CloudProviderError("Hoplite returned an invalid response")
                return value, payload_bytes

            if response.status_code >= 500 and method == "GET" and attempt + 1 < attempts:
                await self._sleep(_retry_delay(attempt))
                continue
            if response.status_code >= 500 and method == "POST":
                raise CloudTransientError(
                    "Hoplite POST outcome is unknown; request was not retried"
                )
            _raise_http_error(response.status_code)
        raise CloudProviderUnavailable("Hoplite provider unavailable")


def _retry_delay(attempt: int) -> float:
    return 0.1 * (2**attempt)


async def _read_bounded_json(response: httpx.Response, limit: int) -> tuple[object | None, int]:
    content = bytearray()
    async for chunk in response.aiter_bytes():
        if len(content) + len(chunk) > limit:
            raise CloudProviderError(_PAGINATION_SAFETY_ERROR)
        content.extend(chunk)
    if not content:
        return {}, 0
    try:
        return json.loads(content), len(content)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise CloudProviderError("Hoplite returned an invalid response") from exc


def _raise_http_error(status_code: int) -> None:
    if status_code in {401, 403}:
        raise CloudAuthenticationError("Hoplite authentication or access refused")
    if status_code == 402:
        # Prepaid credits exhausted or the plan does not cover the request.
        raise CloudQuotaRefusal("Hoplite refused the operation for payment or credit")
    if status_code == 404:
        raise CloudNotFoundError("Hoplite project or thread not found")
    if status_code == 409:
        raise CloudConflictError("Hoplite operation conflicts with thread state")
    if status_code == 413:
        raise CloudProviderError("Hoplite refused an oversized request")
    if status_code == 429:
        raise CloudQuotaRefusal("Hoplite quota or rate limit refused the operation")
    if status_code >= 500:
        raise CloudProviderUnavailable("Hoplite provider unavailable")
    raise CloudProviderError(f"Hoplite provider returned HTTP {status_code}")


def _project_id(provider_source_id: str) -> str:
    """Return the project a ``sources/hoplite/<project>/<owner>/<name>`` id names."""
    value = provider_source_id.removeprefix(HOPLITE_SOURCE_PREFIX)
    parts = value.split("/")
    if len(parts) != 3 or not all(parts) or any(part in {".", ".."} for part in parts):
        raise ValueError("invalid Hoplite source ID")
    return parts[0]


def _thread_id(provider_id: str) -> str:
    value = provider_id.removeprefix("threads/")
    if not value or "/" in value or value in {".", ".."}:
        raise ValueError("invalid Hoplite thread ID")
    return value


def _map_task(thread: dict[str, Any]) -> CloudTask:
    provider_id = thread.get("id")
    if not isinstance(provider_id, str) or not provider_id:
        raise CloudProviderError("Hoplite response omitted the thread ID")
    raw_status = thread.get("status")
    state = (
        _STATE_MAP.get(raw_status, CloudTaskState.UNKNOWN)
        if isinstance(raw_status, str)
        else CloudTaskState.UNKNOWN
    )
    web_url = _pull_request_url(thread)
    safe_error = "Hoplite thread failed" if state is CloudTaskState.FAILED else None
    return CloudTask(
        provider_id=provider_id,
        state=state,
        web_url=web_url,
        outputs=(),
        safe_error=safe_error,
    )


def _pull_request_url(thread: dict[str, Any]) -> str | None:
    primary = thread.get("primaryPullRequest")
    candidates: list[dict[str, Any]] = []
    if isinstance(primary, dict):
        candidates.append(primary)
    candidates.extend(_list_of_dicts(thread.get("pullRequests")))
    for candidate in candidates:
        url = candidate.get("url")
        if isinstance(url, str) and url.startswith("https://"):
            return url
    return None


def _map_event(message: dict[str, Any]) -> CloudEvent:
    event_id = message.get("id")
    if not isinstance(event_id, str) or not event_id:
        raise CloudProviderError("Hoplite message omitted its ID")
    raw_time = message.get("createdAt")
    if not isinstance(raw_time, str) or not raw_time:
        raise CloudProviderError("Hoplite message omitted createdAt")
    try:
        timestamp = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CloudProviderError("Hoplite message has an invalid timestamp") from exc
    if timestamp.tzinfo is None:
        raise CloudProviderError("Hoplite message timestamp is not timezone-aware")
    role = message.get("role")
    originator = role if isinstance(role, str) and role else "system"
    kind = message.get("kind")
    tool_name = message.get("toolName")
    content = message.get("content")
    label = kind if isinstance(kind, str) and kind else "message"
    if isinstance(tool_name, str) and tool_name:
        label = f"{label}:{tool_name}"
    body = content if isinstance(content, str) and content.strip() else "(no content)"
    return CloudEvent(
        provider_event_id=event_id,
        timestamp=timestamp,
        originator=originator,
        description=_bounded_text(f"[{label}] {body}"),
        artifacts=(),
    )


def _bounded_text(value: str) -> str:
    if len(value) <= MAX_CLOUD_TEXT_PAYLOAD:
        return value
    return f"{value[: MAX_CLOUD_TEXT_PAYLOAD - 14]}\n[truncated]"


def _list_of_dicts(value: object) -> tuple[dict[str, Any], ...]:
    if not isinstance(value, list):
        return ()
    return tuple(item for item in value if isinstance(item, dict))


def _required_dict(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key)
    if not isinstance(value, dict):
        raise CloudProviderError(f"Hoplite response omitted {key}")
    return value
