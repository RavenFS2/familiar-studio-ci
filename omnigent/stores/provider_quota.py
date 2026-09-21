"""Durable provider-lane limit state, shared by every process that chooses a seat.

``HarnessCooldown`` keeps a per-process, per-conversation cooldown and then
dies with the harness, so a limit refusal one worker hit was invisible to the
router, the queue and the next dispatch. These rows make the observation
durable and lane-shaped — ``(provider_family, account_key)`` — which is the
identity routing and failover actually reason about.
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select

from omnigent.db.db_models import current_workspace_id
from omnigent.db.durability_models import SqlProviderQuotaState
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker
from omnigent.orchestration.provider_cooldown import (
    QUOTA_EXHAUSTED,
    CooldownPolicy,
    LimitSignal,
)

OK = "ok"
RATE_LIMITED = "rate_limited"
EXHAUSTED = "exhausted"

#: Environment variable the server and CLI already use for the database URI.
_DATABASE_URI_ENV = "OMNIGENT_DATABASE_URI"

_POLICY = CooldownPolicy()


def _row_dict(row: SqlProviderQuotaState) -> dict[str, Any]:
    return {
        "provider_family": row.provider_family,
        "account_key": row.account_key,
        "state": row.state,
        "until_ts": row.until_ts,
        "last_signal": row.last_signal,
        "updated_at": row.updated_at,
    }


def _epoch(moment: datetime | float | None) -> float:
    if moment is None:
        return time.time()
    if isinstance(moment, datetime):
        reference = moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)
        return reference.timestamp()
    return float(moment)


def store_from_environment() -> ProviderQuotaStore | None:
    """Return the quota store for this process, or ``None`` when it has no database.

    A harness can run with no server database in reach. That is a reason to
    keep the local refusal and skip the durable record, never to fail the turn.
    """
    uri = os.environ.get(_DATABASE_URI_ENV)
    if not uri:
        return None
    try:
        return ProviderQuotaStore(uri)
    except Exception:  # noqa: BLE001 - bookkeeping must never break a turn
        return None


class ProviderQuotaStore:
    """Read and write one provider lane's limit state."""

    def __init__(self, storage_location: str) -> None:
        self.storage_location = storage_location
        self._session = make_named_managed_session_maker(
            get_or_create_engine(storage_location), query_name_prefix="omnigent.provider_quota"
        )

    def record_signal(
        self,
        provider_family: str,
        account_key: str,
        signal: LimitSignal | None,
        *,
        now: datetime | float | None = None,
    ) -> dict[str, Any] | None:
        """Persist one classified limit refusal for this lane.

        A limit that named no usable resume time still stops the lane, for the
        policy's bounded default rather than forever.

        :param provider_family: e.g. ``"anthropic"``.
        :param account_key: e.g. ``"subscription:anthropic"``.
        :param signal: The classified refusal; ``None`` records nothing.
        :param now: Injected clock.
        :returns: The stored row, or ``None`` when there was no signal.
        """
        if signal is None:
            return None
        reference = _epoch(now)
        state = EXHAUSTED if signal.kind == QUOTA_EXHAUSTED else RATE_LIMITED
        retry_at = signal.retry_at
        ceiling = reference + _POLICY.max_cooldown_s
        if retry_at is not None and retry_at.tzinfo is not None:
            until = min(retry_at.timestamp(), ceiling)
        else:
            until = reference + _POLICY.default_cooldown_s
        until = max(until, reference)
        with self._session("record_signal") as session:
            row = session.get(
                SqlProviderQuotaState,
                (current_workspace_id(), provider_family, account_key),
            )
            if row is None:
                row = SqlProviderQuotaState(
                    workspace_id=current_workspace_id(),
                    provider_family=provider_family,
                    account_key=account_key,
                    state=state,
                    until_ts=until,
                    last_signal=f"{signal.kind}: {signal.detail}"[:2000],
                    updated_at=reference,
                )
                session.add(row)
            else:
                row.state = state
                # A later refusal never shortens a window a provider already
                # named: the lane reopens when the longest stated wait passes.
                row.until_ts = max(until, row.until_ts or until)
                row.last_signal = f"{signal.kind}: {signal.detail}"[:2000]
                row.updated_at = reference
            session.flush()
            return _row_dict(row)

    def current(
        self,
        provider_family: str,
        account_key: str,
        *,
        now: datetime | float | None = None,
    ) -> dict[str, Any] | None:
        """Return the lane's live cooldown, or ``None`` when it may be used."""
        reference = _epoch(now)
        with self._session("current") as session:
            row = session.get(
                SqlProviderQuotaState,
                (current_workspace_id(), provider_family, account_key),
            )
            if row is None or row.state == OK:
                return None
            if row.until_ts is not None and row.until_ts <= reference:
                return None
            return _row_dict(row)

    def cooldown_map(
        self, *, now: datetime | float | None = None
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """Return every lane still cooling in this workspace, keyed by lane."""
        reference = _epoch(now)
        with self._session("cooldown_map") as session:
            rows = session.scalars(
                select(SqlProviderQuotaState).where(
                    SqlProviderQuotaState.workspace_id == current_workspace_id(),
                    SqlProviderQuotaState.state != OK,
                )
            )
            return {
                (row.provider_family, row.account_key): _row_dict(row)
                for row in rows
                if row.until_ts is None or row.until_ts > reference
            }

    def clear(
        self, provider_family: str, account_key: str, *, now: datetime | float | None = None
    ) -> dict[str, Any] | None:
        """Mark the lane usable again after a call it actually answered."""
        with self._session("clear") as session:
            row = session.get(
                SqlProviderQuotaState,
                (current_workspace_id(), provider_family, account_key),
            )
            if row is None:
                return None
            row.state = OK
            row.until_ts = None
            row.updated_at = _epoch(now)
            session.flush()
            return _row_dict(row)
