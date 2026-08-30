"""Provider protocol, typed failures, and bounded coordinator."""

from __future__ import annotations

import asyncio
from abc import abstractmethod
from collections.abc import Awaitable, Callable
from typing import Protocol, TypeVar

from omnigent.cloud_execution.models import (
    CloudCapabilities,
    CloudEvent,
    CloudSource,
    CloudTask,
    CreateCloudTask,
)

_ResultT = TypeVar("_ResultT")


class CloudExecutionError(Exception):
    """Base class for safe, normalized cloud-provider failures."""


class CloudCapabilityUnsupported(CloudExecutionError):
    """Raised when a provider cannot perform a contract operation."""

    def __init__(self, capability: str) -> None:
        self.capability = capability
        super().__init__(f"Cloud provider does not support {capability}")


class CloudAuthenticationError(CloudExecutionError):
    """Authentication or provider access was refused."""


class CloudNotFoundError(CloudExecutionError):
    """A provider source or task was not found."""


class CloudConflictError(CloudExecutionError):
    """The requested provider operation conflicts with current state."""


class CloudQuotaRefusal(CloudExecutionError):
    """Provider quota or rate limit refused an operation."""


class CloudProviderUnavailable(CloudExecutionError):
    """The provider is currently unavailable."""


class CloudTransientError(CloudExecutionError):
    """A transport or timeout failure that may recover."""


class CloudProviderError(CloudExecutionError):
    """An otherwise unclassified provider failure."""


class CloudCodingProvider(Protocol):
    """Provider-neutral async lifecycle for durable cloud coding tasks."""

    @property
    @abstractmethod
    def capabilities(self) -> CloudCapabilities: ...

    @abstractmethod
    async def list_sources(self) -> tuple[CloudSource, ...]: ...

    @abstractmethod
    async def create_task(self, request: CreateCloudTask) -> CloudTask: ...

    @abstractmethod
    async def get_task(self, provider_id: str) -> CloudTask: ...

    @abstractmethod
    async def list_events(self, provider_id: str) -> tuple[CloudEvent, ...]: ...

    @abstractmethod
    async def send_message(self, provider_id: str, message: str) -> CloudTask: ...

    @abstractmethod
    async def approve_plan(self, provider_id: str) -> CloudTask: ...

    @abstractmethod
    async def cancel_task(self, provider_id: str) -> CloudTask: ...


class CloudExecutionCoordinator:
    """Bound concurrent in-process cloud cell execution."""

    def __init__(self, max_concurrency: int = 2) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be positive")
        self._semaphore = asyncio.Semaphore(max_concurrency)

    async def run(self, operation: Callable[[], Awaitable[_ResultT]]) -> _ResultT:
        """Run one cell while holding a bounded concurrency permit."""
        async with self._semaphore:
            return await operation()
