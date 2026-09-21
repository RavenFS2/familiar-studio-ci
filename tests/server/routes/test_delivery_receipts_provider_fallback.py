"""Provider families resolve for children that never report a model (FS-OMNI-13).

``reported_model`` is written only by native-terminal forwarders. Both
receipts ever recorded on the live server (2026-09-10) named an in-process
implementer (``deepseek``) and an ACP reviewer (``nebius_kimi``): neither had
reported, so the route resolved no provider for either and the gate refused
with ``PROVIDER_UNRESOLVED`` / ``REVIEWER_PROVIDER_MISSING`` — a structural
NOT_READY no review could overcome. The route now reads the child's pinned
``model_override`` and, failing that, the harness id, before giving up.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.db.utils import generate_agent_id
from omnigent.orchestration.artifact_bound_delivery_gate import (
    ArtifactRef,
    compute_artifact_set_digest,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.routes.delivery_receipts import resolve_child_model
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.delivery_receipt_store.sqlalchemy_store import (
    SqlAlchemyDeliveryReceiptStore,
)
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

_REFS = (ArtifactRef(path="src/app.py", sha256="1" * 64, size_bytes=10),)
_ARTIFACTS: list[dict[str, Any]] = [
    {"path": ref.path, "sha256": ref.sha256, "size_bytes": ref.size_bytes} for ref in _REFS
]
_DIGEST = compute_artifact_set_digest(_REFS)
_TARGET = "3" * 64
_TREE = "4" * 64


@pytest.fixture()
def app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        delivery_receipt_store=SqlAlchemyDeliveryReceiptStore(db_uri),
    )


@pytest_asyncio.fixture()
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        yield http


def _sessions(db_uri: str, *, implementer_model: str, reviewer_model: str) -> dict[str, str]:
    """Seed a parent with two children pinned by ``model_override``, never reporting."""
    agent_store = SqlAlchemyAgentStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_id = generate_agent_id()
    agent_store.create(agent_id, name="fallback-agent", bundle_location="test:///bundle")
    parent = conv_store.create_conversation(agent_id=agent_id)
    implementer = conv_store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=parent.id,
        sub_agent_name="deepseek",
        title="deepseek:one",
        agent_id=agent_id,
    )
    reviewer = conv_store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=parent.id,
        sub_agent_name="nebius_kimi",
        title="nebius_kimi:one",
        agent_id=agent_id,
    )
    conv_store.update_conversation(implementer.id, model_override=implementer_model)
    conv_store.update_conversation(reviewer.id, model_override=reviewer_model)
    return {"parent": parent.id, "implementer": implementer.id, "reviewer": reviewer.id}


def _payload(sessions: dict[str, str]) -> dict[str, Any]:
    return {
        "implementer_conversation_id": sessions["implementer"],
        "reviewer_conversation_id": sessions["reviewer"],
        "artifacts": [dict(item) for item in _ARTIFACTS],
        "candidate_digest": _DIGEST,
        "self_check_evidence": {"kind": "self_check", "reference": "ci-1", "succeeded": True},
        "review": {
            "reviewed_candidate_digest": _DIGEST,
            "reviewed_target_digest": _TARGET,
            "verdict": "APPROVE",
            "review_evidence": {"kind": "review", "reference": "review-1", "succeeded": True},
            "pre_tree_digest": _TREE,
            "post_tree_digest": _TREE,
        },
        "current_target_digest": _TARGET,
    }


@pytest.mark.asyncio
async def test_pinned_models_resolve_families_but_still_require_observed_evidence(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """Provider resolution from pins does not attest model identity or execution."""
    sessions = _sessions(db_uri, implementer_model="deepseek-chat", reviewer_model="kimi-k2")

    response = await client.post(
        f"/v1/sessions/{sessions['parent']}/delivery-receipts", json=_payload(sessions)
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["outcome"] == "NOT_READY"
    assert body["reason_codes"] == ["PLATFORM_EVIDENCE_REQUIRED", "MODEL_SELECTION_UNVERIFIED"]
    assert body["implementer"]["provider"] == "deepseek"
    assert body["implementer"]["model"] == "deepseek-chat"
    assert body["reviewer"]["provider"] == "kimi"


@pytest.mark.asyncio
async def test_same_family_pinned_models_still_fail_independence(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """Resolving more is not resolving loosely: two kimi seats are not independent."""
    sessions = _sessions(db_uri, implementer_model="kimi-k2", reviewer_model="kimi-k2-thinking")

    response = await client.post(
        f"/v1/sessions/{sessions['parent']}/delivery-receipts", json=_payload(sessions)
    )

    assert response.status_code == 200
    body = response.json()
    assert body["outcome"] == "NOT_READY"
    assert "PROVIDER_NOT_INDEPENDENT" in body["reason_codes"]


class TestResolveChildModel:
    def _child(self, **fields: Any) -> SimpleNamespace:
        base = {
            "reported_model": None,
            "model_override": None,
            "harness_override": None,
            "sub_agent_name": None,
            "agent_id": None,
        }
        base.update(fields)
        return SimpleNamespace(**base)

    def test_reported_model_wins_over_the_pin(self) -> None:
        child = self._child(reported_model="claude-opus-4-8", model_override="gpt-5.6")
        assert resolve_child_model(child, agent_store=None, agent_cache=None) == (
            "claude-opus-4-8",
            "claude",
        )

    def test_the_pin_is_used_when_nothing_was_reported(self) -> None:
        child = self._child(model_override="deepseek-chat")
        assert resolve_child_model(child, agent_store=None, agent_cache=None) == (
            "deepseek-chat",
            "deepseek",
        )

    def test_a_vendor_named_harness_classifies_a_modelless_child(self) -> None:
        child = self._child(harness_override="kimi-native")
        assert resolve_child_model(child, agent_store=None, agent_cache=None) == (None, "kimi")

    def test_the_sub_agent_spec_supplies_the_model(self) -> None:
        sub = SimpleNamespace(
            name="worker",
            executor=SimpleNamespace(model="qwen3-coder", config={"harness": "acp:qwen"}),
        )
        loaded = SimpleNamespace(spec=SimpleNamespace(sub_agents=[sub]))
        agent_store = SimpleNamespace(
            get=lambda agent_id: SimpleNamespace(
                id=agent_id, bundle_location="loc", session_id=None
            )
        )
        agent_cache = SimpleNamespace(load=lambda *a, **k: loaded)
        child = self._child(sub_agent_name="worker", agent_id="ag_1")
        assert resolve_child_model(child, agent_store=agent_store, agent_cache=agent_cache) == (
            "qwen3-coder",
            "qwen",
        )

    def test_an_unreadable_bundle_fails_closed_not_loud(self) -> None:
        def boom(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("bundle missing")

        agent_store = SimpleNamespace(
            get=lambda agent_id: SimpleNamespace(id=agent_id, bundle_location="x", session_id=None)
        )
        agent_cache = SimpleNamespace(load=boom)
        child = self._child(sub_agent_name="worker", agent_id="ag_1")
        assert resolve_child_model(child, agent_store=agent_store, agent_cache=agent_cache) == (
            None,
            None,
        )

    def test_nothing_on_record_stays_unresolved(self) -> None:
        child = self._child(harness_override="acp:freebuff")
        assert resolve_child_model(child, agent_store=None, agent_cache=None) == (None, None)
