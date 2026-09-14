"""Jules REST implementation of the cloud coding provider contract."""

from __future__ import annotations

import asyncio
import hashlib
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
    MAX_CLOUD_PATCH_PAYLOAD,
    MAX_CLOUD_TEXT_PAYLOAD,
    CloudArtifact,
    CloudCapabilities,
    CloudEvent,
    CloudSource,
    CloudTask,
    CloudTaskState,
    CreateCloudTask,
)

DEFAULT_JULES_BASE_URL = "https://jules.googleapis.com/v1alpha"
DEFAULT_JULES_TIMEOUT_SECONDS = 30.0
MAX_JULES_PAGINATION_PAGES = 100
MAX_JULES_PAGINATION_ITEMS = 10_000
MAX_JULES_PAGINATION_BYTES = 8 * 1024 * 1024
_PAGINATION_SAFETY_ERROR = "Jules pagination safety limit exceeded"
_STATE_MAP = {
    "STATE_UNSPECIFIED": CloudTaskState.UNKNOWN,
    "QUEUED": CloudTaskState.QUEUED,
    "PLANNING": CloudTaskState.PLANNING,
    "AWAITING_PLAN_APPROVAL": CloudTaskState.AWAITING_APPROVAL,
    "AWAITING_USER_FEEDBACK": CloudTaskState.AWAITING_INPUT,
    "IN_PROGRESS": CloudTaskState.RUNNING,
    "PAUSED": CloudTaskState.PAUSED,
    "FAILED": CloudTaskState.FAILED,
    "COMPLETED": CloudTaskState.COMPLETED,
}


class JulesApiKey:
    """Secret-bearing Jules credential boundary."""

    __slots__ = ("__value",)

    def __init__(self, value: str) -> None:
        if not value.strip():
            raise ValueError("Jules API key must not be blank")
        self.__value = value

    def __repr__(self) -> str:
        return "JulesApiKey([REDACTED])"

    def _header_value(self) -> str:
        return self.__value


class JulesCloudCodingProvider:
    """Jules REST adapter with normalized tasks, events, and failures."""

    def __init__(
        self,
        *,
        api_key: JulesApiKey,
        client: httpx.AsyncClient | None = None,
        base_url: str = DEFAULT_JULES_BASE_URL,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        max_get_attempts: int = 3,
    ) -> None:
        if max_get_attempts < 1:
            raise ValueError("max_get_attempts must be positive")
        self._api_key = api_key
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(DEFAULT_JULES_TIMEOUT_SECONDS)
        )
        self._base_url = base_url.rstrip("/")
        self._sleep = sleep
        self._max_get_attempts = max_get_attempts
        self._known_source_ids: set[str] = set()
        self._known_source_branches: dict[str, frozenset[str]] = {}

    def __repr__(self) -> str:
        return f"JulesCloudCodingProvider(base_url={self._base_url!r})"

    @property
    def api_key(self) -> JulesApiKey:
        return self._api_key

    @property
    def capabilities(self) -> CloudCapabilities:
        return CloudCapabilities(
            private_github=True,
            polling=True,
            streaming=False,
            cancel=False,
            patch=True,
            branch=False,
            pull_request=False,
            artifacts=True,
            logs=True,
            plan_approval=True,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def list_sources(self) -> tuple[CloudSource, ...]:
        sources: list[CloudSource] = []
        for raw_source in await self._paginate("/sources", "sources"):
            provider_id = _required_string(raw_source, "name")
            github_repo = raw_source.get("githubRepo")
            display_name = provider_id
            if isinstance(github_repo, dict):
                owner = github_repo.get("owner")
                repo = github_repo.get("repo")
                if isinstance(owner, str) and isinstance(repo, str):
                    display_name = f"{owner}/{repo}"
            private = github_repo.get("isPrivate") if isinstance(github_repo, dict) else None
            default_branch = (
                github_repo.get("defaultBranch") if isinstance(github_repo, dict) else None
            )
            raw_branches = github_repo.get("branches") if isinstance(github_repo, dict) else None
            branches = tuple(
                name
                for branch in (raw_branches if isinstance(raw_branches, list) else ())
                for name in (branch.get("name") if isinstance(branch, dict) else branch,)
                if isinstance(name, str) and name
            )
            sources.append(
                CloudSource(
                    provider_id=provider_id,
                    display_name=display_name,
                    private=private if isinstance(private, bool) else None,
                    default_branch=(
                        default_branch
                        if isinstance(default_branch, str) and default_branch
                        else None
                    ),
                    branches=branches,
                )
            )
        self._known_source_ids.update(source.provider_id for source in sources)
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
        if request.provider_source_id not in self._known_source_ids:
            raise CloudNotFoundError("Jules source must be discovered before task creation")
        branches = self._known_source_branches.get(request.provider_source_id, frozenset())
        if request.starting_branch not in branches:
            raise CloudNotFoundError("Jules starting branch was not discovered for the source")
        if request.output_mode != "patch":
            raise CloudCapabilityUnsupported(request.output_mode)
        payload: dict[str, Any] = {
            "prompt": request.prompt,
            "sourceContext": {
                "source": request.provider_source_id,
                "githubRepoContext": {"startingBranch": request.starting_branch},
            },
            "automationMode": "AUTOMATION_MODE_UNSPECIFIED",
        }
        if request.title is not None:
            payload["title"] = request.title
        payload["requirePlanApproval"] = request.require_plan_approval
        # Jules documents no create-session idempotency key. A lost response may leave the
        # session created, so never retry an uncertain POST automatically.
        data, _ = await self._request_json("POST", "/sessions", json_body=payload)
        return _map_task(data)

    async def get_task(self, provider_id: str) -> CloudTask:
        session_id = _session_id(provider_id)
        data, _ = await self._request_json("GET", f"/sessions/{session_id}")
        return _map_task(data)

    async def list_events(self, provider_id: str) -> tuple[CloudEvent, ...]:
        session_id = _session_id(provider_id)
        activities = await self._paginate(f"/sessions/{session_id}/activities", "activities")
        return tuple(_map_event(activity) for activity in activities)

    async def send_message(self, provider_id: str, message: str) -> CloudTask:
        if not message.strip():
            raise ValueError("message must not be blank")
        session_id = _session_id(provider_id)
        await self._request_json(
            "POST", f"/sessions/{session_id}:sendMessage", json_body={"prompt": message}
        )
        return await self.get_task(session_id)

    async def approve_plan(self, provider_id: str) -> CloudTask:
        session_id = _session_id(provider_id)
        await self._request_json("POST", f"/sessions/{session_id}:approvePlan", json_body={})
        return await self.get_task(session_id)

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
            MAX_JULES_PAGINATION_BYTES if max_response_bytes is None else max_response_bytes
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
                    headers={"X-Goog-Api-Key": self._api_key._header_value()},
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
                        "Jules POST outcome is unknown; request was not retried"
                    )
                raise CloudTransientError("Jules transport request failed")

            if response.status_code < 400:
                if payload_bytes == 0:
                    return {}, 0
                if not isinstance(value, dict):
                    raise CloudProviderError("Jules returned an invalid response")
                return value, payload_bytes

            if response.status_code >= 500 and method == "GET" and attempt + 1 < attempts:
                await self._sleep(_retry_delay(attempt))
                continue
            if response.status_code >= 500 and method == "POST":
                raise CloudTransientError("Jules POST outcome is unknown; request was not retried")
            _raise_http_error(response.status_code, value)
        raise CloudProviderUnavailable("Jules provider unavailable")

    async def _paginate(self, path: str, item_key: str) -> tuple[dict[str, Any], ...]:
        items: list[dict[str, Any]] = []
        page_token: str | None = None
        seen_tokens: set[str] = set()
        aggregate_bytes = 0
        pages = 0
        while True:
            if pages >= MAX_JULES_PAGINATION_PAGES:
                raise CloudProviderError(_PAGINATION_SAFETY_ERROR)
            remaining_bytes = MAX_JULES_PAGINATION_BYTES - aggregate_bytes
            params = {"pageToken": page_token} if page_token else None
            data, payload_bytes = await self._request_json(
                "GET", path, params=params, max_response_bytes=remaining_bytes
            )
            pages += 1
            aggregate_bytes += payload_bytes
            page_items = _list_of_dicts(data.get(item_key))
            if len(items) + len(page_items) > MAX_JULES_PAGINATION_ITEMS:
                raise CloudProviderError(_PAGINATION_SAFETY_ERROR)
            items.extend(page_items)
            next_token = data.get("nextPageToken")
            page_token = next_token if isinstance(next_token, str) and next_token else None
            if page_token is None:
                return tuple(items)
            if page_token in seen_tokens:
                raise CloudProviderError(_PAGINATION_SAFETY_ERROR)
            seen_tokens.add(page_token)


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
        raise CloudProviderError("Jules returned an invalid response") from exc


def _raise_http_error(status_code: int, value: object) -> None:
    if status_code == 403 and _is_quota_refusal(value):
        raise CloudQuotaRefusal("Jules quota or rate limit refused the operation")
    if status_code in {401, 403}:
        raise CloudAuthenticationError("Jules authentication or access refused")
    if status_code == 404:
        raise CloudNotFoundError("Jules source or task not found")
    if status_code == 409:
        raise CloudConflictError("Jules operation conflicts with task state")
    if status_code == 429:
        raise CloudQuotaRefusal("Jules quota or rate limit refused the operation")
    if status_code >= 500:
        raise CloudProviderUnavailable("Jules provider unavailable")
    raise CloudProviderError(f"Jules provider returned HTTP {status_code}")


def _is_quota_refusal(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    error = value.get("error")
    return isinstance(error, dict) and (
        error.get("status") == "RESOURCE_EXHAUSTED" or error.get("code") == 429
    )


def _session_id(provider_id: str) -> str:
    value = provider_id.removeprefix("sessions/")
    if not value or "/" in value or value in {".", ".."}:
        raise ValueError("invalid Jules session ID")
    return value


def _map_task(data: dict[str, Any]) -> CloudTask:
    name = data.get("name")
    raw_id = data.get("id")
    provider_id = raw_id if isinstance(raw_id, str) and raw_id else None
    if provider_id is None and isinstance(name, str):
        provider_id = _session_id(name)
    if provider_id is None:
        raise CloudProviderError("Jules response omitted the session ID")
    raw_state = data.get("state")
    state = (
        _STATE_MAP.get(raw_state, CloudTaskState.UNKNOWN)
        if isinstance(raw_state, str)
        else CloudTaskState.UNKNOWN
    )
    raw_url = data.get("url")
    web_url = raw_url if isinstance(raw_url, str) and raw_url else None
    safe_error = "Jules task failed" if state is CloudTaskState.FAILED else None
    # Jules documents no patch-only create flag. Studio never requests automation that
    # creates a PR and deliberately does not materialize unsolicited PR outputs.
    return CloudTask(
        provider_id=provider_id,
        state=state,
        web_url=web_url,
        outputs=(),
        safe_error=safe_error,
    )


def _map_event(data: dict[str, Any]) -> CloudEvent:
    raw_id = data.get("id")
    name = data.get("name")
    event_id = raw_id if isinstance(raw_id, str) and raw_id else None
    if event_id is None and isinstance(name, str):
        event_id = name.rsplit("/", 1)[-1]
    if not event_id:
        raise CloudProviderError("Jules activity omitted its ID")
    raw_time = _required_string(data, "createTime")
    try:
        timestamp = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CloudProviderError("Jules activity has an invalid timestamp") from exc
    originator = data.get("originator")
    description = data.get("description")
    return CloudEvent(
        provider_event_id=event_id,
        timestamp=timestamp,
        originator=originator if isinstance(originator, str) and originator else "system",
        description=description
        if isinstance(description, str) and description
        else "Jules activity",
        artifacts=tuple(
            artifact
            for raw_artifact in _list_of_dicts(data.get("artifacts"))
            for artifact in _map_artifacts(raw_artifact)
        ),
    )


def _map_artifacts(data: dict[str, Any]) -> tuple[CloudArtifact, ...]:
    mapped: list[CloudArtifact] = []
    change_set = data.get("changeSet")
    if isinstance(change_set, dict):
        git_patch = change_set.get("gitPatch")
        if isinstance(git_patch, dict):
            patch = git_patch.get("unidiffPatch")
            base_commit = git_patch.get("baseCommitId")
            if isinstance(patch, str) and patch:
                if len(patch) > MAX_CLOUD_PATCH_PAYLOAD:
                    raise CloudProviderError("Jules patch payload limit exceeded")
                mapped.append(
                    CloudArtifact(
                        kind="patch",
                        media_type="text/x-diff",
                        base_commit=base_commit if isinstance(base_commit, str) else None,
                        patch=patch,
                        checksum=hashlib.sha256(patch.encode()).hexdigest(),
                    )
                )
    bash_output = data.get("bashOutput")
    if isinstance(bash_output, dict):
        command = bash_output.get("command")
        output = bash_output.get("output")
        exit_code = bash_output.get("exitCode")
        if isinstance(command, str) and isinstance(output, str) and isinstance(exit_code, int):
            text = _bounded_text(f"$ {command}\n{output}\n[exit code: {exit_code}]")
            mapped.append(CloudArtifact(kind="log", media_type="text/plain", text=text))
    return tuple(mapped)


def _bounded_text(value: str) -> str:
    if len(value) <= MAX_CLOUD_TEXT_PAYLOAD:
        return value
    return f"{value[: MAX_CLOUD_TEXT_PAYLOAD - 14]}\n[truncated]"


def _list_of_dicts(value: object) -> tuple[dict[str, Any], ...]:
    if not isinstance(value, list):
        return ()
    return tuple(item for item in value if isinstance(item, dict))


def _required_string(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise CloudProviderError(f"Jules response omitted {key}")
    return value
