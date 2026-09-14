"""SQLAlchemy-backed append-only delivery receipt store."""

from __future__ import annotations

import json

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from omnigent.db.db_models import SqlConversationMetadata, SqlDeliveryReceipt, current_workspace_id
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker
from omnigent.entities import DeliveryReceipt
from omnigent.orchestration.artifact_bound_delivery_gate import ArtifactRef, EvidenceRef
from omnigent.stores.delivery_receipt_store import DeliveryReceiptStore


def _evidence_to_json(evidence: EvidenceRef) -> str:
    return json.dumps(
        {"kind": evidence.kind, "reference": evidence.reference, "succeeded": evidence.succeeded},
        sort_keys=True,
    )


def _evidence_from_json(payload: str) -> EvidenceRef:
    raw = json.loads(payload)
    return EvidenceRef(
        kind=raw["kind"], reference=raw["reference"], succeeded=bool(raw["succeeded"])
    )


def _to_entity(row: SqlDeliveryReceipt) -> DeliveryReceipt:
    """Convert a :class:`SqlDeliveryReceipt` ORM row to the entity.

    :param row: The SQLAlchemy ORM row to convert.
    :returns: A :class:`DeliveryReceipt` dataclass instance.
    """
    return DeliveryReceipt(
        id=row.id,
        parent_conversation_id=row.parent_conversation_id,
        implementer_conversation_id=row.implementer_conversation_id,
        reviewer_conversation_id=row.reviewer_conversation_id,
        implementer_agent=row.implementer_agent,
        reviewer_agent=row.reviewer_agent,
        implementer_model=row.implementer_model,
        reviewer_model=row.reviewer_model,
        implementer_provider=row.implementer_provider,
        reviewer_provider=row.reviewer_provider,
        outcome=row.outcome,
        reason_codes=tuple(json.loads(row.reason_codes)),
        candidate_digest=row.candidate_digest,
        reviewed_candidate_digest=row.reviewed_candidate_digest,
        reviewed_target_digest=row.reviewed_target_digest,
        current_target_digest=row.current_target_digest,
        verdict=row.verdict,
        artifacts=tuple(
            ArtifactRef(
                path=item["path"], sha256=item["sha256"], size_bytes=int(item["size_bytes"])
            )
            for item in json.loads(row.artifacts)
        ),
        self_check_evidence=_evidence_from_json(row.self_check_evidence),
        review_evidence=_evidence_from_json(row.review_evidence),
        pre_tree_digest=row.pre_tree_digest,
        post_tree_digest=row.post_tree_digest,
        request_fingerprint=row.request_fingerprint,
        created_at=row.created_at,
        created_by=row.created_by,
        verification=json.loads(row.self_check_evidence).get("platform_verification", {}),
    )


def _to_row(receipt: DeliveryReceipt) -> SqlDeliveryReceipt:
    return SqlDeliveryReceipt(
        parent_conversation_id=receipt.parent_conversation_id,
        id=receipt.id,
        implementer_conversation_id=receipt.implementer_conversation_id,
        reviewer_conversation_id=receipt.reviewer_conversation_id,
        implementer_agent=receipt.implementer_agent,
        reviewer_agent=receipt.reviewer_agent,
        implementer_model=receipt.implementer_model,
        reviewer_model=receipt.reviewer_model,
        implementer_provider=receipt.implementer_provider,
        reviewer_provider=receipt.reviewer_provider,
        outcome=receipt.outcome,
        reason_codes=json.dumps(list(receipt.reason_codes)),
        candidate_digest=receipt.candidate_digest,
        reviewed_candidate_digest=receipt.reviewed_candidate_digest,
        reviewed_target_digest=receipt.reviewed_target_digest,
        current_target_digest=receipt.current_target_digest,
        verdict=receipt.verdict,
        artifacts=json.dumps(
            [
                {"path": item.path, "sha256": item.sha256, "size_bytes": item.size_bytes}
                for item in receipt.artifacts
            ]
        ),
        self_check_evidence=json.dumps(
            {
                **json.loads(_evidence_to_json(receipt.self_check_evidence)),
                "platform_verification": dict(receipt.verification),
            },
            sort_keys=True,
        ),
        review_evidence=_evidence_to_json(receipt.review_evidence),
        pre_tree_digest=receipt.pre_tree_digest,
        post_tree_digest=receipt.post_tree_digest,
        request_fingerprint=receipt.request_fingerprint,
        created_at=receipt.created_at,
        created_by=receipt.created_by,
    )


class SqlAlchemyDeliveryReceiptStore(DeliveryReceiptStore):
    """SQLAlchemy-backed implementation of :class:`DeliveryReceiptStore`.

    Append-only by construction: the class defines no update or delete
    operation, and :meth:`add` resolves fingerprint collisions by
    returning the stored row rather than touching it.
    """

    def __init__(self, storage_location: str) -> None:
        """Initialize the SQLAlchemy delivery receipt store.

        :param storage_location: SQLAlchemy database URI,
            e.g. ``"sqlite:///omnigent.db"``.
        """
        super().__init__(storage_location)
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.delivery_receipt_store",
        )

    def add(self, receipt: DeliveryReceipt) -> tuple[DeliveryReceipt, bool]:
        """Persist a receipt, replay-safe on fingerprint. See base class for contract."""
        try:
            with self._session("insert_delivery_receipt") as session:
                if receipt.verification:
                    runner_id = receipt.verification.get("runner_id")
                    fenced = session.scalar(
                        update(SqlConversationMetadata)
                        .where(
                            SqlConversationMetadata.workspace_id == current_workspace_id(),
                            SqlConversationMetadata.id == receipt.parent_conversation_id,
                            SqlConversationMetadata.runner_id == runner_id,
                        )
                        .values(runner_id=runner_id)
                        .returning(SqlConversationMetadata.id)
                    )
                    if fenced is None:
                        raise ValueError("BOUND_RUNNER_REQUIRED")
                existing = session.scalar(
                    select(SqlDeliveryReceipt).where(
                        SqlDeliveryReceipt.workspace_id == current_workspace_id(),
                        SqlDeliveryReceipt.request_fingerprint == receipt.request_fingerprint,
                    )
                )
                if existing is not None:
                    return _to_entity(existing), False
                session.add(_to_row(receipt))
        except IntegrityError:
            # Lost a concurrent-insert race on the fingerprint unique
            # constraint: the winner's receipt is the durable decision.
            replay = self.get_by_fingerprint(receipt.request_fingerprint)
            if replay is None:
                raise
            if receipt.verification:
                return self.add(receipt)
            return replay, False
        return receipt, True

    def get(self, receipt_id: str, parent_conversation_id: str) -> DeliveryReceipt | None:
        """Fetch one receipt scoped to a parent session. See base class for contract."""
        with self._session("select_delivery_receipt_by_id") as session:
            # parent_conversation_id is part of the PK, so the lookup itself
            # enforces the session scoping — a wrong session simply misses.
            row = session.get(
                SqlDeliveryReceipt,
                (current_workspace_id(), parent_conversation_id, receipt_id),
            )
            if row is None:
                return None
            return _to_entity(row)

    def get_by_fingerprint(self, request_fingerprint: str) -> DeliveryReceipt | None:
        """Fetch the receipt for one request fingerprint. See base class for contract."""
        stmt = select(SqlDeliveryReceipt).where(
            SqlDeliveryReceipt.workspace_id == current_workspace_id(),
            SqlDeliveryReceipt.request_fingerprint == request_fingerprint,
        )
        with self._session("select_delivery_receipt_by_fingerprint") as session:
            row = session.execute(stmt).scalars().first()
            if row is None:
                return None
            return _to_entity(row)

    def list_for_parent(self, parent_conversation_id: str) -> list[DeliveryReceipt]:
        """Return receipts for a parent session. See base class for contract."""
        stmt = (
            select(SqlDeliveryReceipt)
            .where(
                SqlDeliveryReceipt.workspace_id == current_workspace_id(),
                SqlDeliveryReceipt.parent_conversation_id == parent_conversation_id,
            )
            # created_at is seconds-granular; id breaks same-second ties so
            # the listing has a stable, deterministic order.
            .order_by(SqlDeliveryReceipt.created_at, SqlDeliveryReceipt.id)
        )
        with self._session("list_delivery_receipts") as session:
            rows = list(session.execute(stmt).scalars().all())
            return [_to_entity(row) for row in rows]
