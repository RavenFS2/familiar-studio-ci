from __future__ import annotations

from datetime import UTC, datetime

import pytest

from omnigent.cloud_execution.adapter import CloudNotFoundError
from omnigent.cloud_execution.fake import FakeCloudCodingProvider, FakeCloudTaskScript
from omnigent.cloud_execution.models import CloudArtifact, CloudEvent, CloudTaskState
from omnigent.cloud_execution.workflow_models import CloudWorkflowState
from omnigent.cloud_execution.workflow_reconciler import CloudWorkflowReconciler
from omnigent.cloud_execution.workflow_service import ProviderRegistry
from omnigent.cloud_execution.workflow_store import (
    CloudWorkflowConcurrencyLimit,
    SqlAlchemyCloudWorkflowStore,
)


def _attached(store: SqlAlchemyCloudWorkflowStore) -> str:
    task = store.create_intent(
        task_id="1" * 32,
        project_id="2" * 32,
        user_id="alice@example.com",
        provider="jules",
        source_id="fake-source-1",
        starting_branch="main",
        base_sha="a" * 40,
        prompt="Fix it",
        title=None,
        now=100,
    )
    store.mark_create_attempted(task.id, now=100)
    store.attach_provider_task(task.id, provider_task_id="fake-task-1", now=100)
    return task.id


async def test_refresh_persists_state_events_and_bounded_artifact_once(db_uri: str) -> None:
    event = CloudEvent(
        provider_event_id="event-1",
        timestamp=datetime(2026, 8, 26, tzinfo=UTC),
        originator="agent",
        description="Created patch",
        artifacts=(
            CloudArtifact(
                kind="patch",
                media_type="text/x-diff",
                base_commit="a" * 40,
                patch="diff --git a/a b/a\n",
                checksum="b" * 64,
            ),
        ),
    )
    provider = FakeCloudCodingProvider(
        scripts=[
            FakeCloudTaskScript(
                states=(CloudTaskState.QUEUED, CloudTaskState.RUNNING), events=(event,)
            )
        ]
    )
    await provider.create_task(
        __import__(
            "omnigent.cloud_execution.models", fromlist=["CreateCloudTask"]
        ).CreateCloudTask(prompt="Fix", provider_source_id="fake-source-1", starting_branch="main")
    )
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    task_id = _attached(store)
    registry = ProviderRegistry()
    registry.register("jules", provider, secret_ref="env:JULES_API_KEY")
    reconciler = CloudWorkflowReconciler(
        store=store, registry=registry, owner="worker-a", clock=lambda: 200
    )

    refreshed = await reconciler.refresh(task_id)
    await reconciler.refresh(task_id)

    assert refreshed is not None
    assert refreshed.state is CloudWorkflowState.RUNNING
    events = store.list_events(task_id)
    assert len(events) == 1
    assert len(events[0].artifacts) == 1
    assert (
        events[0].artifacts[0].checksum
        == "9e3e63fac9c92100f0f15e616e1abf395028edc8912bebfc42044c65eb17e114"
    )
    assert events[0].artifacts[0].content == "diff --git a/a b/a\n"


async def test_reconcile_due_resumes_from_database_after_restart_and_stops_terminal(
    db_uri: str,
) -> None:
    provider = FakeCloudCodingProvider(
        scripts=[FakeCloudTaskScript(states=(CloudTaskState.QUEUED, CloudTaskState.COMPLETED))]
    )
    await provider.create_task(
        __import__(
            "omnigent.cloud_execution.models", fromlist=["CreateCloudTask"]
        ).CreateCloudTask(prompt="Fix", provider_source_id="fake-source-1", starting_branch="main")
    )
    first_store = SqlAlchemyCloudWorkflowStore(db_uri)
    task_id = _attached(first_store)
    registry = ProviderRegistry()
    registry.register("jules", provider, secret_ref="env:JULES_API_KEY")

    restarted = CloudWorkflowReconciler(
        store=SqlAlchemyCloudWorkflowStore(db_uri),
        registry=registry,
        owner="worker-after-restart",
        clock=lambda: 200,
    )
    refreshed = await restarted.reconcile_due()

    assert [task.id for task in refreshed] == [task_id]
    task = SqlAlchemyCloudWorkflowStore(db_uri).get(
        task_id, project_id="2" * 32, user_id="alice@example.com"
    )
    assert task is not None
    assert task.state is CloudWorkflowState.COMPLETED
    assert task.next_refresh_at is None
    assert await restarted.reconcile_due() == []


async def test_reconcile_due_terminalizes_expired_attempted_create_without_repost(
    db_uri: str,
) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    task = store.create_intent(
        task_id="3" * 32,
        project_id="2" * 32,
        user_id="alice@example.com",
        provider="jules",
        source_id="fake-source-1",
        starting_branch="main",
        base_sha=None,
        prompt="Fix it",
        title=None,
        now=100,
    )
    store.mark_create_attempted(task.id, now=100)
    provider = FakeCloudCodingProvider()
    registry = ProviderRegistry()
    registry.register("jules", provider, secret_ref="env:JULES_API_KEY")
    reconciler = CloudWorkflowReconciler(
        store=SqlAlchemyCloudWorkflowStore(db_uri),
        registry=registry,
        owner="worker-after-crash",
        clock=lambda: 200,
    )

    reconciled = await reconciler.reconcile_due()

    assert [item.state for item in reconciled] == [CloudWorkflowState.CREATE_AMBIGUOUS]
    with pytest.raises(CloudNotFoundError):
        await provider.get_task("fake-task-1")
    with pytest.raises(CloudWorkflowConcurrencyLimit):
        store.create_intent(
            task_id="4" * 32,
            project_id="2" * 32,
            user_id="alice@example.com",
            provider="jules",
            source_id="fake-source-1",
            starting_branch="main",
            base_sha=None,
            prompt="Try again",
            title=None,
            now=201,
        )


async def test_reconcile_due_fails_expired_never_attempted_create_and_releases_slot(
    db_uri: str,
) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    task = store.create_intent(
        task_id="5" * 32,
        project_id="2" * 32,
        user_id="alice@example.com",
        provider="jules",
        source_id="fake-source-1",
        starting_branch="main",
        base_sha=None,
        prompt="Fix it",
        title=None,
        now=100,
    )
    registry = ProviderRegistry()
    registry.register("jules", FakeCloudCodingProvider(), secret_ref="env:JULES_API_KEY")
    reconciler = CloudWorkflowReconciler(
        store=SqlAlchemyCloudWorkflowStore(db_uri),
        registry=registry,
        owner="worker-after-crash",
        clock=lambda: 200,
    )

    reconciled = await reconciler.reconcile_due()

    assert [item.state for item in reconciled] == [CloudWorkflowState.FAILED]
    row = store.get(task.id, project_id="2" * 32, user_id="alice@example.com")
    assert row is not None
    assert row.safe_error_code == "cloud_create_abandoned"
