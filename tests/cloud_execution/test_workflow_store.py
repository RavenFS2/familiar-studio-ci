from __future__ import annotations

import pytest
from sqlalchemy import event, update

from omnigent.cloud_execution.workflow_models import CloudWorkflowState
from omnigent.cloud_execution.workflow_store import (
    CloudWorkflowConcurrencyLimit,
    CloudWorkflowStateConflict,
    SqlAlchemyCloudWorkflowStore,
)
from omnigent.db.db_models import SqlCloudWorkflowTask, current_workspace_id
from omnigent.db.utils import get_or_create_engine


def test_create_intent_is_durable_and_owner_scoped(db_uri: str) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    task = store.create_intent(
        task_id="1" * 32,
        project_id="2" * 32,
        user_id="alice@example.com",
        provider="jules",
        source_id="sources/github/acme/repo",
        starting_branch="main",
        base_sha="a" * 40,
        prompt="Fix the focused test",
        title="Focused fix",
        now=100,
    )

    assert task.state is CloudWorkflowState.CREATING
    assert task.provider_task_id is None
    assert task.create_attempted_at is None
    assert store.get(task.id, project_id=task.project_id, user_id=task.user_id) == task
    assert store.get(task.id, project_id=task.project_id, user_id="mallory@example.com") is None
    assert store.get(task.id, project_id="3" * 32, user_id=task.user_id) is None

    restarted = SqlAlchemyCloudWorkflowStore(db_uri)
    assert restarted.get(task.id, project_id=task.project_id, user_id=task.user_id) == task


def test_create_attempt_and_ambiguous_outcome_are_persisted_without_secret(
    db_uri: str,
) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    task = store.create_intent(
        task_id="1" * 32,
        project_id="2" * 32,
        user_id=None,
        provider="jules",
        source_id="sources/github/acme/repo",
        starting_branch="main",
        base_sha=None,
        prompt="Fix it",
        title=None,
        now=100,
    )

    attempted = store.mark_create_attempted(task.id, now=101)
    failed = store.fail_create(
        task.id,
        state=CloudWorkflowState.CREATE_AMBIGUOUS,
        error_code="cloud_create_ambiguous",
        safe_error="Provider creation outcome is unknown",
        now=102,
    )

    assert attempted.create_attempted_at == 101
    assert failed.state is CloudWorkflowState.CREATE_AMBIGUOUS
    assert failed.safe_error == "Provider creation outcome is unknown"
    assert "api" not in repr(failed).lower()


def test_refresh_lease_has_one_owner_and_is_restart_safe(db_uri: str) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    task = store.create_intent(
        task_id="1" * 32,
        project_id="2" * 32,
        user_id=None,
        provider="jules",
        source_id="sources/github/acme/repo",
        starting_branch="main",
        base_sha=None,
        prompt="Fix it",
        title=None,
        now=100,
    )
    store.attach_provider_task(task.id, provider_task_id="session-1", now=101)

    first = store.acquire_refresh_lease(task.id, owner="worker-a", now=102, ttl=30)
    second = SqlAlchemyCloudWorkflowStore(db_uri).acquire_refresh_lease(
        task.id, owner="worker-b", now=103, ttl=30
    )
    after_expiry = SqlAlchemyCloudWorkflowStore(db_uri).acquire_refresh_lease(
        task.id, owner="worker-b", now=132, ttl=30
    )

    assert first is True
    assert second is False
    assert after_expiry is True


def test_jules_admission_slot_is_durable_and_released_only_at_terminal(db_uri: str) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    first = store.create_intent(
        task_id="1" * 32,
        project_id="2" * 32,
        user_id=None,
        provider="jules",
        source_id="source",
        starting_branch="main",
        base_sha=None,
        prompt="one",
        title=None,
        now=100,
    )
    with pytest.raises(CloudWorkflowConcurrencyLimit):
        SqlAlchemyCloudWorkflowStore(db_uri).create_intent(
            task_id="3" * 32,
            project_id="2" * 32,
            user_id=None,
            provider="jules",
            source_id="source",
            starting_branch="main",
            base_sha=None,
            prompt="two",
            title=None,
            now=101,
        )
    store.fail_create(
        first.id,
        state=CloudWorkflowState.FAILED,
        error_code="cloud_auth_refused",
        safe_error="Authentication refused",
        now=102,
    )
    second = SqlAlchemyCloudWorkflowStore(db_uri).create_intent(
        task_id="3" * 32,
        project_id="2" * 32,
        user_id=None,
        provider="jules",
        source_id="source",
        starting_branch="main",
        base_sha=None,
        prompt="two",
        title=None,
        now=103,
    )
    assert second.id == "3" * 32


@pytest.mark.parametrize("recovery_first", [True, False])
def test_expired_recovery_and_late_attach_are_atomic_compare_and_set(
    db_uri: str, recovery_first: bool
) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    task = store.create_intent(
        task_id="4" * 32,
        project_id="2" * 32,
        user_id=None,
        provider="jules",
        source_id="source",
        starting_branch="main",
        base_sha=None,
        prompt="one",
        title=None,
        now=100,
    )
    store.mark_create_attempted(task.id, now=101)

    if recovery_first:
        recovered = store.reconcile_abandoned_create(task.id, now=200)
        assert recovered is not None
        assert recovered.state is CloudWorkflowState.CREATE_AMBIGUOUS
        with pytest.raises(CloudWorkflowStateConflict, match="state transition conflict"):
            store.attach_provider_task(task.id, provider_task_id="session-late", now=201)
    else:
        attached = store.attach_provider_task(task.id, provider_task_id="session-first", now=199)
        assert attached.state is CloudWorkflowState.QUEUED
        assert store.reconcile_abandoned_create(task.id, now=200) is None

    persisted = store.get(task.id, project_id="2" * 32, user_id=None)
    assert persisted is not None
    assert persisted.state is (
        CloudWorkflowState.CREATE_AMBIGUOUS if recovery_first else CloudWorkflowState.QUEUED
    )
    with pytest.raises(CloudWorkflowConcurrencyLimit):
        SqlAlchemyCloudWorkflowStore(db_uri).create_intent(
            task_id="5" * 32,
            project_id="2" * 32,
            user_id=None,
            provider="jules",
            source_id="source",
            starting_branch="main",
            base_sha=None,
            prompt="must not over-admit",
            title=None,
            now=202,
        )


def test_terminal_provider_update_releases_slot_with_state_change(db_uri: str) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    task = store.create_intent(
        task_id="6" * 32,
        project_id="2" * 32,
        user_id=None,
        provider="jules",
        source_id="source",
        starting_branch="main",
        base_sha=None,
        prompt="one",
        title=None,
        now=100,
    )
    store.attach_provider_task(task.id, provider_task_id="session-1", now=101)

    completed = store.update_from_provider(
        task.id,
        state=CloudWorkflowState.COMPLETED,
        web_url=None,
        safe_error=None,
        now=102,
        next_refresh_at=None,
    )
    replacement = store.create_intent(
        task_id="7" * 32,
        project_id="2" * 32,
        user_id=None,
        provider="jules",
        source_id="source",
        starting_branch="main",
        base_sha=None,
        prompt="two",
        title=None,
        now=103,
    )

    assert completed.state is CloudWorkflowState.COMPLETED
    assert replacement.state is CloudWorkflowState.CREATING


def test_attached_provider_failure_terminalizes_and_releases_slot(db_uri: str) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    task = store.create_intent(
        task_id="e" * 32,
        project_id="2" * 32,
        user_id=None,
        provider="jules",
        source_id="source",
        starting_branch="main",
        base_sha=None,
        prompt="one",
        title=None,
        now=100,
    )
    store.attach_provider_task(task.id, provider_task_id="session-1", now=101)

    failed = store.fail_provider_task(
        task.id,
        error_code="cloud_auth_refused",
        safe_error="Provider authentication or access was refused",
        now=102,
    )
    replacement = store.create_intent(
        task_id="f" * 32,
        project_id="2" * 32,
        user_id=None,
        provider="jules",
        source_id="source",
        starting_branch="main",
        base_sha=None,
        prompt="two",
        title=None,
        now=103,
    )

    assert failed.state is CloudWorkflowState.FAILED
    assert failed.safe_error_code == "cloud_auth_refused"
    assert replacement.state is CloudWorkflowState.CREATING


@pytest.mark.parametrize(
    "failure_state",
    [CloudWorkflowState.CREATE_AMBIGUOUS, CloudWorkflowState.FAILED],
)
def test_late_create_failure_cannot_overwrite_attached_task_or_release_slot(
    db_uri: str, failure_state: CloudWorkflowState
) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    task = store.create_intent(
        task_id="8" * 32,
        project_id="2" * 32,
        user_id=None,
        provider="jules",
        source_id="source",
        starting_branch="main",
        base_sha=None,
        prompt="one",
        title=None,
        now=100,
    )
    attached = store.attach_provider_task(task.id, provider_task_id="session-1", now=101)

    with pytest.raises(CloudWorkflowStateConflict):
        store.fail_create(
            task.id,
            state=failure_state,
            error_code="late_create_failure",
            safe_error="Late create failure",
            now=102,
        )

    persisted = store.get(task.id, project_id="2" * 32, user_id=None)
    assert attached.state is CloudWorkflowState.QUEUED
    assert persisted is not None
    assert persisted.state is CloudWorkflowState.QUEUED
    with pytest.raises(CloudWorkflowConcurrencyLimit):
        store.create_intent(
            task_id="9" * 32,
            project_id="2" * 32,
            user_id=None,
            provider="jules",
            source_id="source",
            starting_branch="main",
            base_sha=None,
            prompt="must stay blocked",
            title=None,
            now=103,
        )


@pytest.mark.parametrize(
    ("failure_state", "replacement_allowed"),
    [
        (CloudWorkflowState.CREATE_AMBIGUOUS, False),
        (CloudWorkflowState.FAILED, True),
    ],
)
def test_create_failure_winning_before_attach_cannot_be_resurrected(
    db_uri: str, failure_state: CloudWorkflowState, replacement_allowed: bool
) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    task = store.create_intent(
        task_id="a" * 32,
        project_id="2" * 32,
        user_id=None,
        provider="jules",
        source_id="source",
        starting_branch="main",
        base_sha=None,
        prompt="one",
        title=None,
        now=100,
    )
    failed = store.fail_create(
        task.id,
        state=failure_state,
        error_code="create_failure",
        safe_error="Create failure",
        now=101,
    )

    with pytest.raises(CloudWorkflowStateConflict):
        store.attach_provider_task(task.id, provider_task_id="session-late", now=102)

    assert failed.state is failure_state

    def create_replacement():
        return store.create_intent(
            task_id="b" * 32,
            project_id="2" * 32,
            user_id=None,
            provider="jules",
            source_id="source",
            starting_branch="main",
            base_sha=None,
            prompt="replacement",
            title=None,
            now=103,
        )

    if replacement_allowed:
        assert create_replacement().state is CloudWorkflowState.CREATING
    else:
        with pytest.raises(CloudWorkflowConcurrencyLimit):
            create_replacement()


def test_stale_unattempted_recovery_cas_loses_to_concurrent_attempt(db_uri: str) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    task = store.create_intent(
        task_id="c" * 32,
        project_id="2" * 32,
        user_id=None,
        provider="jules",
        source_id="source",
        starting_branch="main",
        base_sha=None,
        prompt="one",
        title=None,
        now=100,
    )
    engine = get_or_create_engine(db_uri)
    injected = False

    def mark_attempted_before_recovery_cas(
        connection: object,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        del cursor, parameters, context, executemany
        nonlocal injected
        if injected or not statement.lstrip().upper().startswith("UPDATE CLOUD_WORKFLOW_TASKS"):
            return
        injected = True
        connection.execute(  # type: ignore[attr-defined]
            update(SqlCloudWorkflowTask)
            .where(
                SqlCloudWorkflowTask.workspace_id == current_workspace_id(),
                SqlCloudWorkflowTask.id == task.id,
            )
            .values(create_attempted_at=150, updated_at=150)
        )

    event.listen(engine, "before_cursor_execute", mark_attempted_before_recovery_cas)
    try:
        recovered = store.reconcile_abandoned_create(task.id, now=200)
    finally:
        event.remove(engine, "before_cursor_execute", mark_attempted_before_recovery_cas)

    persisted = store.get(task.id, project_id="2" * 32, user_id=None)
    assert injected is True
    assert recovered is None
    assert persisted is not None
    assert persisted.state is CloudWorkflowState.CREATING
    assert persisted.create_attempted_at == 150
    attached = store.attach_provider_task(task.id, provider_task_id="session-1", now=201)
    assert attached.state is CloudWorkflowState.QUEUED
    with pytest.raises(CloudWorkflowConcurrencyLimit):
        store.create_intent(
            task_id="d" * 32,
            project_id="2" * 32,
            user_id=None,
            provider="jules",
            source_id="source",
            starting_branch="main",
            base_sha=None,
            prompt="must stay blocked",
            title=None,
            now=202,
        )
