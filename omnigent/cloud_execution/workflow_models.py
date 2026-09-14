"""Durable, provider-neutral cloud workflow records."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, get_args

# Every cloud provider the API accepts by name. This literal is the single
# source of truth the request schemas validate against: adding a provider
# here is what makes the API willing to name it.
CloudProviderName = Literal["jules", "hoplite"]

CLOUD_PROVIDER_NAMES: frozenset[str] = frozenset(get_args(CloudProviderName))

# Cloud providers whose admission is enforced by a single database slot:
# one active task per provider, per workspace. A provider outside this set
# is not slot-gated, so adding one here is a deliberate admission decision.
SLOTTED_CLOUD_PROVIDERS: frozenset[str] = frozenset({"jules", "hoplite"})

# Human-facing provider names for messages a user reads.
CLOUD_PROVIDER_DISPLAY_NAMES: dict[str, str] = {
    "jules": "Jules",
    "hoplite": "Hoplite",
}

# What a provider hands back when it finishes, for the status endpoint to
# advertise before the provider is configured (capabilities are read off the
# live adapter once it exists, so this map only covers the unconfigured case).
CLOUD_PROVIDER_WORKFLOWS: dict[str, str] = {
    "jules": "patch_only",
    "hoplite": "pull_request_only",
}


def cloud_provider_display_name(provider: str) -> str:
    """Return the human-facing name for *provider*, falling back to its key."""
    return CLOUD_PROVIDER_DISPLAY_NAMES.get(provider, provider)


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
