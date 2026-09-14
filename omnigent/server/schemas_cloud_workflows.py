"""Strict request and response schemas for durable cloud workflows."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from omnigent.cloud_execution.workflow_models import CloudProviderName, CloudWorkflowState


class _StrictCloudModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CloudCapabilitiesResponse(_StrictCloudModel):
    private_github: bool
    polling: bool
    streaming: bool
    cancel: bool
    patch: bool
    branch: bool
    pull_request: bool
    artifacts: bool
    logs: bool
    plan_approval: bool


class CloudProviderStatusResponse(_StrictCloudModel):
    provider: str
    configured: bool
    status: Literal["ready", "not_configured"]
    capabilities: CloudCapabilitiesResponse | None
    workflow: Literal["patch_only", "pull_request_only"]


class CreateCloudWorkflowRequest(_StrictCloudModel):
    provider: CloudProviderName = "jules"
    source_id: str = Field(min_length=1, max_length=512)
    starting_branch: str = Field(min_length=1, max_length=255)
    base_sha: str | None = Field(default=None, min_length=7, max_length=64)
    prompt: str = Field(min_length=1, max_length=65_536)
    title: str | None = Field(default=None, min_length=1, max_length=256)
    # Omitted means "whatever this provider delivers"; naming a mode the
    # provider cannot deliver is refused rather than silently reinterpreted.
    output_mode: Literal["patch", "pull_request"] | None = None


class CloudWorkflowTaskResponse(_StrictCloudModel):
    id: str
    object: Literal["cloud.task"] = "cloud.task"
    project_id: str
    provider: str
    source_id: str
    starting_branch: str
    base_sha: str | None
    state: CloudWorkflowState
    provider_task_id: str | None
    web_url: str | None
    error_code: str | None
    error: str | None
    created_at: int
    updated_at: int | None
    terminal_at: int | None


class CloudWorkflowTaskListResponse(_StrictCloudModel):
    object: Literal["list"] = "list"
    data: list[CloudWorkflowTaskResponse]


class CloudWorkflowArtifactMetadataResponse(_StrictCloudModel):
    id: str
    object: Literal["cloud.artifact"] = "cloud.artifact"
    kind: str
    media_type: str
    base_commit: str | None
    checksum: str
    byte_size: int
    created_at: int


class CloudWorkflowEventResponse(_StrictCloudModel):
    id: str
    object: Literal["cloud.event"] = "cloud.event"
    provider_event_id: str
    occurred_at: int
    originator: str
    description: str
    artifacts: list[CloudWorkflowArtifactMetadataResponse]


class CloudWorkflowEventListResponse(_StrictCloudModel):
    object: Literal["list"] = "list"
    data: list[CloudWorkflowEventResponse]
    has_more: bool


class CloudWorkflowArtifactPreviewResponse(CloudWorkflowArtifactMetadataResponse):
    content: str
    truncated: bool


class CloudWorkflowErrorDetail(_StrictCloudModel):
    code: str
    message: str


class CloudWorkflowErrorResponse(_StrictCloudModel):
    error: CloudWorkflowErrorDetail
