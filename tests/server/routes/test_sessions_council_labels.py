"""HTTP-level reservation of the ``omnigent.council.*`` label namespace.

Mirrors the ``cost_control.*`` create-door tests: both the JSON
``POST /v1/sessions`` door (the one ``sys_session_send`` uses) and the
multipart bundled-create door must refuse a client-seeded council
label, or the roster/stage/cap authorization store is forgeable from
turn one.
"""

from __future__ import annotations

import json as _json
from pathlib import Path

from fastapi.testclient import TestClient

from omnigent.orchestration.council_roster import LABEL_SEAT
from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from omnigent.stores.artifact_store.local import LocalArtifactStore
from tests.server.helpers import build_agent_bundle
from tests.server.routes.test_sessions_cost_labels import (
    ALICE,
    _multi_user_app,
    _seed_session,
    stores,  # noqa: F401 — reused pytest fixture
)


def test_json_create_rejects_council_label_seed(stores) -> None:  # noqa: F811
    """The JSON door sys_session_send posts through must refuse a
    council seat-label seed."""
    _seed_session(stores)
    app = _multi_user_app(stores)
    resp = TestClient(app).post(
        "/v1/sessions",
        json={
            "agent_id": "087b7cb7ac30abf4debfaa578d052ec6",
            "labels": {LABEL_SEAT: "true"},
        },
        headers={"X-Forwarded-Email": ALICE, "Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    )
    assert resp.status_code == 400
    assert "omnigent.council." in resp.json()["error"]["message"]


def test_bundled_create_rejects_council_label_seed(stores, tmp_path: Path) -> None:  # noqa: F811
    app = _multi_user_app(stores, artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")))
    bundle = build_agent_bundle(name="test-agent")
    resp = TestClient(app).post(
        "/v1/sessions",
        data={"metadata": _json.dumps({"labels": {LABEL_SEAT: "true"}})},
        files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
        headers={"X-Forwarded-Email": ALICE, "Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    )
    assert resp.status_code == 400
    assert "omnigent.council." in resp.json()["error"]["message"]


def test_json_create_with_ordinary_labels_still_succeeds(stores) -> None:  # noqa: F811
    """The council gate is namespace-scoped — plain labels still seed."""
    conversation_store = stores[0]
    _seed_session(stores)
    app = _multi_user_app(stores)
    resp = TestClient(app).post(
        "/v1/sessions",
        json={"agent_id": "087b7cb7ac30abf4debfaa578d052ec6", "labels": {"team": "ml"}},
        headers={"X-Forwarded-Email": ALICE, "Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    )
    assert resp.status_code == 201
    conv = conversation_store.get_conversation(resp.json()["id"])
    assert conv is not None
    assert conv.labels["team"] == "ml"
