"""Durable, provider-neutral cloud workflow records."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class CloudWorkflowState(StrEnum):
    """Server-owned lifecycle including pre-provider create states."""

    CREATING = "creating"
    CREATE_AMBIGUOUS = "create_ambiguous"
    QUEUED = "queued"
    PLANNING = "planning"
    AWAITING_APPROVAL = "awaiting_approval"
    AWAITING_INPUT = "awaiting_input"
    RUNNING = "running"
    PAUSED = "paused"
    FAILED = "failed"
    COMPLETED = "completed"

    @property
    def terminal(self) -> bool:
        return self in {
            CloudWorkflowState.CREATE_AMBIGUOUS,
            CloudWorkflowState.FAILED,
            CloudWorkflowState.COMPLETED,
        }


@dataclass(frozen=True, slots=True)
class CloudWorkflowTask:
    id: str
    project_id: str
    user_id: str | None
    provider: str
    source_id: str
    starting_branch: str
    base_sha: str | None
    prompt: str
    title: str | None
    state: CloudWorkflowState
    provider_task_id: str | None
    web_url: str | None
    safe_error_code: str | None
    safe_error: str | None
    created_at: int
    create_attempted_at: int | None
    provider_created_at: int | None
    updated_at: int | None
    terminal_at: int | None
    next_refresh_at: int | None
    refresh_lease_owner: str | None
    refresh_lease_expires_at: int | None
    event_cursor: str | None


@dataclass(frozen=True, slots=True)
class CloudWorkflowArtifact:
    id: str
    task_id: str
    event_id: str | None
    kind: str
    media_type: str
    base_commit: str | None
    checksum: str
    byte_size: int
    content: str
    created_at: int


@dataclass(frozen=True, slots=True)
class CloudWorkflowEvent:
    id: str
    task_id: str
    provider_event_id: str
    occurred_at: int
    originator: str
    description: str
    created_at: int
    artifacts: tuple[CloudWorkflowArtifact, ...] = ()
