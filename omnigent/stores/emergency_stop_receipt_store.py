"""Durable, workspace-scoped cleanup evidence on the conversation database."""

from collections.abc import Iterator, MutableMapping

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlConversationLabel, current_workspace_id
from omnigent.db.emergency_stop_models import SqlEmergencyStopReceipt as Row
from omnigent.db.utils import NamedManagedSessionMaker
from omnigent.server.emergency_stop_receipts import CleanupReceipt

STOP_LABEL = "omnigent.emergency_stop"


def transition_receipts(
    session: Session, authority: str, old: str | None, new: str | None
) -> None:
    """Run inside the successful latch CAS transaction, including invalidation."""
    parts = (old or "").split(":")
    if len(parts) != 3 or parts[0] not in {"stopped", "retry"}:
        return
    owner, claim = parts[1:]
    predicate = (
        Row.workspace_id == current_workspace_id(),
        Row.authority_id == owner,
        Row.claim == claim,
    )
    if new is None:
        session.execute(delete(Row).where(*predicate))
    elif owner == authority and new.startswith("stopping:"):
        session.execute(update(Row).where(*predicate).values(claim=new.removeprefix("stopping:")))


class EmergencyStopReceiptStore(MutableMapping[str, CleanupReceipt]):
    """Small mapping adapter keeps StopAttempt's existing call contract."""

    def __init__(self, sessions: NamedManagedSessionMaker):
        self._sessions = sessions

    def __getitem__(self, key: str) -> CleanupReceipt:
        with self._sessions("get_stop_receipt") as session:
            row = session.get(Row, (current_workspace_id(), key))
            if row is None or row.proof_version != 1:
                raise KeyError(key)
            return CleanupReceipt(
                (row.runner_id, row.host_id),
                row.authority_id,
                row.claim,
                row.confirmed,
                row.boot_witness,
                row.execution_stopped,
            )

    def __setitem__(self, key: str, value: CleanupReceipt) -> None:
        with self._sessions("record_stop_receipt") as session:
            # A delayed proof from an old stop must not reappear after restart.
            latch = session.execute(
                select(SqlConversationLabel.value)
                .where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.conversation_id == value.authority_id,
                    SqlConversationLabel.key == STOP_LABEL,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if latch != f"stopping:{value.claim}":
                raise RuntimeError("cleanup proof no longer owns the active stop claim")
            session.merge(
                Row(
                    workspace_id=current_workspace_id(),
                    session_id=key,
                    runner_id=value.binding[0],
                    host_id=value.binding[1],
                    authority_id=value.authority_id,
                    claim=value.claim,
                    confirmed=value.confirmed,
                    boot_witness=value.boot_witness,
                    execution_stopped=value.execution_stopped,
                )
            )

    def __delitem__(self, key: str) -> None:
        with self._sessions("delete_stop_receipt") as session:
            session.execute(
                delete(Row).where(
                    Row.workspace_id == current_workspace_id(), Row.session_id == key
                )
            )

    def __iter__(self) -> Iterator[str]:
        with self._sessions("list_stop_receipts") as session:
            return iter(
                session.scalars(
                    select(Row.session_id).where(Row.workspace_id == current_workspace_id())
                ).all()
            )

    def __len__(self) -> int:
        return sum(1 for _ in self)

    def invalidate(self, generations: set[tuple[str, str | None]]) -> None:
        with self._sessions("invalidate_stop_receipts") as session:
            for authority, claim in generations:
                session.execute(
                    delete(Row).where(
                        Row.workspace_id == current_workspace_id(),
                        Row.authority_id == authority,
                        Row.claim == claim,
                    )
                )
