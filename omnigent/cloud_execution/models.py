"""Provider-neutral cloud execution data models."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

MAX_CLOUD_TEXT_PAYLOAD = 65_536
MAX_CLOUD_PATCH_PAYLOAD = MAX_CLOUD_TEXT_PAYLOAD


class CloudTaskState(StrEnum):
    """Normalized provider-owned task lifecycle states."""

    QUEUED = "queued"
    PLANNING = "planning"
    AWAITING_APPROVAL = "awaiting_approval"
    AWAITING_INPUT = "awaiting_input"
    RUNNING = "running"
    PAUSED = "paused"
    FAILED = "failed"
    COMPLETED = "completed"
    UNKNOWN = "unknown"


def _require_text(value: str, field: str) -> None:
    if not value.strip():
        raise ValueError(f"{field} must not be blank")


@dataclass(frozen=True, slots=True)
class CloudArtifact:
    """A provider output normalized into a safe local value."""

    kind: str
    media_type: str
    base_commit: str | None = None
    patch: str | None = None
    text: str | None = None
    checksum: str | None = None

    def __post_init__(self) -> None:
        _require_text(self.kind, "kind")
        _require_text(self.media_type, "media_type")
        if self.patch is None and self.text is None:
            raise ValueError("artifact requires a patch or text payload")
        if self.text is not None and len(self.text) > MAX_CLOUD_TEXT_PAYLOAD:
            raise ValueError("artifact text payload must not exceed 65,536 characters")
        if self.patch is not None and len(self.patch) > MAX_CLOUD_PATCH_PAYLOAD:
            raise ValueError("artifact patch payload must not exceed 65,536 characters")


@dataclass(frozen=True, slots=True)
class CloudEvent:
    """A normalized provider activity."""

    provider_event_id: str
    timestamp: datetime
    originator: str
    description: str
    artifacts: tuple[CloudArtifact, ...] = ()

    def __post_init__(self) -> None:
        _require_text(self.provider_event_id, "provider_event_id")
        _require_text(self.originator, "originator")
        _require_text(self.description, "description")
        if self.timestamp.tzinfo is None or self.timestamp.utcoffset() is None:
            raise ValueError("timestamp must be timezone-aware")


@dataclass(frozen=True, slots=True)
class CloudTask:
    """A provider-owned task with normalized state and outputs."""

    provider_id: str
    state: CloudTaskState
    web_url: str | None = None
    outputs: tuple[CloudArtifact, ...] = ()
    safe_error: str | None = None

    def __post_init__(self) -> None:
        _require_text(self.provider_id, "provider_id")
        if not isinstance(self.state, CloudTaskState):
            raise ValueError("state must be a normalized CloudTaskState")


@dataclass(frozen=True, slots=True)
class CloudCapabilities:
    """Provider feature flags used for admission and UI decisions."""

    private_github: bool
    polling: bool
    streaming: bool
    cancel: bool
    patch: bool
    branch: bool
    pull_request: bool
    artifacts: bool
    logs: bool
    # Whether the provider can hold a task for plan approval before it works.
    # Defaulted so existing providers keep their constructor call sites; each
    # provider states it explicitly.
    plan_approval: bool = False


@dataclass(frozen=True, slots=True)
class CreateCloudTask:
    """Provider-neutral request to create a cloud coding task."""

    prompt: str
    provider_source_id: str
    starting_branch: str
    title: str | None = None
    require_plan_approval: bool = False
    output_mode: str = "patch"

    def __post_init__(self) -> None:
        _require_text(self.prompt, "prompt")
        _require_text(self.provider_source_id, "provider source ID")
        _require_text(self.starting_branch, "starting branch")
        _require_text(self.output_mode, "output_mode")
        if self.title is not None:
            _require_text(self.title, "title")


@dataclass(frozen=True, slots=True)
class CloudSource:
    """A provider-discovered source repository."""

    provider_id: str
    display_name: str
    private: bool | None = None
    default_branch: str | None = None
    branches: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_text(self.provider_id, "provider_id")
        _require_text(self.display_name, "display_name")
        if self.default_branch is not None:
            _require_text(self.default_branch, "default_branch")
        if any(not branch.strip() for branch in self.branches):
            raise ValueError("branches must not contain blank names")
