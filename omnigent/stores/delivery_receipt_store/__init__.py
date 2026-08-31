"""Delivery receipt store: append-only persistence for delivery-gate evaluations.

FS-OMNI-11. The contract is deliberately smaller than every sibling
store: receipts can be added, fetched, and listed — there is no update
and no delete method at all, so an outcome persisted once can never be
edited into a different history. Idempotent crash/restart replay is
part of :meth:`DeliveryReceiptStore.add`'s contract, keyed by the
receipt's ``request_fingerprint``.
"""

from abc import ABC, abstractmethod

from omnigent.entities import DeliveryReceipt


class DeliveryReceiptStore(ABC):
    """Abstract base for append-only delivery receipt persistence."""

    def __init__(self, storage_location: str) -> None:
        """Initialize the delivery receipt store.

        :param storage_location: Backend-specific storage URI,
            e.g. ``"sqlite:///chat.db"`` for SQLAlchemy.
        """
        self.storage_location = storage_location

    @abstractmethod
    def add(self, receipt: DeliveryReceipt) -> tuple[DeliveryReceipt, bool]:
        """Persist a receipt, replay-safe on ``request_fingerprint``.

        When no receipt with the same ``request_fingerprint`` exists,
        the given receipt is inserted verbatim and returned. When one
        already exists (the same request replayed after a crash,
        restart, or duplicated delivery), the STORED receipt is
        returned unchanged and nothing is written — the original
        decision is immutable, so a replay must never re-evaluate or
        overwrite it.

        :param receipt: The fully built receipt to persist. The caller
            assigns ``id`` and ``created_at``; on replay both are
            superseded by the stored row's values.
        :returns: ``(receipt, created)`` where ``receipt`` is the row
            now durable in the store and ``created`` is ``True`` only
            when this call inserted it.
        """
        ...

    @abstractmethod
    def get(self, receipt_id: str, parent_conversation_id: str) -> DeliveryReceipt | None:
        """Fetch a single receipt by id, scoped to a parent session.

        :param receipt_id: The receipt to fetch (bare 32-char hex).
        :param parent_conversation_id: The parent session the receipt
            must be recorded under. A receipt owned by any other session
            is reported as not found (``None``).
        :returns: The :class:`DeliveryReceipt`, or ``None``.
        """
        ...

    @abstractmethod
    def get_by_fingerprint(self, request_fingerprint: str) -> DeliveryReceipt | None:
        """Fetch the receipt persisted for one request fingerprint.

        :param request_fingerprint: The replay identity computed by
            :func:`omnigent.entities.delivery_receipt.compute_request_fingerprint`.
        :returns: The :class:`DeliveryReceipt`, or ``None`` when this
            request has never been persisted.
        """
        ...

    @abstractmethod
    def list_for_parent(self, parent_conversation_id: str) -> list[DeliveryReceipt]:
        """Return all receipts recorded under a parent session.

        :param parent_conversation_id: The parent session to query.
        :returns: Receipts ordered by ``created_at`` ascending with
            ``id`` as the same-second tiebreaker.
        """
        ...
