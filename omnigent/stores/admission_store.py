"""Atomic, durable admission ownership for orchestration dispatches."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy import Engine, select, text, update
from sqlalchemy.exc import IntegrityError

from omnigent.db.db_models import SqlAdmissionReservation, current_workspace_id
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker, now_epoch
from omnigent.orchestration.wave_admission import (
    ADMITTED,
    AdmissionRequest,
    RunningSeat,
    WaveLimits,
    admit_seat,
)
from omnigent.stores.adaptive_admission import protected_delivery_leases

PENDING_LEASE_SECONDS = 120
BOUND_LEASE_SECONDS = 6 * 60 * 60
_ACTIVE_STATES = ("pending", "bound")
_WINDOWS_ABSOLUTE = re.compile(r"^[A-Za-z]:[\\/]")


@dataclass(frozen=True, slots=True)
class AdmissionReservation:
    id: str
    actor_session_id: str
    child_session_id: str | None
    project_id: str | None
    runner_id: str | None
    host_id: str | None
    seat_id: str
    agent_name: str
    provider_family: str
    provider_account: str
    scope: str | None
    status: str
    lease_expires_at: int
    created_at: int
    updated_at: int
    released_at: int | None
    release_reason: str | None


@dataclass(frozen=True, slots=True)
class HostReconciliation:
    released: int
    renewed: int


class AdmissionConflict(ValueError):
    """A durable active seat refused the requested admission."""

    def __init__(self, reason_codes: tuple[str, ...], blocking_seats: tuple[str, ...]) -> None:
        super().__init__(", ".join(reason_codes))
        self.reason_codes = reason_codes
        self.blocking_seats = blocking_seats


def _affected_rows(result: object) -> int:
    """Read SQLAlchemy DML rowcount across typed sync result variants."""
    return int(getattr(result, "rowcount", 0) or 0)


def canonical_workspace_scope(workspace: str) -> str:
    """Canonicalize one concrete absolute workspace without resolving the filesystem."""
    if not isinstance(workspace, str) or not workspace or workspace != workspace.strip():
        raise ValueError("workspace must be a non-empty absolute path")
    windows = _WINDOWS_ABSOLUTE.match(workspace) is not None
    if not windows and not workspace.startswith("/"):
        raise ValueError("workspace must be an absolute path")
    if not windows and "\\" in workspace:
        raise ValueError("POSIX workspace must not contain a backslash")
    normalized = workspace.replace("\\", "/")
    parts = normalized.split("/")
    start = 1
    if any(part in ("", ".", "..") for part in parts[start:]):
        raise ValueError("workspace contains an ambiguous path segment")
    if windows:
        return "/".join(part.casefold() for part in parts)
    return normalized


def _kernel_scope(scope: str) -> str:
    """Encode an absolute persisted scope into the kernel's relative vocabulary."""
    if scope.startswith("/"):
        return "posix" + scope
    drive, _, tail = scope.partition(":/")
    return f"windows/{drive}/{tail}"


def _row(row: SqlAdmissionReservation) -> AdmissionReservation:
    return AdmissionReservation(
        id=row.id,
        actor_session_id=row.actor_session_id,
        child_session_id=row.child_session_id,
        project_id=row.project_id,
        runner_id=row.runner_id,
        host_id=row.host_id,
        seat_id=row.seat_id,
        agent_name=row.agent_name,
        provider_family=row.provider_family,
        provider_account=row.provider_account,
        scope=row.scope,
        status=row.status,
        lease_expires_at=row.lease_expires_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
        released_at=row.released_at,
        release_reason=row.release_reason,
    )


class AdmissionStore:
    """Transactional reservation store shared by every server/runner process."""

    def __init__(self, storage_location: str) -> None:
        self.storage_location = storage_location
        self._engine: Engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.admission_store"
        )

    def _begin_write(self, session) -> None:
        if self._engine.dialect.name == "sqlite":
            session.execute(text("BEGIN IMMEDIATE"))

    @staticmethod
    def _release_expired(session, now: int) -> int:
        protected = protected_delivery_leases(session, now)
        result = session.execute(
            update(SqlAdmissionReservation)
            .where(
                SqlAdmissionReservation.workspace_id == current_workspace_id(),
                SqlAdmissionReservation.status.in_(_ACTIVE_STATES),
                SqlAdmissionReservation.lease_expires_at < now,
                SqlAdmissionReservation.id.not_in(protected),
            )
            .values(
                status="released",
                released_at=now,
                updated_at=now,
                release_reason="lease_expired",
            )
        )
        return _affected_rows(result)

    def acquire(
        self,
        *,
        reservation_id: str,
        actor_session_id: str,
        seat_id: str,
        agent_name: str,
        provider_family: str,
        provider_account: str,
        workspace: str | None,
        project_id: str | None,
        runner_id: str | None,
        host_id: str | None,
        provider_limit: int | None = None,
        host_limit: int | None = None,
        now: int | None = None,
        lease_seconds: int = PENDING_LEASE_SECONDS,
    ) -> AdmissionReservation:
        """Atomically admit and persist one pending seat or raise a stable refusal."""
        timestamp = now_epoch() if now is None else now
        if lease_seconds < 1:
            raise ValueError("lease_seconds must be positive")
        for name, limit in (("provider_limit", provider_limit), ("host_limit", host_limit)):
            if limit is not None and (isinstance(limit, bool) or limit < 1):
                raise ValueError(f"{name} must be a positive integer")
        scope = canonical_workspace_scope(workspace) if workspace is not None else None
        request = AdmissionRequest(
            seat_id=seat_id,
            agent_name=agent_name,
            provider_family=provider_family,
            scopes=(_kernel_scope(scope),) if scope is not None else (),
        )
        with self._session("acquire") as session:
            self._begin_write(session)
            self._release_expired(session, timestamp)
            query = select(SqlAdmissionReservation).where(
                SqlAdmissionReservation.workspace_id == current_workspace_id(),
                SqlAdmissionReservation.status.in_(_ACTIVE_STATES),
                SqlAdmissionReservation.lease_expires_at >= timestamp,
            )
            if self._engine.dialect.name != "sqlite":
                query = query.with_for_update()
            active = list(session.execute(query).scalars())
            scope_decision = admit_seat(
                request,
                [
                    RunningSeat(
                        seat_id=item.seat_id,
                        agent_name=item.agent_name,
                        provider_family=item.provider_family,
                        scopes=(_kernel_scope(item.scope),) if item.scope is not None else (),
                    )
                    for item in active
                ],
            )
            codes = list(scope_decision.reason_codes)
            blocking = set(scope_decision.blocking_seats)
            if provider_limit is not None:
                same_account = [
                    item for item in active if item.provider_account == provider_account
                ]
                provider_decision = admit_seat(
                    AdmissionRequest(seat_id, agent_name, provider_account),
                    [
                        RunningSeat(item.seat_id, item.agent_name, provider_account)
                        for item in same_account
                    ],
                    WaveLimits(max_seats_per_family=provider_limit),
                )
                codes.extend(code for code in provider_decision.reason_codes if code not in codes)
                blocking.update(provider_decision.blocking_seats)
            if host_limit is not None and host_id is not None:
                same_host = [item for item in active if item.host_id == host_id]
                host_decision = admit_seat(
                    AdmissionRequest(seat_id, agent_name, provider_family),
                    [
                        RunningSeat(item.seat_id, item.agent_name, item.provider_family)
                        for item in same_host
                    ],
                    WaveLimits(max_concurrent_seats=host_limit),
                )
                codes.extend(code for code in host_decision.reason_codes if code not in codes)
                blocking.update(host_decision.blocking_seats)
            if scope_decision.outcome != ADMITTED or codes:
                raise AdmissionConflict(tuple(codes), tuple(sorted(blocking)))
            record = SqlAdmissionReservation(
                workspace_id=current_workspace_id(),
                id=reservation_id,
                actor_session_id=actor_session_id,
                child_session_id=None,
                project_id=project_id,
                runner_id=runner_id,
                host_id=host_id,
                seat_id=seat_id,
                agent_name=agent_name,
                provider_family=provider_family,
                provider_account=provider_account,
                scope=scope,
                status="pending",
                lease_expires_at=timestamp + lease_seconds,
                created_at=timestamp,
                updated_at=timestamp,
                released_at=None,
                release_reason=None,
            )
            session.add(record)
            try:
                session.flush()
            except IntegrityError as exc:
                raise AdmissionConflict(("SEAT_ALREADY_RUNNING",), (seat_id,)) from exc
            return _row(record)

    def get(self, reservation_id: str) -> AdmissionReservation | None:
        with self._session("get") as session:
            record = session.get(SqlAdmissionReservation, (current_workspace_id(), reservation_id))
            return _row(record) if record is not None else None

    def bind(
        self,
        reservation_id: str,
        *,
        child_session_id: str,
        actor_session_id: str,
        now: int | None = None,
        lease_seconds: int = BOUND_LEASE_SECONDS,
    ) -> AdmissionReservation:
        timestamp = now_epoch() if now is None else now
        with self._session("bind") as session:
            self._begin_write(session)
            record = session.get(SqlAdmissionReservation, (current_workspace_id(), reservation_id))
            if record is None or record.actor_session_id != actor_session_id:
                raise KeyError("admission reservation not found")
            if record.status == "released":
                raise AdmissionConflict(("RESERVATION_RELEASED",), (record.seat_id,))
            if record.child_session_id not in (None, child_session_id):
                raise AdmissionConflict(("RESERVATION_ALREADY_BOUND",), (record.seat_id,))
            record.child_session_id = child_session_id
            record.status = "bound"
            record.lease_expires_at = timestamp + lease_seconds
            record.updated_at = timestamp
            session.flush()
            return _row(record)

    def release(
        self, reservation_id: str, *, reason: str, now: int | None = None
    ) -> AdmissionReservation:
        timestamp = now_epoch() if now is None else now
        with self._session("release") as session:
            self._begin_write(session)
            record = session.get(SqlAdmissionReservation, (current_workspace_id(), reservation_id))
            if record is None:
                raise KeyError("admission reservation not found")
            if record.id in protected_delivery_leases(session, timestamp):
                return _row(record)
            if record.status != "released":
                record.status = "released"
                record.released_at = timestamp
                record.updated_at = timestamp
                record.release_reason = reason[:128]
                session.flush()
            return _row(record)

    def release_by_child(
        self, child_session_id: str, *, reason: str, now: int | None = None
    ) -> int:
        timestamp = now_epoch() if now is None else now
        with self._session("release_by_child") as session:
            self._begin_write(session)
            protected = protected_delivery_leases(session, timestamp)
            result = session.execute(
                update(SqlAdmissionReservation)
                .where(
                    SqlAdmissionReservation.workspace_id == current_workspace_id(),
                    SqlAdmissionReservation.child_session_id == child_session_id,
                    SqlAdmissionReservation.status.in_(_ACTIVE_STATES),
                    SqlAdmissionReservation.id.not_in(protected),
                )
                .values(
                    status="released",
                    released_at=timestamp,
                    updated_at=timestamp,
                    release_reason=reason[:128],
                )
            )
            return _affected_rows(result)

    def release_by_actor(
        self, actor_session_id: str, *, reason: str, now: int | None = None
    ) -> int:
        """Free seats *actor_session_id* claimed but will never launch.

        A coordinator reserves a seat before it creates the child that will
        occupy it. When the coordinator is stopped between those two steps
        the seat has no child to release it by, so
        :meth:`release_by_child` cannot see it and the seat stays taken
        until its lease expires — the project could not admit a
        replacement worker in the meantime.

        Seats already bound to a child are left to that child's own stop:
        the child is a member of the same stopped tree, and releasing its
        seat here would race the reconciliation that reads the binding.

        :param actor_session_id: The session that claimed the seats.
        :param reason: Recorded on each released row.
        :param now: Epoch seconds to stamp; defaults to now.
        :returns: How many reservations were released.
        """
        timestamp = now_epoch() if now is None else now
        with self._session("release_by_actor") as session:
            self._begin_write(session)
            protected = protected_delivery_leases(session, timestamp)
            result = session.execute(
                update(SqlAdmissionReservation)
                .where(
                    SqlAdmissionReservation.workspace_id == current_workspace_id(),
                    SqlAdmissionReservation.actor_session_id == actor_session_id,
                    SqlAdmissionReservation.child_session_id.is_(None),
                    SqlAdmissionReservation.status.in_(_ACTIVE_STATES),
                    SqlAdmissionReservation.id.not_in(protected),
                )
                .values(
                    status="released",
                    released_at=timestamp,
                    updated_at=timestamp,
                    release_reason=reason[:128],
                )
            )
            return _affected_rows(result)

    def reconcile_expired(self, *, now: int | None = None) -> int:
        timestamp = now_epoch() if now is None else now
        with self._session("reconcile_expired") as session:
            self._begin_write(session)
            return self._release_expired(session, timestamp)

    def active_bound_child_ids(self, *, now: int | None = None) -> tuple[str, ...]:
        """Return non-expired bound children for server startup reconciliation."""
        timestamp = now_epoch() if now is None else now
        with self._session("active_bound_child_ids") as session:
            rows = session.execute(
                select(SqlAdmissionReservation.child_session_id).where(
                    SqlAdmissionReservation.workspace_id == current_workspace_id(),
                    SqlAdmissionReservation.status == "bound",
                    SqlAdmissionReservation.child_session_id.is_not(None),
                    SqlAdmissionReservation.lease_expires_at >= timestamp,
                )
            ).scalars()
            return tuple(child_id for child_id in rows if child_id is not None)

    def reconcile_terminal_children(
        self,
        child_statuses: Mapping[str, str | None],
        *,
        now: int | None = None,
    ) -> int:
        """Release leases only for children whose persisted status proves terminal."""
        terminal_ids = tuple(
            child_id
            for child_id, status in child_statuses.items()
            if status in {"idle", "failed", "completed"}
        )
        if not terminal_ids:
            return 0
        timestamp = now_epoch() if now is None else now
        with self._session("reconcile_terminal_children") as session:
            self._begin_write(session)
            protected = protected_delivery_leases(session, timestamp)
            result = session.execute(
                update(SqlAdmissionReservation)
                .where(
                    SqlAdmissionReservation.workspace_id == current_workspace_id(),
                    SqlAdmissionReservation.child_session_id.in_(terminal_ids),
                    SqlAdmissionReservation.status == "bound",
                    SqlAdmissionReservation.id.not_in(protected),
                )
                .values(
                    status="released",
                    released_at=timestamp,
                    updated_at=timestamp,
                    release_reason="terminal_reconciled",
                )
            )
            return _affected_rows(result)

    def reconcile_host(
        self,
        host_id: str,
        *,
        live_runner_ids: set[str],
        now: int | None = None,
        lease_seconds: int = BOUND_LEASE_SECONDS,
    ) -> HostReconciliation:
        timestamp = now_epoch() if now is None else now
        released = renewed = 0
        with self._session("reconcile_host") as session:
            self._begin_write(session)
            protected = protected_delivery_leases(session, timestamp)
            rows = list(
                session.execute(
                    select(SqlAdmissionReservation).where(
                        SqlAdmissionReservation.workspace_id == current_workspace_id(),
                        SqlAdmissionReservation.host_id == host_id,
                        SqlAdmissionReservation.status.in_(_ACTIVE_STATES),
                    )
                ).scalars()
            )
            for record in rows:
                if record.id in protected:
                    renewed += 1
                    continue
                if record.runner_id is None:
                    continue
                if record.runner_id not in live_runner_ids:
                    record.status = "released"
                    record.released_at = timestamp
                    record.updated_at = timestamp
                    record.release_reason = "runner_lost"
                    released += 1
                elif record.status == "bound":
                    record.lease_expires_at = timestamp + lease_seconds
                    record.updated_at = timestamp
                    renewed += 1
        return HostReconciliation(released=released, renewed=renewed)


__all__ = [
    "BOUND_LEASE_SECONDS",
    "PENDING_LEASE_SECONDS",
    "AdmissionConflict",
    "AdmissionReservation",
    "AdmissionStore",
    "HostReconciliation",
    "canonical_workspace_scope",
]
