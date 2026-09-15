"""Deterministic in-memory cloud coding provider."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from omnigent.cloud_execution.adapter import (
    CloudConflictError,
    CloudExecutionError,
    CloudNotFoundError,
    CloudTransientError,
)
from omnigent.cloud_execution.models import (
    CloudArtifact,
    CloudCapabilities,
    CloudEvent,
    CloudSource,
    CloudTask,
    CloudTaskState,
    CreateCloudTask,
)


@dataclass(frozen=True, slots=True)
class FakeCloudTaskScript:
    """Deterministic lifecycle and outputs consumed by one fake task."""

    states: tuple[CloudTaskState, ...] = (CloudTaskState.QUEUED,)
    events: tuple[CloudEvent, ...] = ()
    patch: str | None = None
    base_commit: str | None = None
    safe_error: str | None = None
    create_error: CloudExecutionError | None = None
    poll_failures: int = 0

    def __post_init__(self) -> None:
        if not self.states:
            raise ValueError("states must not be empty")
        if self.poll_failures < 0:
            raise ValueError("poll_failures must not be negative")


@dataclass(slots=True)
class _FakeTaskRuntime:
    script: FakeCloudTaskScript
    state_index: int = 0
    poll_failures_remaining: int = 0
    cancelled: bool = False
    events: list[CloudEvent] = field(default_factory=list)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class FakeCloudCodingProvider:
    """Script-driven provider with no network or credential access."""

    def __init__(
        self,
        *,
        scripts: Iterable[FakeCloudTaskScript] = (),
        clock: Callable[[], datetime] = _utc_now,
        sources: tuple[CloudSource, ...] = (
            CloudSource(
                provider_id="fake-source-1",
                display_name="Fake source",
                default_branch="main",
                branches=("main",),
            ),
        ),
    ) -> None:
        self._scripts = deque(scripts)
        self._clock = clock
        self._sources = sources
        self._tasks: dict[str, _FakeTaskRuntime] = {}
        self._task_counter = 0
        self._message_counter = 0

    @property
    def capabilities(self) -> CloudCapabilities:
        return CloudCapabilities(
            private_github=True,
            polling=True,
            streaming=False,
            cancel=True,
            patch=True,
            branch=True,
            pull_request=False,
            artifacts=True,
            logs=True,
            plan_approval=True,
        )

    async def list_sources(self) -> tuple[CloudSource, ...]:
        return self._sources

    async def create_task(self, request: CreateCloudTask) -> CloudTask:
        if request.provider_source_id not in {source.provider_id for source in self._sources}:
            raise CloudNotFoundError("Provider source not found")
        script = self._scripts.popleft() if self._scripts else FakeCloudTaskScript()
        if script.create_error is not None:
            raise script.create_error
        self._task_counter += 1
        provider_id = f"fake-task-{self._task_counter}"
        runtime = _FakeTaskRuntime(
            script=script,
            poll_failures_remaining=script.poll_failures,
            events=list(script.events),
        )
        self._tasks[provider_id] = runtime
        return self._as_task(provider_id, runtime)

    async def get_task(self, provider_id: str) -> CloudTask:
        runtime = self._runtime(provider_id)
        if runtime.cancelled:
            return self._as_task(provider_id, runtime)
        if runtime.poll_failures_remaining:
            runtime.poll_failures_remaining -= 1
            raise CloudTransientError("scripted transient poll failure")
        if runtime.state_index < len(runtime.script.states) - 1:
            runtime.state_index += 1
        return self._as_task(provider_id, runtime)

    async def list_events(self, provider_id: str) -> tuple[CloudEvent, ...]:
        return tuple(self._runtime(provider_id).events)

    async def send_message(self, provider_id: str, message: str) -> CloudTask:
        if not message.strip():
            raise ValueError("message must not be blank")
        runtime = self._runtime(provider_id)
        self._message_counter += 1
        runtime.events.append(
            CloudEvent(
                provider_event_id=f"fake-message-{self._message_counter}",
                timestamp=self._clock(),
                originator="user",
                description=message,
            )
        )
        return self._as_task(provider_id, runtime)

    async def approve_plan(self, provider_id: str) -> CloudTask:
        runtime = self._runtime(provider_id)
        if runtime.script.states[runtime.state_index] is not CloudTaskState.AWAITING_APPROVAL:
            raise CloudConflictError("Task is not awaiting plan approval")
        if runtime.state_index < len(runtime.script.states) - 1:
            runtime.state_index += 1
        return self._as_task(provider_id, runtime)

    async def cancel_task(self, provider_id: str) -> CloudTask:
        runtime = self._runtime(provider_id)
        runtime.cancelled = True
        return self._as_task(provider_id, runtime)

    def _runtime(self, provider_id: str) -> _FakeTaskRuntime:
        try:
            return self._tasks[provider_id]
        except KeyError as exc:
            raise CloudNotFoundError("Cloud task not found") from exc

    @staticmethod
    def _as_task(provider_id: str, runtime: _FakeTaskRuntime) -> CloudTask:
        if runtime.cancelled:
            return CloudTask(
                provider_id=provider_id,
                state=CloudTaskState.FAILED,
                safe_error="Task cancelled",
            )
        state = runtime.script.states[runtime.state_index]
        outputs: tuple[CloudArtifact, ...] = ()
        if state is CloudTaskState.COMPLETED and runtime.script.patch is not None:
            outputs = (
                CloudArtifact(
                    kind="patch",
                    media_type="text/x-diff",
                    base_commit=runtime.script.base_commit,
                    patch=runtime.script.patch,
                ),
            )
        safe_error = runtime.script.safe_error if state is CloudTaskState.FAILED else None
        return CloudTask(
            provider_id=provider_id,
            state=state,
            outputs=outputs,
            safe_error=safe_error,
        )
