"""Tests for the delivery receipt routes (FS-OMNI-11,
``/v1/sessions/{id}/delivery-receipts``)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.db.utils import generate_agent_id
from omnigent.orchestration.artifact_bound_delivery_gate import (
    NOT_READY,
    ArtifactRef,
    DeliveryGateDecision,
    compute_artifact_set_digest,
)
from omnigent.orchestration.review_freeze import (
    CURRENT_STATE_UNOBSERVED,
    SUPERSEDED_BY_MUTATION,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.delivery_receipt_store.sqlalchemy_store import (
    SqlAlchemyDeliveryReceiptStore,
)
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore

_ARTIFACT_REFS = (
    ArtifactRef(path="src/app.py", sha256="1" * 64, size_bytes=10),
    ArtifactRef(path="tests/test_app.py", sha256="2" * 64, size_bytes=20),
)
_ARTIFACTS: list[dict[str, Any]] = [
    {"path": ref.path, "sha256": ref.sha256, "size_bytes": ref.size_bytes}
    for ref in _ARTIFACT_REFS
]
_CANDIDATE_DIGEST = compute_artifact_set_digest(_ARTIFACT_REFS)
_TARGET = "3" * 64
_TREE = "4" * 64


@pytest.fixture()
def receipts_app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        delivery_receipt_store=SqlAlchemyDeliveryReceiptStore(db_uri),
        task_store=SqlAlchemyTaskStore(db_uri),
    )


@pytest_asyncio.fixture()
async def receipts_client(receipts_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=receipts_app), base_url="http://test"
    ) as client:
        yield client


@pytest.fixture()
def sessions(db_uri: str) -> dict[str, str]:
    """Seed a parent session with implementer and reviewer child sessions.

    The implementer reports a Claude model and the reviewer a GPT model,
    so provider families resolve to independent vendors.
    """
    agent_store = SqlAlchemyAgentStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_id = generate_agent_id()
    agent_store.create(agent_id, name="receipt-test-agent", bundle_location="test:///bundle")
    parent = conv_store.create_conversation(agent_id=agent_id)
    implementer = conv_store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=parent.id,
        sub_agent_name="implementer",
        title="implementer:one",
        agent_id=agent_id,
    )
    reviewer = conv_store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=parent.id,
        sub_agent_name="reviewer",
        title="reviewer:one",
        agent_id=agent_id,
    )
    conv_store.update_conversation(implementer.id, reported_model="claude-opus-4-8")
    conv_store.update_conversation(reviewer.id, reported_model="databricks-gpt-5-5")
    return {"parent": parent.id, "implementer": implementer.id, "reviewer": reviewer.id}


def _payload(sessions: dict[str, str], **overrides: Any) -> dict[str, Any]:
    """Build a request body that evaluates READY_FOR_HUMAN_MERGE."""
    base: dict[str, Any] = {
        "implementer_conversation_id": sessions["implementer"],
        "reviewer_conversation_id": sessions["reviewer"],
        "artifacts": [dict(item) for item in _ARTIFACTS],
        "candidate_digest": _CANDIDATE_DIGEST,
        "self_check_evidence": {"kind": "self_check", "reference": "ci-run-1", "succeeded": True},
        "review": {
            "reviewed_candidate_digest": _CANDIDATE_DIGEST,
            "reviewed_target_digest": _TARGET,
            "verdict": "APPROVE",
            "review_evidence": {"kind": "review", "reference": "review-1", "succeeded": True},
            "pre_tree_digest": _TREE,
            "post_tree_digest": _TREE,
        },
        "current_target_digest": _TARGET,
    }
    base.update(overrides)
    return base


async def _post(
    client: httpx.AsyncClient, sessions: dict[str, str], **overrides: Any
) -> httpx.Response:
    return await client.post(
        f"/v1/sessions/{sessions['parent']}/delivery-receipts",
        json=_payload(sessions, **overrides),
    )


async def test_self_reported_receipt_cannot_be_ready_even_with_resolved_identity(
    receipts_client: httpx.AsyncClient, sessions: dict[str, str]
) -> None:
    resp = await _post(receipts_client, sessions)
    assert resp.status_code == 200
    body = resp.json()
    assert body["outcome"] == "NOT_READY"
    assert "PLATFORM_EVIDENCE_REQUIRED" in body["reason_codes"]
    assert body["replayed"] is False
    # Identity, model, and provider come from the server's records,
    # not from the request body (which never mentions them).
    assert body["implementer"] == {
        "conversation_id": sessions["implementer"],
        "agent": "implementer",
        "model": "claude-opus-4-8",
        "provider": "claude",
    }
    assert body["reviewer"] == {
        "conversation_id": sessions["reviewer"],
        "agent": "reviewer",
        "model": "databricks-gpt-5-5",
        "provider": "openai",
    }
    assert body["candidate_digest"] == _CANDIDATE_DIGEST
    assert body["current_target_digest"] == _TARGET
    assert body["session_id"] == sessions["parent"]


async def test_receipt_grades_submitted_evidence_without_promoting_identity(
    receipts_client: httpx.AsyncClient, sessions: dict[str, str]
) -> None:
    payload = _payload(sessions)
    payload["self_check_evidence"]["kind"] = "FRAMEWORK_RUN"
    payload["review"]["review_evidence"]["kind"] = "INDEPENDENT_REVIEW"
    response = await receipts_client.post(
        f"/v1/sessions/{sessions['parent']}/delivery-receipts", json=payload
    )
    assert response.status_code == 200
    body = response.json()
    grades = body["evidence_grades"]
    assert grades["self_check"]["tier"] == "SELF_REPORTED"
    assert grades["review"]["tier"] == "SELF_REPORTED"
    assert grades["review"]["observed"] is False
    assert grades["review"]["subject_session_id"] == sessions["reviewer"]
    fetched = await receipts_client.get(
        f"/v1/sessions/{sessions['parent']}/delivery-receipts/{body['id']}"
    )
    assert fetched.json()["evidence_grades"] == grades


async def test_receipt_with_missing_artifact_reference_grades_as_claim(
    receipts_client: httpx.AsyncClient, sessions: dict[str, str]
) -> None:
    body = (
        await _post(
            receipts_client,
            sessions,
            self_check_evidence={"kind": "self_check", "reference": "", "succeeded": True},
        )
    ).json()
    assert body["outcome"] == "NOT_READY"
    assert body["evidence_grades"]["self_check"]["tier"] == "CLAIM"
    assert "NO_ARTIFACT" in body["evidence_grades"]["self_check"]["reason_codes"]


async def test_replay_is_idempotent_and_returns_original_receipt(
    receipts_client: httpx.AsyncClient, sessions: dict[str, str]
) -> None:
    first = (await _post(receipts_client, sessions)).json()
    second = (await _post(receipts_client, sessions)).json()
    assert second["replayed"] is True
    assert second["id"] == first["id"]
    assert second["outcome"] == first["outcome"]

    listing = await receipts_client.get(f"/v1/sessions/{sessions['parent']}/delivery-receipts")
    assert [item["id"] for item in listing.json()["data"]] == [first["id"]]


async def test_target_digest_is_marked_as_requester_report_not_server_observation(
    receipts_client: httpx.AsyncClient, sessions: dict[str, str]
) -> None:
    body = (await _post(receipts_client, sessions)).json()

    assert body["target_digest_observed"] is False
    assert body["review_submission_observed"] is False
    assert body["self_check_evidence_observed"] is False
    assert body["artifacts_observed"] is False


async def test_model_change_re_evaluates_instead_of_replaying_stale_provider_decision(
    receipts_client: httpx.AsyncClient, sessions: dict[str, str], db_uri: str
) -> None:
    first = (await _post(receipts_client, sessions)).json()
    assert first["outcome"] == "NOT_READY"
    assert first["reason_codes"] == ["PLATFORM_EVIDENCE_REQUIRED"]

    SqlAlchemyConversationStore(db_uri).update_conversation(
        sessions["reviewer"], reported_model="claude-sonnet-4-6"
    )
    second = (await _post(receipts_client, sessions)).json()

    assert second["replayed"] is False
    assert second["id"] != first["id"]
    assert second["outcome"] == "NOT_READY"
    assert "PROVIDER_NOT_INDEPENDENT" in second["reason_codes"]


async def test_route_never_promotes_a_non_ready_gate_decision_with_empty_codes(
    receipts_client: httpx.AsyncClient,
    sessions: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refused_without_codes(*args: object, **kwargs: object) -> DeliveryGateDecision:
        del args, kwargs
        return DeliveryGateDecision(
            outcome=NOT_READY,
            reason_codes=(),
            candidate_digest=_CANDIDATE_DIGEST,
            target_digest=_TARGET,
            reviewer_identity=sessions["reviewer"],
            reviewer_provider="openai",
        )

    monkeypatch.setattr(
        "omnigent.server.routes.delivery_receipts.evaluate_delivery",
        refused_without_codes,
    )

    body = (await _post(receipts_client, sessions)).json()

    assert body["outcome"] == "NOT_READY"


async def test_target_drift_persists_a_not_ready_receipt(
    receipts_client: httpx.AsyncClient, sessions: dict[str, str]
) -> None:
    resp = await _post(receipts_client, sessions, current_target_digest="9" * 64)
    assert resp.status_code == 200
    body = resp.json()
    assert body["outcome"] == "NOT_READY"
    assert "TARGET_DRIFT" in body["reason_codes"]

    # The drift refusal is durable, not just an HTTP response.
    detail = await receipts_client.get(
        f"/v1/sessions/{sessions['parent']}/delivery-receipts/{body['id']}"
    )
    assert detail.status_code == 200
    assert detail.json()["outcome"] == "NOT_READY"


async def test_same_provider_family_is_not_independent(
    receipts_client: httpx.AsyncClient, sessions: dict[str, str], db_uri: str
) -> None:
    conv_store = SqlAlchemyConversationStore(db_uri)
    conv_store.update_conversation(sessions["reviewer"], reported_model="claude-sonnet-4-6")
    body = (await _post(receipts_client, sessions)).json()
    assert body["outcome"] == "NOT_READY"
    assert "PROVIDER_NOT_INDEPENDENT" in body["reason_codes"]
    assert body["reviewer"]["provider"] == "claude"


async def test_unreported_implementer_model_fails_closed(
    receipts_client: httpx.AsyncClient, db_uri: str
) -> None:
    agent_store = SqlAlchemyAgentStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_id = generate_agent_id()
    agent_store.create(agent_id, name="receipt-test-agent-2", bundle_location="test:///bundle")
    parent = conv_store.create_conversation(agent_id=agent_id)
    implementer = conv_store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=parent.id,
        sub_agent_name="implementer",
        agent_id=agent_id,
    )
    reviewer = conv_store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=parent.id,
        sub_agent_name="reviewer",
        agent_id=agent_id,
    )
    conv_store.update_conversation(reviewer.id, reported_model="databricks-gpt-5-5")
    sessions = {"parent": parent.id, "implementer": implementer.id, "reviewer": reviewer.id}

    body = (await _post(receipts_client, sessions)).json()
    assert body["outcome"] == "NOT_READY"
    assert "PROVIDER_UNRESOLVED" in body["reason_codes"]
    assert body["implementer"]["model"] is None
    assert body["implementer"]["provider"] is None


async def test_same_child_as_author_and_reviewer_is_rejected_by_the_gate(
    receipts_client: httpx.AsyncClient, sessions: dict[str, str]
) -> None:
    body = (
        await _post(receipts_client, sessions, reviewer_conversation_id=sessions["implementer"])
    ).json()
    assert body["outcome"] == "NOT_READY"
    assert "SAME_AUTHOR_REVIEWER" in body["reason_codes"]
    # Same child on both seats also means the same provider family.
    assert "PROVIDER_NOT_INDEPENDENT" in body["reason_codes"]


async def test_unapproved_verdict_is_a_not_ready_receipt(
    receipts_client: httpx.AsyncClient, sessions: dict[str, str]
) -> None:
    payload = _payload(sessions)
    payload["review"]["verdict"] = "APPROVED"  # near-miss must fail closed
    resp = await receipts_client.post(
        f"/v1/sessions/{sessions['parent']}/delivery-receipts", json=payload
    )
    body = resp.json()
    assert body["outcome"] == "NOT_READY"
    assert "REVIEW_NOT_APPROVED" in body["reason_codes"]


async def test_child_of_another_session_is_invalid_input(
    receipts_client: httpx.AsyncClient, sessions: dict[str, str], db_uri: str
) -> None:
    conv_store = SqlAlchemyConversationStore(db_uri)
    stranger = conv_store.create_conversation()
    resp = await _post(receipts_client, sessions, reviewer_conversation_id=stranger.id)
    assert resp.status_code == 400
    listing = await receipts_client.get(f"/v1/sessions/{sessions['parent']}/delivery-receipts")
    assert listing.json()["data"] == []


async def test_unknown_sessions_return_404(
    receipts_client: httpx.AsyncClient, sessions: dict[str, str]
) -> None:
    missing = "0" * 32
    resp = await receipts_client.post(
        f"/v1/sessions/{missing}/delivery-receipts", json=_payload(sessions)
    )
    assert resp.status_code == 404

    resp = await _post(receipts_client, sessions, implementer_conversation_id=missing)
    assert resp.status_code == 404


async def test_malformed_digest_shape_is_rejected_not_recorded(
    receipts_client: httpx.AsyncClient, sessions: dict[str, str]
) -> None:
    resp = await _post(receipts_client, sessions, current_target_digest="not-a-digest")
    assert resp.status_code == 422
    listing = await receipts_client.get(f"/v1/sessions/{sessions['parent']}/delivery-receipts")
    assert listing.json()["data"] == []


async def test_get_receipt_is_scoped_to_its_session(
    receipts_client: httpx.AsyncClient, sessions: dict[str, str], db_uri: str
) -> None:
    body = (await _post(receipts_client, sessions)).json()
    conv_store = SqlAlchemyConversationStore(db_uri)
    other = conv_store.create_conversation()
    resp = await receipts_client.get(f"/v1/sessions/{other.id}/delivery-receipts/{body['id']}")
    assert resp.status_code == 404


async def test_a_receipt_read_with_no_current_state_says_freshness_was_not_checked(
    receipts_client: httpx.AsyncClient, sessions: dict[str, str]
) -> None:
    """Unchecked and unchanged must not render the same."""
    body = (await _post(receipts_client, sessions)).json()
    fetched = (
        await receipts_client.get(
            f"/v1/sessions/{sessions['parent']}/delivery-receipts/{body['id']}"
        )
    ).json()
    assert fetched["review_freeze"]["stale"] is False
    assert fetched["review_freeze"]["reason_codes"] == [CURRENT_STATE_UNOBSERVED]


async def test_a_receipt_whose_candidate_moved_after_review_reads_as_not_ready(
    receipts_client: httpx.AsyncClient, sessions: dict[str, str]
) -> None:
    """A mutation after the review invalidates the stored verdict at read time."""
    body = (await _post(receipts_client, sessions)).json()
    fetched = (
        await receipts_client.get(
            f"/v1/sessions/{sessions['parent']}/delivery-receipts/{body['id']}",
            params={"current_candidate_digest": "9" * 64, "current_target_digest": _TARGET},
        )
    ).json()
    assert fetched["outcome"] == NOT_READY
    assert SUPERSEDED_BY_MUTATION in fetched["reason_codes"]
    assert fetched["review_freeze"]["stale"] is True
    # The row itself is untouched: staleness is computed, never written.
    assert fetched["stored_outcome"] == body["stored_outcome"]
    assert fetched["reviewed_candidate_digest"] == _CANDIDATE_DIGEST


async def test_a_receipt_matching_the_current_artifacts_keeps_its_stored_outcome(
    receipts_client: httpx.AsyncClient, sessions: dict[str, str]
) -> None:
    body = (await _post(receipts_client, sessions)).json()
    fetched = (
        await receipts_client.get(
            f"/v1/sessions/{sessions['parent']}/delivery-receipts/{body['id']}",
            params={
                "current_candidate_digest": _CANDIDATE_DIGEST,
                "current_target_digest": _TARGET,
            },
        )
    ).json()
    assert fetched["review_freeze"]["stale"] is False
    assert fetched["review_freeze"]["reason_codes"] == []
    assert fetched["outcome"] == body["outcome"]


async def test_a_later_receipt_for_the_same_files_supersedes_the_earlier_verdict(
    receipts_client: httpx.AsyncClient,
    sessions: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The re-check the server can run unaided: the same files, a new digest."""
    clock = iter([1_000_000_000_000_000, 1_000_000_060_000_000])
    monkeypatch.setattr(
        "omnigent.server.routes.delivery_receipts.now_epoch_us",
        lambda: next(clock),
    )
    first = (await _post(receipts_client, sessions)).json()
    moved = [dict(item) for item in _ARTIFACTS]
    moved[0]["sha256"] = "8" * 64
    moved_refs = tuple(
        ArtifactRef(path=item["path"], sha256=item["sha256"], size_bytes=item["size_bytes"])
        for item in moved
    )
    moved_digest = compute_artifact_set_digest(moved_refs)
    review = {
        "reviewed_candidate_digest": moved_digest,
        "reviewed_target_digest": _TARGET,
        "verdict": "APPROVE",
        "review_evidence": {"kind": "review", "reference": "review-2", "succeeded": True},
        "pre_tree_digest": _TREE,
        "post_tree_digest": _TREE,
    }
    second = (
        await _post(
            receipts_client,
            sessions,
            artifacts=moved,
            candidate_digest=moved_digest,
            review=review,
        )
    ).json()
    assert second["id"] != first["id"]

    listing = (
        await receipts_client.get(f"/v1/sessions/{sessions['parent']}/delivery-receipts")
    ).json()["data"]
    earlier = next(item for item in listing if item["id"] == first["id"])
    later = next(item for item in listing if item["id"] == second["id"])
    assert earlier["review_freeze"]["stale"] is True
    assert SUPERSEDED_BY_MUTATION in earlier["reason_codes"]
    assert earlier["outcome"] == NOT_READY
    assert later["review_freeze"]["stale"] is False
