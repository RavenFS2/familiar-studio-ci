"""Private execution evidence, never serialized as conversation metadata."""

from sqlalchemy import BigInteger, Boolean, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from omnigent.db.db_models import ConversationBase, current_workspace_id


class SqlEmergencyStopReceipt(ConversationBase):
    __tablename__ = "emergency_stop_receipts"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id
    )
    session_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    runner_id: Mapped[str | None] = mapped_column(String(128))
    host_id: Mapped[str | None] = mapped_column(String(128))
    authority_id: Mapped[str] = mapped_column(String(128))
    claim: Mapped[str] = mapped_column(String(128))
    proof_version: Mapped[int] = mapped_column(Integer, default=1)
    confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    execution_stopped: Mapped[bool] = mapped_column(Boolean, default=False)
    boot_witness: Mapped[str | None] = mapped_column(String(512))
