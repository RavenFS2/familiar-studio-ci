"""Restart-safe database-driven cloud workflow reconciliation."""

from __future__ import annotations

from collections.abc import Callable

from omnigent.cloud_execution.adapter import (
    CloudAuthenticationError,
    CloudNotFoundError,
    CloudProviderError,
    CloudProviderUnavailable,
    CloudQuotaRefusal,
    CloudTransientError,
)
from omnigent.cloud_execution.models import CloudTaskState
from omnigent.cloud_execution.workflow_models import CloudWorkflowState, CloudWorkflowTask
from omnigent.cloud_execution.workflow_service import ProviderRegistry
from omnigent.cloud_execution.workflow_store import SqlAlchemyCloudWorkflowStore

_STATE_MAP = {
    CloudTaskState.QUEUED: CloudWorkflowState.QUEUED,
    CloudTaskState.PLANNING: CloudWorkflowState.PLANNING,
    CloudTaskState.AWAITING_APPROVAL: CloudWorkflowState.AWAITING_APPROVAL,
    CloudTaskState.AWAITING_INPUT: CloudWorkflowState.AWAITING_INPUT,
    CloudTaskState.RUNNING: CloudWorkflowState.RUNNING,
    CloudTaskState.PAUSED: CloudWorkflowState.PAUSED,
    CloudTaskState.FAILED: CloudWorkflowState.FAILED,
    CloudTaskState.COMPLETED: CloudWorkflowState.COMPLETED,
    CloudTaskState.UNKNOWN: CloudWorkflowState.FAILED,
}


def _next_delay(state: CloudWorkflowState) -> int | None:
    if state.terminal:
        return None
    if state in {CloudWorkflowState.AWAITING_APPROVAL, CloudWorkflowState.AWAITING_INPUT}:
        return 60
    if state in {CloudWorkflowState.QUEUED, CloudWorkflowState.PLANNING}:
        return 5
    return 10


class CloudWorkflowReconciler:
    def __init__(
        self,
        *,
        store: SqlAlchemyCloudWorkflowStore,
        registry: ProviderRegistry,
        owner: str,
        clock: Callable[[], int],
    ) -> None:
        self.store = store
        self.registry = registry
        self.owner = owner
        self._clock = clock

    async def reconcile_due(self) -> list[CloudWorkflowTask]:
        refreshed: list[CloudWorkflowTask] = []
        now = self._clock()
        for task in self.store.list_abandoned_creates(now=now):
            value = self.store.reconcile_abandoned_create(task.id, now=now)
            if value is not None:
                refreshed.append(value)
        for task in self.store.list_due(now=now):
            value = await self.refresh(task.id)
            if value is not None:
                refreshed.append(value)
        return refreshed

    async def refresh(self, task_id: str) -> CloudWorkflowTask | None:
        now = self._clock()
        if not self.store.acquire_refresh_lease(task_id, owner=self.owner, now=now, ttl=30):
            return None
        task = self.store.get_unscoped(task_id)
        if task is None or task.provider_task_id is None or task.state.terminal:
            return None
        provider = self.registry.provider(task.provider)
        try:
            remote = await provider.get_task(task.provider_task_id)
            events = await provider.list_events(task.provider_task_id)
        except (CloudTransientError, CloudProviderUnavailable):
            return self.store.defer_refresh(task_id, now=now, delay=30)
        except CloudAuthenticationError:
            return self.store.fail_provider_task(
                task_id,
                error_code="cloud_auth_refused",
                safe_error="Provider authentication or access was refused",
                now=now,
            )
        except CloudQuotaRefusal:
            return self.store.fail_provider_task(
                task_id,
                error_code="cloud_quota_refused",
                safe_error="Provider quota refused refresh",
                now=now,
            )
        except CloudNotFoundError:
            return self.store.fail_provider_task(
                task_id,
                error_code="cloud_task_not_found",
                safe_error="Provider task was not found",
                now=now,
            )
        except CloudProviderError:
            return self.store.fail_provider_task(
                task_id,
                error_code="cloud_provider_error",
                safe_error="Provider task refresh failed",
                now=now,
            )
        self.store.add_events(task_id, events, now=now)
        state = _STATE_MAP[remote.state]
        safe_error = remote.safe_error
        if remote.state is CloudTaskState.UNKNOWN:
            safe_error = "Provider returned an unknown task state"
        delay = _next_delay(state)
        return self.store.update_from_provider(
            task_id,
            state=state,
            web_url=remote.web_url,
            safe_error=safe_error,
            now=now,
            next_refresh_at=now + delay if delay is not None else None,
        )
