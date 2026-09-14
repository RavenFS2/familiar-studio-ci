"""Provider-neutral cloud coding execution primitives."""

from omnigent.cloud_execution.adapter import (
    CloudAuthenticationError,
    CloudCapabilityUnsupported,
    CloudCodingProvider,
    CloudConflictError,
    CloudExecutionCoordinator,
    CloudExecutionError,
    CloudNotFoundError,
    CloudProviderError,
    CloudProviderUnavailable,
    CloudQuotaRefusal,
    CloudTransientError,
)
from omnigent.cloud_execution.fake import FakeCloudCodingProvider, FakeCloudTaskScript
from omnigent.cloud_execution.hoplite import HopliteApiKey, HopliteCloudCodingProvider
from omnigent.cloud_execution.jules import JulesApiKey, JulesCloudCodingProvider
from omnigent.cloud_execution.models import (
    CloudArtifact,
    CloudCapabilities,
    CloudEvent,
    CloudSource,
    CloudTask,
    CloudTaskState,
    CreateCloudTask,
)

__all__ = [
    "CloudArtifact",
    "CloudAuthenticationError",
    "CloudCapabilities",
    "CloudCapabilityUnsupported",
    "CloudCodingProvider",
    "CloudConflictError",
    "CloudEvent",
    "CloudExecutionCoordinator",
    "CloudExecutionError",
    "CloudNotFoundError",
    "CloudProviderError",
    "CloudProviderUnavailable",
    "CloudQuotaRefusal",
    "CloudSource",
    "CloudTask",
    "CloudTaskState",
    "CloudTransientError",
    "CreateCloudTask",
    "FakeCloudCodingProvider",
    "FakeCloudTaskScript",
    "HopliteApiKey",
    "HopliteCloudCodingProvider",
    "JulesApiKey",
    "JulesCloudCodingProvider",
]
