from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from typing import cast

import pytest

from omnigent.cloud_execution.adapter import (
    CloudCapabilityUnsupported,
    CloudCodingProvider,
    CloudExecutionError,
    CloudQuotaRefusal,
)
from omnigent.cloud_execution.models import (
    CloudArtifact,
    CloudCapabilities,
    CloudEvent,
    CloudTask,
    CloudTaskState,
    CreateCloudTask,
)


def test_package_exports_the_provider_neutral_contract() -> None:
    import omnigent.cloud_execution as cloud_execution

    assert cloud_execution.CloudTask is CloudTask
    assert cloud_execution.CloudCodingProvider is CloudCodingProvider
    assert cloud_execution.CloudQuotaRefusal is CloudQuotaRefusal


def test_cloud_task_state_exposes_every_normalized_value() -> None:
    assert [state.value for state in CloudTaskState] == [
        "queued",
        "planning",
        "awaiting_approval",
        "awaiting_input",
        "running",
        "paused",
        "failed",
        "completed",
        "unknown",
    ]


def test_contract_dtos_are_immutable_and_preserve_normalized_data() -> None:
    artifact = CloudArtifact(
        kind="patch",
        media_type="text/x-diff",
        base_commit="abc123",
        patch="diff --git a/a b/a",
        checksum="sha256:123",
    )
    event = CloudEvent(
        provider_event_id="activity-1",
        timestamp=datetime(2026, 8, 25, tzinfo=UTC),
        originator="agent",
        description="Created a patch",
        artifacts=(artifact,),
    )
    task = CloudTask(
        provider_id="session-1",
        state=CloudTaskState.COMPLETED,
        web_url="https://jules.google.com/session-1",
        outputs=(artifact,),
        safe_error=None,
    )
    capabilities = CloudCapabilities(
        private_github=True,
        polling=True,
        streaming=False,
        cancel=False,
        patch=True,
        branch=True,
        pull_request=False,
        artifacts=True,
        logs=True,
    )

    assert task.outputs == event.artifacts == (artifact,)
    assert capabilities.streaming is False
    with pytest.raises(FrozenInstanceError):
        task.__setattr__("state", CloudTaskState.RUNNING)


def test_artifact_rejects_unbounded_text_payload() -> None:
    with pytest.raises(ValueError, match="65,536"):
        CloudArtifact(kind="log", media_type="text/plain", text="x" * 65_537)


def test_artifact_rejects_unbounded_patch_payload() -> None:
    with pytest.raises(ValueError, match="65,536"):
        CloudArtifact(kind="patch", media_type="text/x-diff", patch="x" * 65_537)


def test_task_rejects_non_normalized_state() -> None:
    invalid_state = cast(CloudTaskState, "invented")

    with pytest.raises(ValueError, match="normalized"):
        CloudTask(provider_id="task-1", state=invalid_state)


def test_event_rejects_naive_timestamp() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        CloudEvent(
            provider_event_id="event-1",
            timestamp=datetime.fromisoformat("2026-08-25T00:00:00"),
            originator="agent",
            description="Started",
        )


@pytest.mark.parametrize(
    ("prompt", "provider_source_id", "starting_branch", "message"),
    [
        ("", "source", "main", "prompt"),
        ("work", "", "main", "source"),
        ("work", "source", "", "branch"),
    ],
)
def test_create_cloud_task_rejects_blank_required_values(
    prompt: str, provider_source_id: str, starting_branch: str, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        CreateCloudTask(
            prompt=prompt,
            provider_source_id=provider_source_id,
            starting_branch=starting_branch,
        )


def test_create_cloud_task_accepts_the_provider_neutral_request() -> None:
    request = CreateCloudTask(
        prompt="Fix the focused test",
        provider_source_id="sources/github/repo-1",
        starting_branch="main",
        title="Focused repair",
        require_plan_approval=True,
        output_mode="patch",
    )

    assert request.require_plan_approval is True
    assert request.output_mode == "patch"


def test_typed_error_hierarchy_carries_only_safe_context() -> None:
    unsupported = CloudCapabilityUnsupported("cancel")
    quota = CloudQuotaRefusal("Provider quota refused task creation")
    assert isinstance(unsupported, CloudExecutionError)
    assert unsupported.capability == "cancel"
    assert isinstance(quota, CloudExecutionError)
    assert str(quota) == "Provider quota refused task creation"


def test_provider_protocol_declares_the_complete_async_lifecycle() -> None:
    abstract_methods = type.__getattribute__(CloudCodingProvider, "__abstractmethods__")
    assert abstract_methods == {
        "approve_plan",
        "cancel_task",
        "capabilities",
        "create_task",
        "get_task",
        "list_events",
        "list_sources",
        "send_message",
    }
