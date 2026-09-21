"""Workspace and owner isolated Jarvis identity and durable wake inbox."""

from sqlalchemy import BigInteger, Float, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from omnigent.db.db_models import OmnigentBase


class SqlJarvisProfile(OmnigentBase):
    """One permanent reserved session per owner in each workspace."""

    __tablename__ = "jarvis_profiles"
    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)


class SqlJarvisEvent(OmnigentBase):
    """Stable event identity survives duplicate observation and restart."""

    __tablename__ = "jarvis_events"
    __table_args__ = (Index("ix_jarvis_events_owner", "workspace_id", "owner_id", "status"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    workspace_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    owner_id: Mapped[str] = mapped_column(String(255), nullable=False)
    project_session_id: Mapped[str] = mapped_column(String(128), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    created_at: Mapped[float] = mapped_column(Float, nullable=False)
    next_attempt_at: Mapped[float] = mapped_column(Float, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False)
