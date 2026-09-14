"""Delivery uses real task records and a fenced runner, not requester assertions."""

import hashlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.orchestration.artifact_bound_delivery_gate import (
    ArtifactRef,
    compute_artifact_set_digest,
)
from omnigent.runner.delivery_receipt_dispatch import execute_delivery_receipt_tool
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore
from tests.server.routes.test_delivery_receipts import receipts_app, receipts_client, sessions

__all__ = ["receipts_app", "receipts_client", "sessions"]
_TOKEN = "isolated-test-runner-token"


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["implementer", "reviewer"])
@pytest.mark.parametrize("source", ["user_pin", "router"])
@pytest.mark.parametrize("observed", ["", "  "])
async def test_selected_model_without_observation_refuses_delivery(
    receipts_client, sessions, observed_candidate, tmp_path, db_uri, role, source, observed
):
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.update_conversation(
        sessions[role],
        model_override="gpt-5.6-luna",
        model_selection_source=source,
        reported_model=observed,
    )
    receipts_client.headers[RUNNER_TUNNEL_TOKEN_HEADER] = _TOKEN
    result = json.loads(
        await execute_delivery_receipt_tool(
            observed_candidate,
            server_client=receipts_client,
            conversation_id=sessions["parent"],
            workspace=tmp_path,
        )
    )
    assert result["outcome"] == "NOT_READY", result
    assert "MODEL_SELECTION_UNVERIFIED" in result["reason_codes"]
    assert "MODEL_SELECTION_MISMATCH" not in result["reason_codes"]


@pytest.fixture
def observed_candidate(db_uri: str, sessions: dict[str, str], tmp_path: Path) -> dict[str, Any]:
    tasks = SqlAlchemyTaskStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.set_runner_id(sessions["parent"], token_bound_runner_id(_TOKEN))
    root = tasks.create(
        goal="Deliver project",
        acceptance_kind="artifact",
        acceptance_spec={"path": "output.txt"},
        conversation_id=sessions["parent"],
    )
    tasks.transition(root.id, "ready")
    tasks.transition(root.id, "running")
    (tmp_path / "output.txt").write_bytes(b"result")
    (tmp_path / "target.txt").write_bytes(b"base")
    artifact = {
        "path": "output.txt",
        "sha256": hashlib.sha256(b"result").hexdigest(),
        "size_bytes": 6,
    }
    target = {"path": "target.txt", "sha256": hashlib.sha256(b"base").hexdigest(), "size_bytes": 4}
    candidate_digest = compute_artifact_set_digest([ArtifactRef(**artifact)])
    target_digest = compute_artifact_set_digest([ArtifactRef(**target)])
    review = {
        "reviewed_candidate_digest": candidate_digest,
        "reviewed_target_digest": target_digest,
        "verdict": "APPROVE",
        "pre_tree_digest": "4" * 64,
        "post_tree_digest": "4" * 64,
        "review_evidence": {"kind": "review", "reference": "review.json", "succeeded": True},
    }
    (tmp_path / "review.json").write_text(json.dumps(review), encoding="utf-8")
    (tmp_path / "target.json").write_text(json.dumps({"artifacts": [target]}), encoding="utf-8")

    def close_task(
        role: str, kind: str, spec: dict[str, Any], detail: dict[str, Any]
    ) -> dict[str, str]:
        task = tasks.create(
            goal="Verify delivery",
            acceptance_kind=kind,
            acceptance_spec=spec,
            conversation_id=sessions[role],
        )
        tasks.transition(task.id, "ready")
        tasks.transition(task.id, "running")
        check = tasks.record_check(
            task.id, outcome="passed", provenance="platform_observed", detail=detail
        )
        tasks.transition(task.id, "succeeded", terminal_reason="observed acceptance passed")
        return {"task_id": task.id, "check_id": check.id}

    refs = {
        "self_check": close_task(
            "implementer",
            "command",
            {"command": "verify", "artifacts": ["output.txt"]},
            {"exit_code": 0, "artifacts": [artifact]},
        )
    }
    for role, session in [("review", "reviewer"), ("target", "parent")]:
        content = (tmp_path / f"{role}.json").read_bytes()
        refs[role] = close_task(
            session,
            "artifact",
            {"path": f"{role}.json"},
            {"sha256": hashlib.sha256(content).hexdigest(), "size_bytes": len(content)},
        )
    return {
        "implementer_conversation_id": sessions["implementer"],
        "reviewer_conversation_id": sessions["reviewer"],
        "artifacts": [artifact],
        "candidate_digest": candidate_digest,
        "self_check_evidence": {
            "kind": "command",
            "reference": refs["self_check"]["check_id"],
            "succeeded": True,
        },
        "review": review,
        "current_target_digest": target_digest,
        "task_evidence": refs,
    }


@pytest.mark.asyncio
async def test_observed_delivery_survives_store_roundtrip(
    receipts_client: httpx.AsyncClient,
    sessions: dict[str, str],
    observed_candidate: dict[str, Any],
    tmp_path: Path,
) -> None:
    receipts_client.headers[RUNNER_TUNNEL_TOKEN_HEADER] = _TOKEN
    result = json.loads(
        await execute_delivery_receipt_tool(
            observed_candidate,
            server_client=receipts_client,
            conversation_id=sessions["parent"],
            workspace=tmp_path,
        )
    )
    assert result["outcome"] == "READY_FOR_HUMAN_MERGE", result
    assert result["artifacts_observed"] is True
    assert result["review_submission_observed"] is True
    assert result["self_check_evidence_observed"] is True
    assert result["target_digest_observed"] is True
    fetched = await receipts_client.get(
        f"/v1/sessions/{sessions['parent']}/delivery-receipts/{result['id']}"
    )
    assert fetched.json()["verification"] == result["verification"]
    assert fetched.json()["outcome"] == "READY_FOR_HUMAN_MERGE"


@pytest.mark.asyncio
async def test_unbound_caller_cannot_attest_observed_delivery(
    receipts_client: httpx.AsyncClient,
    sessions: dict[str, str],
    observed_candidate: dict[str, Any],
    tmp_path: Path,
) -> None:
    result = json.loads(
        await execute_delivery_receipt_tool(
            observed_candidate,
            server_client=receipts_client,
            conversation_id=sessions["parent"],
            workspace=tmp_path,
        )
    )
    assert result["outcome"] == "NOT_READY"
    assert "BOUND_RUNNER_REQUIRED" in result["reason_codes"]
    assert result["artifacts_observed"] is False


@pytest.mark.asyncio
async def test_observed_delivery_refuses_mismatched_selected_model(
    receipts_client: httpx.AsyncClient,
    sessions: dict[str, str],
    observed_candidate: dict[str, Any],
    tmp_path: Path,
    db_uri: str,
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.update_conversation(
        sessions["reviewer"],
        model_override="gpt-5.6-luna",
        reported_model="gpt-6-astra",
    )
    receipts_client.headers[RUNNER_TUNNEL_TOKEN_HEADER] = _TOKEN
    result = json.loads(
        await execute_delivery_receipt_tool(
            observed_candidate,
            server_client=receipts_client,
            conversation_id=sessions["parent"],
            workspace=tmp_path,
        )
    )
    assert result["outcome"] == "NOT_READY", result
    assert "MODEL_SELECTION_MISMATCH" in result["reason_codes"]
    evidence = result["verification"]["model_selection"]["reviewer"]
    assert evidence["requested_model"] == "gpt-5.6-luna"
    assert evidence["observed_model"] == "gpt-6-astra"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["output.txt", "review.json", "target.txt", "target.json"])
async def test_changed_delivery_files_are_refused(
    receipts_client: httpx.AsyncClient,
    sessions: dict[str, str],
    observed_candidate: dict[str, Any],
    tmp_path: Path,
    path: str,
) -> None:
    receipts_client.headers[RUNNER_TUNNEL_TOKEN_HEADER] = _TOKEN
    (tmp_path / path).write_bytes(b"changed")
    result = await execute_delivery_receipt_tool(
        observed_candidate,
        server_client=receipts_client,
        conversation_id=sessions["parent"],
        workspace=tmp_path,
    )
    assert result.startswith("Error:"), result
    rows = await receipts_client.get(f"/v1/sessions/{sessions['parent']}/delivery-receipts")
    assert rows.json()["data"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["self_check", "review", "target"])
async def test_forged_check_ids_are_refused(
    receipts_client: httpx.AsyncClient,
    sessions: dict[str, str],
    observed_candidate: dict[str, Any],
    tmp_path: Path,
    role: str,
) -> None:
    receipts_client.headers[RUNNER_TUNNEL_TOKEN_HEADER] = _TOKEN
    observed_candidate["task_evidence"][role]["check_id"] = "f" * 32
    result = await execute_delivery_receipt_tool(
        observed_candidate,
        server_client=receipts_client,
        conversation_id=sessions["parent"],
        workspace=tmp_path,
    )
    assert result.startswith("Error:"), result


@pytest.mark.asyncio
@pytest.mark.parametrize("replay", [False, True])
async def test_runner_handover_is_fenced_at_receipt_persistence(
    receipts_client: httpx.AsyncClient,
    sessions: dict[str, str],
    observed_candidate: dict[str, Any],
    tmp_path: Path,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    replay: bool,
) -> None:
    from omnigent.stores.delivery_receipt_store.sqlalchemy_store import (
        SqlAlchemyDeliveryReceiptStore,
    )

    receipts_client.headers[RUNNER_TUNNEL_TOKEN_HEADER] = _TOKEN
    if replay:
        initial = json.loads(
            await execute_delivery_receipt_tool(
                observed_candidate,
                server_client=receipts_client,
                conversation_id=sessions["parent"],
                workspace=tmp_path,
            )
        )
        assert initial["outcome"] == "READY_FOR_HUMAN_MERGE"
    original = SqlAlchemyDeliveryReceiptStore.add

    def handover_then_persist(store, receipt):
        SqlAlchemyConversationStore(db_uri).replace_runner_id(
            sessions["parent"], "replacement-runner"
        )
        return original(store, receipt)

    monkeypatch.setattr(SqlAlchemyDeliveryReceiptStore, "add", handover_then_persist)
    receipts_client.headers[RUNNER_TUNNEL_TOKEN_HEADER] = _TOKEN
    result = await execute_delivery_receipt_tool(
        observed_candidate,
        server_client=receipts_client,
        conversation_id=sessions["parent"],
        workspace=tmp_path,
    )
    assert result.startswith("Error: delivery_receipt returned 403"), result
    rows = await receipts_client.get(f"/v1/sessions/{sessions['parent']}/delivery-receipts")
    assert len(rows.json()["data"]) == int(replay)
