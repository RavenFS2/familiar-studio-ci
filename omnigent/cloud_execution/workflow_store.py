"""SQLAlchemy persistence for durable cloud workflows."""

from __future__ import annotations

import hashlib
import uuid

from sqlalchemy import asc, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from omnigent.cloud_execution.models import MAX_CLOUD_TEXT_PAYLOAD, CloudEvent
from omnigent.cloud_execution.workflow_models import (
    SLOTTED_CLOUD_PROVIDERS,
    CloudWorkflowArtifact,
    CloudWorkflowEvent,
    CloudWorkflowState,
    CloudWorkflowTask,
)
from omnigent.db.db_models import (
    SqlCloudWorkflowArtifact,
    SqlCloudWorkflowEvent,
    SqlCloudWorkflowProviderSlot,
    SqlCloudWorkflowTask,
    current_workspace_id,
)
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker


class CloudWorkflowConcurrencyLimit(Exception):
    """A durable provider admission slot is already occupied."""


class CloudWorkflowStateConflict(RuntimeError):
    """A durable workflow changed state before a compare-and-set transition."""


MAX_EVENT_PAGE_SIZE = 100
MAX_EVENT_ARTIFACT_METADATA = 50


def _task(row: SqlCloudWorkflowTask) -> CloudWorkflowTask:
    return CloudWorkflowTask(
        id=row.id,
        project_id=row.project_id,
        user_id=row.user_id,
        provider=row.provider,
        source_id=row.source_id,
        starting_branch=row.starting_branch,
        base_sha=row.base_sha,
        prompt=row.prompt,
        title=row.title,
        state=CloudWorkflowState(row.state),
        provider_task_id=row.provider_task_id,
        web_url=row.web_url,
        safe_error_code=row.safe_error_code,
        safe_error=row.safe_error,
        created_at=row.created_at,
        create_attempted_at=row.create_attempted_at,
        provider_created_at=row.provider_created_at,
        updated_at=row.updated_at,
        terminal_at=row.terminal_at,
        next_refresh_at=row.next_refresh_at,
        refresh_lease_owner=row.refresh_lease_owner,
        refresh_lease_expires_at=row.refresh_lease_expires_at,
        event_cursor=row.event_cursor,
    )


class SqlAlchemyCloudWorkflowStore:
    """Owner-scoped durable cloud workflow store."""

    def __init__(self, storage_location: str) -> None:
        engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.cloud_workflow_store"
        )
        self._write_session = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.cloud_workflow_store", immediate=True
        )

    def create_intent(
        self,
        *,
        task_id: str,
        project_id: str,
        user_id: str | None,
        provider: str,
        source_id: str,
        starting_branch: str,
        base_sha: str | None,
        prompt: str,
        title: str | None,
        now: int,
    ) -> CloudWorkflowTask:
        try:
            with self._write_session("insert_create_intent") as session:
                if provider in SLOTTED_CLOUD_PROVIDERS:
                    slot = session.get(
                        SqlCloudWorkflowProviderSlot,
                        (current_workspace_id(), provider),
                    )
                    if slot is not None:
                        occupying_task = session.get(
                            SqlCloudWorkflowTask,
                            (current_workspace_id(), slot.task_id),
                        )
                        if occupying_task is not None:
                            occupying_state = CloudWorkflowState(occupying_task.state)
                            if (
                                not occupying_state.terminal
                                or occupying_state is CloudWorkflowState.CREATE_AMBIGUOUS
                            ):
                                raise CloudWorkflowConcurrencyLimit
                        session.delete(slot)
                        session.flush()
                    session.add(
                        SqlCloudWorkflowProviderSlot(
                            provider=provider, task_id=task_id, acquired_at=now
                        )
                    )
                    session.flush()
                row = SqlCloudWorkflowTask(
                    id=task_id,
                    project_id=project_id,
                    user_id=user_id,
                    provider=provider,
                    source_id=source_id,
                    starting_branch=starting_branch,
                    base_sha=base_sha,
                    prompt=prompt,
                    title=title,
                    state=CloudWorkflowState.CREATING.value,
                    created_at=now,
                )
                session.add(row)
                session.flush()
                return _task(row)
        except IntegrityError as exc:
            if provider in SLOTTED_CLOUD_PROVIDERS:
                raise CloudWorkflowConcurrencyLimit from exc
            raise

    def list_tasks(self, *, project_id: str, user_id: str | None) -> list[CloudWorkflowTask]:
        with self._session("list_owned_tasks") as session:
            rows = session.execute(
                select(SqlCloudWorkflowTask)
                .where(
                    SqlCloudWorkflowTask.workspace_id == current_workspace_id(),
                    SqlCloudWorkflowTask.project_id == project_id,
                    SqlCloudWorkflowTask.user_id == user_id,
                )
                .order_by(asc(SqlCloudWorkflowTask.created_at), asc(SqlCloudWorkflowTask.id))
            ).scalars()
            return [_task(row) for row in rows]

    def count_nonterminal(self, *, provider: str) -> int:
        terminal = tuple(state.value for state in CloudWorkflowState if state.terminal)
        with self._session("count_nonterminal_tasks") as session:
            return int(
                session.scalar(
                    select(func.count())
                    .select_from(SqlCloudWorkflowTask)
                    .where(
                        SqlCloudWorkflowTask.workspace_id == current_workspace_id(),
                        SqlCloudWorkflowTask.provider == provider,
                        SqlCloudWorkflowTask.state.not_in(terminal),
                    )
                )
                or 0
            )

    def list_due(self, *, now: int, limit: int = 32) -> list[CloudWorkflowTask]:
        terminal = tuple(state.value for state in CloudWorkflowState if state.terminal)
        with self._session("list_due_tasks") as session:
            rows = session.execute(
                select(SqlCloudWorkflowTask)
                .where(
                    SqlCloudWorkflowTask.workspace_id == current_workspace_id(),
                    SqlCloudWorkflowTask.provider_task_id.is_not(None),
                    SqlCloudWorkflowTask.state.not_in(terminal),
                    or_(
                        SqlCloudWorkflowTask.next_refresh_at.is_(None),
                        SqlCloudWorkflowTask.next_refresh_at <= now,
                    ),
                )
                .order_by(asc(SqlCloudWorkflowTask.next_refresh_at), asc(SqlCloudWorkflowTask.id))
                .limit(limit)
            ).scalars()
            return [_task(row) for row in rows]

    def list_abandoned_creates(
        self, *, now: int, lease_seconds: int = 60, limit: int = 32
    ) -> list[CloudWorkflowTask]:
        """Return create intents whose bounded synchronous-create lease expired."""
        with self._session("list_abandoned_creates") as session:
            rows = session.execute(
                select(SqlCloudWorkflowTask)
                .where(
                    SqlCloudWorkflowTask.workspace_id == current_workspace_id(),
                    SqlCloudWorkflowTask.state == CloudWorkflowState.CREATING.value,
                    SqlCloudWorkflowTask.created_at <= now - lease_seconds,
                )
                .order_by(asc(SqlCloudWorkflowTask.created_at), asc(SqlCloudWorkflowTask.id))
                .limit(limit)
            ).scalars()
            return [_task(row) for row in rows]

    def reconcile_abandoned_create(
        self, task_id: str, *, now: int, lease_seconds: int = 60
    ) -> CloudWorkflowTask | None:
        """Terminalize one expired create atomically and release its provider slot."""
        with self._write_session("reconcile_abandoned_create") as session:
            row = session.get(SqlCloudWorkflowTask, (current_workspace_id(), task_id))
            if (
                row is None
                or row.state != CloudWorkflowState.CREATING.value
                or row.created_at > now - lease_seconds
            ):
                return None
            attempted = row.create_attempted_at is not None
            state = (
                CloudWorkflowState.CREATE_AMBIGUOUS.value
                if attempted
                else CloudWorkflowState.FAILED.value
            )
            result = session.execute(
                update(SqlCloudWorkflowTask)
                .where(
                    SqlCloudWorkflowTask.workspace_id == current_workspace_id(),
                    SqlCloudWorkflowTask.id == task_id,
                    SqlCloudWorkflowTask.state == CloudWorkflowState.CREATING.value,
                    SqlCloudWorkflowTask.created_at <= now - lease_seconds,
                    (
                        SqlCloudWorkflowTask.create_attempted_at.is_not(None)
                        if attempted
                        else SqlCloudWorkflowTask.create_attempted_at.is_(None)
                    ),
                )
                .values(
                    state=state,
                    safe_error_code=(
                        "cloud_create_ambiguous" if attempted else "cloud_create_abandoned"
                    ),
                    safe_error=(
                        "Provider creation outcome is unknown"
                        if attempted
                        else "Provider creation was abandoned before dispatch"
                    ),
                    updated_at=now,
                    terminal_at=now,
                )
            )
            if not getattr(result, "rowcount", 0):
                return None
            if not attempted:
                session.execute(
                    delete(SqlCloudWorkflowProviderSlot).where(
                        SqlCloudWorkflowProviderSlot.workspace_id == current_workspace_id(),
                        SqlCloudWorkflowProviderSlot.provider == row.provider,
                        SqlCloudWorkflowProviderSlot.task_id == row.id,
                    )
                )
            session.expire(row)
            return _task(row)

    def update_from_provider(
        self,
        task_id: str,
        *,
        state: CloudWorkflowState,
        web_url: str | None,
        safe_error: str | None,
        now: int,
        next_refresh_at: int | None,
    ) -> CloudWorkflowTask:
        return self._transition(
            task_id,
            expected_states=tuple(state for state in CloudWorkflowState if not state.terminal),
            release_slot=(state.terminal and state is not CloudWorkflowState.CREATE_AMBIGUOUS),
            state=state.value,
            web_url=web_url,
            safe_error=safe_error,
            safe_error_code="cloud_provider_failed"
            if state is CloudWorkflowState.FAILED
            else None,
            updated_at=now,
            terminal_at=now if state.terminal else None,
            next_refresh_at=next_refresh_at,
            refresh_lease_owner=None,
            refresh_lease_expires_at=None,
        )

    def defer_refresh(self, task_id: str, *, now: int, delay: int) -> CloudWorkflowTask:
        return self._transition(
            task_id,
            expected_states=tuple(state for state in CloudWorkflowState if not state.terminal),
            release_slot=False,
            updated_at=now,
            next_refresh_at=now + delay,
            refresh_lease_owner=None,
            refresh_lease_expires_at=None,
        )

    def add_events(self, task_id: str, events: tuple[CloudEvent, ...], *, now: int) -> None:
        with self._write_session("upsert_events_and_artifacts") as session:
            for event in events:
                event_row = session.scalar(
                    select(SqlCloudWorkflowEvent).where(
                        SqlCloudWorkflowEvent.workspace_id == current_workspace_id(),
                        SqlCloudWorkflowEvent.task_id == task_id,
                        SqlCloudWorkflowEvent.provider_event_id == event.provider_event_id,
                    )
                )
                if event_row is None:
                    event_row = SqlCloudWorkflowEvent(
                        id=uuid.uuid5(
                            uuid.NAMESPACE_URL, f"{task_id}:{event.provider_event_id}"
                        ).hex,
                        task_id=task_id,
                        provider_event_id=event.provider_event_id,
                        occurred_at=int(event.timestamp.timestamp()),
                        originator=event.originator[:64],
                        description=event.description[:MAX_CLOUD_TEXT_PAYLOAD],
                        created_at=now,
                    )
                    session.add(event_row)
                    session.flush()
                for artifact in event.artifacts:
                    content = artifact.patch if artifact.patch is not None else artifact.text
                    if content is None:
                        continue
                    encoded = content.encode()
                    if len(encoded) > MAX_CLOUD_TEXT_PAYLOAD:
                        continue
                    checksum = hashlib.sha256(encoded).hexdigest()
                    exists = session.scalar(
                        select(SqlCloudWorkflowArtifact.id).where(
                            SqlCloudWorkflowArtifact.workspace_id == current_workspace_id(),
                            SqlCloudWorkflowArtifact.task_id == task_id,
                            SqlCloudWorkflowArtifact.checksum == checksum,
                        )
                    )
                    if exists is not None:
                        continue
                    session.add(
                        SqlCloudWorkflowArtifact(
                            id=uuid.uuid5(uuid.NAMESPACE_URL, f"{task_id}:{checksum}").hex,
                            task_id=task_id,
                            event_id=event_row.id,
                            kind=artifact.kind,
                            media_type=artifact.media_type,
                            base_commit=artifact.base_commit,
                            checksum=checksum,
                            byte_size=len(encoded),
                            content=content,
                            created_at=now,
                        )
                    )

    def list_events(self, task_id: str) -> list[CloudWorkflowEvent]:
        with self._session("list_task_events") as session:
            event_rows = session.execute(
                select(SqlCloudWorkflowEvent)
                .where(
                    SqlCloudWorkflowEvent.workspace_id == current_workspace_id(),
                    SqlCloudWorkflowEvent.task_id == task_id,
                )
                .order_by(asc(SqlCloudWorkflowEvent.occurred_at), asc(SqlCloudWorkflowEvent.id))
            ).scalars()
            result: list[CloudWorkflowEvent] = []
            for row in event_rows:
                artifact_rows = session.execute(
                    select(SqlCloudWorkflowArtifact)
                    .where(
                        SqlCloudWorkflowArtifact.workspace_id == current_workspace_id(),
                        SqlCloudWorkflowArtifact.event_id == row.id,
                    )
                    .order_by(
                        asc(SqlCloudWorkflowArtifact.created_at), asc(SqlCloudWorkflowArtifact.id)
                    )
                ).scalars()
                artifacts = tuple(
                    CloudWorkflowArtifact(
                        id=item.id,
                        task_id=item.task_id,
                        event_id=item.event_id,
                        kind=item.kind,
                        media_type=item.media_type,
                        base_commit=item.base_commit,
                        checksum=item.checksum,
                        byte_size=item.byte_size,
                        content=item.content,
                        created_at=item.created_at,
                    )
                    for item in artifact_rows
                )
                result.append(
                    CloudWorkflowEvent(
                        id=row.id,
                        task_id=row.task_id,
                        provider_event_id=row.provider_event_id,
                        occurred_at=row.occurred_at,
                        originator=row.originator,
                        description=row.description,
                        created_at=row.created_at,
                        artifacts=artifacts,
                    )
                )
            return result

    def list_event_metadata(
        self, task_id: str, *, limit: int = 50
    ) -> tuple[list[CloudWorkflowEvent], bool]:
        """Return a bounded event page without selecting artifact content bodies."""
        if limit < 1 or limit > MAX_EVENT_PAGE_SIZE:
            raise ValueError("event page limit is out of bounds")
        with self._session("list_task_event_metadata") as session:
            event_rows = list(
                session.execute(
                    select(SqlCloudWorkflowEvent)
                    .where(
                        SqlCloudWorkflowEvent.workspace_id == current_workspace_id(),
                        SqlCloudWorkflowEvent.task_id == task_id,
                    )
                    .order_by(
                        asc(SqlCloudWorkflowEvent.occurred_at), asc(SqlCloudWorkflowEvent.id)
                    )
                    .limit(limit + 1)
                ).scalars()
            )
            has_more = len(event_rows) > limit
            result: list[CloudWorkflowEvent] = []
            for row in event_rows[:limit]:
                artifact_rows = session.execute(
                    select(
                        SqlCloudWorkflowArtifact.id,
                        SqlCloudWorkflowArtifact.task_id,
                        SqlCloudWorkflowArtifact.event_id,
                        SqlCloudWorkflowArtifact.kind,
                        SqlCloudWorkflowArtifact.media_type,
                        SqlCloudWorkflowArtifact.base_commit,
                        SqlCloudWorkflowArtifact.checksum,
                        SqlCloudWorkflowArtifact.byte_size,
                        SqlCloudWorkflowArtifact.created_at,
                    )
                    .where(
                        SqlCloudWorkflowArtifact.workspace_id == current_workspace_id(),
                        SqlCloudWorkflowArtifact.event_id == row.id,
                    )
                    .order_by(
                        asc(SqlCloudWorkflowArtifact.created_at),
                        asc(SqlCloudWorkflowArtifact.id),
                    )
                    .limit(MAX_EVENT_ARTIFACT_METADATA)
                )
                artifacts = tuple(
                    CloudWorkflowArtifact(
                        id=item.id,
                        task_id=item.task_id,
                        event_id=item.event_id,
                        kind=item.kind,
                        media_type=item.media_type,
                        base_commit=item.base_commit,
                        checksum=item.checksum,
                        byte_size=item.byte_size,
                        content="",
                        created_at=item.created_at,
                    )
                    for item in artifact_rows
                )
                result.append(
                    CloudWorkflowEvent(
                        id=row.id,
                        task_id=row.task_id,
                        provider_event_id=row.provider_event_id,
                        occurred_at=row.occurred_at,
                        originator=row.originator,
                        description=row.description,
                        created_at=row.created_at,
                        artifacts=artifacts,
                    )
                )
            return result, has_more

    def get_artifact(
        self,
        artifact_id: str,
        *,
        task_id: str,
        project_id: str,
        user_id: str | None,
    ) -> CloudWorkflowArtifact | None:
        if self.get(task_id, project_id=project_id, user_id=user_id) is None:
            return None
        with self._session("select_owned_artifact") as session:
            row = session.get(SqlCloudWorkflowArtifact, (current_workspace_id(), artifact_id))
            if row is None or row.task_id != task_id:
                return None
            return CloudWorkflowArtifact(
                id=row.id,
                task_id=row.task_id,
                event_id=row.event_id,
                kind=row.kind,
                media_type=row.media_type,
                base_commit=row.base_commit,
                checksum=row.checksum,
                byte_size=row.byte_size,
                content=row.content,
                created_at=row.created_at,
            )

    def get(
        self, task_id: str, *, project_id: str, user_id: str | None
    ) -> CloudWorkflowTask | None:
        with self._session("select_owned_task") as session:
            row = session.get(SqlCloudWorkflowTask, (current_workspace_id(), task_id))
            if row is None or row.project_id != project_id or row.user_id != user_id:
                return None
            return _task(row)

    def get_unscoped(self, task_id: str) -> CloudWorkflowTask | None:
        """Return a task for server-owned reconciliation, never for API authorization."""
        with self._session("select_task_for_reconciliation") as session:
            row = session.get(SqlCloudWorkflowTask, (current_workspace_id(), task_id))
            return _task(row) if row is not None else None

    def mark_create_attempted(self, task_id: str, *, now: int) -> CloudWorkflowTask:
        return self._transition(
            task_id,
            expected_states=(CloudWorkflowState.CREATING,),
            release_slot=False,
            create_attempted_at=now,
            updated_at=now,
        )

    def attach_provider_task(
        self, task_id: str, *, provider_task_id: str, now: int, web_url: str | None = None
    ) -> CloudWorkflowTask:
        return self._transition(
            task_id,
            expected_states=(CloudWorkflowState.CREATING,),
            release_slot=False,
            provider_task_id=provider_task_id,
            web_url=web_url,
            state=CloudWorkflowState.QUEUED.value,
            provider_created_at=now,
            updated_at=now,
            next_refresh_at=now,
        )

    def fail_create(
        self,
        task_id: str,
        *,
        state: CloudWorkflowState,
        error_code: str,
        safe_error: str,
        now: int,
    ) -> CloudWorkflowTask:
        if not state.terminal:
            raise ValueError("create failure must be terminal")
        return self._transition(
            task_id,
            expected_states=(CloudWorkflowState.CREATING,),
            release_slot=state is not CloudWorkflowState.CREATE_AMBIGUOUS,
            state=state.value,
            safe_error_code=error_code,
            safe_error=safe_error,
            terminal_at=now,
            updated_at=now,
            next_refresh_at=None,
        )

    def fail_provider_task(
        self,
        task_id: str,
        *,
        error_code: str,
        safe_error: str,
        now: int,
    ) -> CloudWorkflowTask:
        """Fail an attached provider task without accepting create-phase rows."""
        return self._transition(
            task_id,
            expected_states=tuple(
                state
                for state in CloudWorkflowState
                if not state.terminal and state is not CloudWorkflowState.CREATING
            ),
            release_slot=True,
            state=CloudWorkflowState.FAILED.value,
            safe_error_code=error_code,
            safe_error=safe_error,
            terminal_at=now,
            updated_at=now,
            next_refresh_at=None,
            refresh_lease_owner=None,
            refresh_lease_expires_at=None,
        )

    def acquire_refresh_lease(self, task_id: str, *, owner: str, now: int, ttl: int) -> bool:
        if ttl < 1:
            raise ValueError("lease ttl must be positive")
        with self._write_session("acquire_refresh_lease") as session:
            result = session.execute(
                update(SqlCloudWorkflowTask)
                .where(
                    SqlCloudWorkflowTask.workspace_id == current_workspace_id(),
                    SqlCloudWorkflowTask.id == task_id,
                    SqlCloudWorkflowTask.state.not_in(
                        tuple(state.value for state in CloudWorkflowState if state.terminal)
                    ),
                    or_(
                        SqlCloudWorkflowTask.refresh_lease_expires_at.is_(None),
                        SqlCloudWorkflowTask.refresh_lease_expires_at <= now,
                        SqlCloudWorkflowTask.refresh_lease_owner == owner,
                    ),
                )
                .values(refresh_lease_owner=owner, refresh_lease_expires_at=now + ttl)
            )
            return bool(getattr(result, "rowcount", 0))

    def _transition(
        self,
        task_id: str,
        *,
        expected_states: tuple[CloudWorkflowState, ...],
        release_slot: bool,
        **values: object,
    ) -> CloudWorkflowTask:
        with self._write_session("compare_and_set_task") as session:
            result = session.execute(
                update(SqlCloudWorkflowTask)
                .where(
                    SqlCloudWorkflowTask.workspace_id == current_workspace_id(),
                    SqlCloudWorkflowTask.id == task_id,
                    SqlCloudWorkflowTask.state.in_(
                        tuple(state.value for state in expected_states)
                    ),
                )
                .values(**values)
            )
            row = session.get(SqlCloudWorkflowTask, (current_workspace_id(), task_id))
            if row is None:
                raise KeyError(task_id)
            if not getattr(result, "rowcount", 0):
                requested_state = values.get("state")
                if requested_state is not None and row.state == requested_state:
                    return _task(row)
                raise CloudWorkflowStateConflict(
                    f"cloud workflow {task_id} state transition conflict"
                )
            if release_slot and row.provider in SLOTTED_CLOUD_PROVIDERS:
                session.execute(
                    delete(SqlCloudWorkflowProviderSlot).where(
                        SqlCloudWorkflowProviderSlot.workspace_id == current_workspace_id(),
                        SqlCloudWorkflowProviderSlot.provider == row.provider,
                        SqlCloudWorkflowProviderSlot.task_id == row.id,
                    )
                )
            session.expire(row)
            return _task(row)
