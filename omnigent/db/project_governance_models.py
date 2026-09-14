"""Workspace-partitioned durable project organization and session index."""

from sqlalchemy import BigInteger, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from omnigent.db.db_models import OmnigentBase, current_workspace_id


class SqlProjectGovernance(OmnigentBase):
    """One atomically revised organization per root session."""

    __tablename__ = "project_governance"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    root_session_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)


class SqlProjectGovernanceSession(OmnigentBase):
    """A session belongs to exactly one organization in its workspace."""

    __tablename__ = "project_governance_sessions"
    __table_args__ = (
        Index("ix_project_governance_sessions_root", "workspace_id", "root_session_id"),
    )
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    session_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    root_session_id: Mapped[str] = mapped_column(String(128), nullable=False)
