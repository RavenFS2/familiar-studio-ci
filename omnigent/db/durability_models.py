"""Durable operational state that must outlive process restarts and profile blobs."""

from sqlalchemy import BigInteger, Boolean, CheckConstraint, Float, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from omnigent.db.db_models import OmnigentBase, current_workspace_id


class SqlProjectMonitor(OmnigentBase):
    """One row per monitored project root; the row, not an owner profile, is the authority."""

    __tablename__ = "project_monitors"
    __table_args__ = (Index("ix_project_monitors_enabled", "enabled", "workspace_id"),)
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, server_default="0", default=current_workspace_id
    )
    project_session_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    owner_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    paused_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_tick_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_outcome: Mapped[str | None] = mapped_column(String(64), nullable=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)


class SqlProviderQuotaState(OmnigentBase):
    """One provider lane's observed limit state, shared across harness processes."""

    __tablename__ = "provider_quota_state"
    __table_args__ = (
        CheckConstraint(
            "state IN ('ok', 'rate_limited', 'exhausted')",
            name="ck_provider_quota_state_state",
        ),
    )
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, server_default="0", default=current_workspace_id
    )
    provider_family: Mapped[str] = mapped_column(String(128), primary_key=True)
    account_key: Mapped[str] = mapped_column(String(256), primary_key=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    until_ts: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_signal: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False)
