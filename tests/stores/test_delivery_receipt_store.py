"""Tests for the append-only delivery receipt store (FS-OMNI-11)."""

from __future__ import annotations

import uuid

import pytest

from omnigent.entities import DeliveryReceipt
from omnigent.entities.delivery_receipt import (
    compute_request_fingerprint,
    provider_family,
)
from omnigent.orchestration.artifact_bound_delivery_gate import ArtifactRef, EvidenceRef
from omnigent.stores.delivery_receipt_store.sqlalchemy_store import (
    SqlAlchemyDeliveryReceiptStore,
)


@pytest.fixture()
def receipt_store(db_uri: str) -> SqlAlchemyDeliveryReceiptStore:
    """
    :returns: A SqlAlchemyDeliveryReceiptStore backed by the test database.
    """
    return SqlAlchemyDeliveryReceiptStore(db_uri)


def _receipt(**overrides: object) -> DeliveryReceipt:
    """Build a fully populated receipt with unique ids per call."""
    base: dict = {
        "id": uuid.uuid4().hex,
        "parent_conversation_id": uuid.uuid4().hex,
        "implementer_conversation_id": uuid.uuid4().hex,
        "reviewer_conversation_id": uuid.uuid4().hex,
        "implementer_agent": "implementer",
        "reviewer_agent": "reviewer",
        "implementer_model": "claude-opus-4-8",
        "reviewer_model": "databricks-gpt-5-5",
        "implementer_provider": "claude",
        "reviewer_provider": "openai",
        "outcome": "READY_FOR_HUMAN_MERGE",
        "reason_codes": (),
        "candidate_digest": "a" * 64,
        "reviewed_candidate_digest": "a" * 64,
        "reviewed_target_digest": "b" * 64,
        "current_target_digest": "b" * 64,
        "verdict": "APPROVE",
        "artifacts": (ArtifactRef(path="src/app.py", sha256="c" * 64, size_bytes=10),),
        "self_check_evidence": EvidenceRef(kind="self_check", reference="ci-1", succeeded=True),
        "review_evidence": EvidenceRef(kind="review", reference="review-1", succeeded=True),
        "pre_tree_digest": "d" * 64,
        "post_tree_digest": "d" * 64,
        "request_fingerprint": uuid.uuid4().hex + uuid.uuid4().hex,
        "created_at": 1_000,
        "created_by": "alice@example.com",
    }
    base.update(overrides)
    return DeliveryReceipt(**base)


def test_add_and_get_round_trip(receipt_store: SqlAlchemyDeliveryReceiptStore) -> None:
    receipt = _receipt(reason_codes=("TARGET_DRIFT", "PROVIDER_UNRESOLVED"), outcome="NOT_READY")
    stored, created = receipt_store.add(receipt)
    assert created is True
    assert stored == receipt

    loaded = receipt_store.get(receipt.id, receipt.parent_conversation_id)
    assert loaded == receipt
    assert loaded is not None
    assert loaded.reason_codes == ("TARGET_DRIFT", "PROVIDER_UNRESOLVED")
    assert loaded.artifacts == receipt.artifacts
    assert loaded.self_check_evidence == receipt.self_check_evidence
    assert loaded.review_evidence == receipt.review_evidence


def test_get_is_scoped_to_parent_session(
    receipt_store: SqlAlchemyDeliveryReceiptStore,
) -> None:
    receipt = _receipt()
    receipt_store.add(receipt)
    assert receipt_store.get(receipt.id, uuid.uuid4().hex) is None


def test_list_for_parent_orders_by_created_at_then_id(
    receipt_store: SqlAlchemyDeliveryReceiptStore,
) -> None:
    parent = uuid.uuid4().hex
    late = _receipt(parent_conversation_id=parent, created_at=2_000)
    tie_a = _receipt(parent_conversation_id=parent, created_at=1_000, id="a" * 32)
    tie_b = _receipt(parent_conversation_id=parent, created_at=1_000, id="b" * 32)
    other = _receipt()
    for item in (late, tie_b, tie_a, other):
        receipt_store.add(item)

    listed = receipt_store.list_for_parent(parent)
    assert [item.id for item in listed] == [tie_a.id, tie_b.id, late.id]


def test_replay_returns_stored_decision_unchanged(
    receipt_store: SqlAlchemyDeliveryReceiptStore,
) -> None:
    fingerprint = "f" * 64
    original = _receipt(request_fingerprint=fingerprint, outcome="NOT_READY")
    receipt_store.add(original)

    # A replay of the same request after crash/restart arrives with a new
    # receipt id, a new timestamp, and possibly different server-resolved
    # fields — the stored decision must win, byte for byte.
    replay = _receipt(
        request_fingerprint=fingerprint,
        parent_conversation_id=original.parent_conversation_id,
        outcome="READY_FOR_HUMAN_MERGE",
        created_at=9_999,
    )
    stored, created = receipt_store.add(replay)
    assert created is False
    assert stored == original
    assert len(receipt_store.list_for_parent(original.parent_conversation_id)) == 1


def test_add_survives_losing_a_concurrent_insert_race(
    receipt_store: SqlAlchemyDeliveryReceiptStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the pre-check misses and the INSERT hits the unique constraint,
    add() returns the winner's receipt instead of raising."""
    fingerprint = "e" * 64
    winner = _receipt(request_fingerprint=fingerprint)
    receipt_store.add(winner)

    real_get = receipt_store.get_by_fingerprint
    calls = {"count": 0}

    def racy_get(request_fingerprint: str) -> DeliveryReceipt | None:
        calls["count"] += 1
        if calls["count"] == 1:
            return None  # simulate the winner committing after our pre-check
        return real_get(request_fingerprint)

    monkeypatch.setattr(receipt_store, "get_by_fingerprint", racy_get)
    loser = _receipt(
        request_fingerprint=fingerprint,
        parent_conversation_id=winner.parent_conversation_id,
    )
    stored, created = receipt_store.add(loser)
    assert created is False
    assert stored == winner
    assert len(receipt_store.list_for_parent(winner.parent_conversation_id)) == 1


def test_store_exposes_no_update_or_delete(
    receipt_store: SqlAlchemyDeliveryReceiptStore,
) -> None:
    """The append-only contract is structural: no mutation API exists."""
    mutating = [
        name
        for name in dir(receipt_store)
        if name.lower().startswith(("update", "delete", "remove", "set_", "patch"))
    ]
    assert mutating == []


# ── Pure helpers: provider_family and the request fingerprint ────────


def test_provider_family_resolves_known_vendors() -> None:
    assert provider_family("claude-opus-4-8[1m]") == "claude"
    assert provider_family("databricks-gpt-5-5") == "openai"
    assert provider_family("codex-mini") == "openai"
    assert provider_family("gemini-3.7-flash-high") == "gemini"
    assert provider_family("glm-5") == "glm"
    assert provider_family("kimi-k2") == "kimi"
    assert provider_family("grok-4-6") == "grok"
    assert provider_family("qwen3-coder") == "qwen"
    assert provider_family("deepseek-v3") == "deepseek"


def test_provider_family_fails_closed_on_unknown_or_missing() -> None:
    assert provider_family(None) is None
    assert provider_family("") is None
    assert provider_family("mystery-model-9000") is None


def _fingerprint_kwargs() -> dict:
    return {
        "parent_conversation_id": "p" * 32,
        "implementer_conversation_id": "i" * 32,
        "reviewer_conversation_id": "r" * 32,
        "implementer_model": "claude-opus-4-8",
        "reviewer_model": "databricks-gpt-5-5",
        "implementer_provider": "claude",
        "reviewer_provider": "openai",
        "artifacts": [
            {"path": "b.py", "sha256": "b" * 64, "size_bytes": 2},
            {"path": "a.py", "sha256": "a" * 64, "size_bytes": 1},
        ],
        "candidate_digest": "c" * 64,
        "self_check_evidence": {"kind": "self_check", "reference": "ci-1", "succeeded": True},
        "review": {
            "reviewed_candidate_digest": "c" * 64,
            "reviewed_target_digest": "t" * 64,
            "verdict": "APPROVE",
            "review_evidence": {"kind": "review", "reference": "rev-1", "succeeded": True},
            "pre_tree_digest": "d" * 64,
            "post_tree_digest": "d" * 64,
        },
        "current_target_digest": "t" * 64,
    }


def test_request_fingerprint_is_deterministic_and_artifact_order_insensitive() -> None:
    kwargs = _fingerprint_kwargs()
    first = compute_request_fingerprint(**kwargs)
    reordered = _fingerprint_kwargs()
    reordered["artifacts"] = list(reversed(reordered["artifacts"]))
    assert compute_request_fingerprint(**reordered) == first
    assert len(first) == 64
    assert first == first.lower()


def test_request_fingerprint_changes_with_any_material_field() -> None:
    base = compute_request_fingerprint(**_fingerprint_kwargs())
    for mutate in (
        lambda k: k.update(current_target_digest="u" * 64),
        lambda k: k.update(candidate_digest="e" * 64),
        lambda k: k.update(reviewer_conversation_id="x" * 32),
        lambda k: k.update(reviewer_model="claude-sonnet-4-6"),
        lambda k: k.update(reviewer_provider="claude"),
        lambda k: k["review"].update(verdict="REJECT"),
        lambda k: k["artifacts"].append({"path": "c.py", "sha256": "f" * 64, "size_bytes": 3}),
    ):
        kwargs = _fingerprint_kwargs()
        mutate(kwargs)
        assert compute_request_fingerprint(**kwargs) != base
