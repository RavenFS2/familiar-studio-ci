"""Deployment composition roots must expose the delivery-receipt vertical."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest


def test_docker_build_app_mounts_delivery_receipt_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Docker must construct the store instead of silently omitting the route."""
    from deploy.docker.entrypoint import _ResolvedConfig, build_app, run_migrations

    monkeypatch.setenv("OMNIGENT_AUTH_ENABLED", "0")
    monkeypatch.delenv("OMNIGENT_AUTH_PROVIDER", raising=False)
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    database_url = f"sqlite:///{(tmp_path / 'docker.db').as_posix()}"
    run_migrations(database_url)

    built = build_app(
        _ResolvedConfig(
            cfg={},
            database_url=database_url,
            artifact_dir=artifact_dir,
            artifact_store_uri=None,
            host="127.0.0.1",
            port=8000,
        )
    )

    assert "/v1/sessions/{session_id}/delivery-receipts" in {
        route.path for route in built.app.routes
    }


def test_databricks_composition_constructs_and_passes_delivery_receipt_store() -> None:
    """The side-effectful Databricks root must wire the same optional store."""
    source_path = Path("deploy/databricks/src/app.py")
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "create_app"
    ]

    assert len(calls) == 1
    assert any(keyword.arg == "delivery_receipt_store" for keyword in calls[0].keywords)
    assert any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "SqlAlchemyDeliveryReceiptStore"
        for node in ast.walk(tree)
    )
