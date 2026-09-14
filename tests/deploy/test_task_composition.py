"""Every composition root must expose the task vertical.

Upstream's ``tasks`` table was dropped because no production path ever
created a row in it. These tests are the guard against repeating that:
a store that is defined but never constructed is dead, and the failure
is silent — the routes simply do not exist and every read returns
nothing. Each root that builds a server app is checked here.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

_TASK_ROUTES = {
    "/v1/tasks",
    "/v1/tasks/{task_id}",
    "/v1/tasks/{task_id}/transitions",
    "/v1/tasks/{task_id}/acceptance-checks",
}


def _create_app_call(source_path: Path) -> ast.Call:
    """Find the single ``create_app(...)`` call in a composition root.

    :param source_path: The module to parse.
    :returns: The call node.
    """
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "create_app"
    ]
    assert len(calls) == 1, f"expected one create_app call in {source_path}, got {len(calls)}"
    return calls[0]


def _constructs(source_path: Path, name: str) -> bool:
    """Whether a module constructs the named class anywhere.

    :param source_path: The module to parse.
    :param name: The class name to look for.
    :returns: ``True`` when the module calls ``name(...)``.
    """
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    return any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name
        for node in ast.walk(tree)
    )


@pytest.mark.parametrize(
    "source",
    [
        "omnigent/cli.py",
        "deploy/docker/entrypoint.py",
        "deploy/databricks/src/app.py",
        "scripts/dump_openapi.py",
    ],
)
def test_composition_root_constructs_and_passes_the_task_store(source: str) -> None:
    """A root that omits the store mounts no task routes at all.

    :param source: Repo-relative path of the composition root.
    """
    path = Path(source)
    call = _create_app_call(path)
    assert any(keyword.arg == "task_store" for keyword in call.keywords), (
        f"{source} builds an app without task_store"
    )
    assert _constructs(path, "SqlAlchemyTaskStore"), f"{source} never constructs the task store"


def test_docker_build_app_mounts_task_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Docker root is exercised for real, not only parsed.

    :param tmp_path: Pytest temporary directory fixture.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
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

    assert {route.path for route in built.app.routes} >= _TASK_ROUTES


def test_published_spec_documents_the_task_routes() -> None:
    """A route absent from openapi.json is a route clients cannot find."""
    import json

    spec = json.loads(Path("openapi.json").read_text(encoding="utf-8"))
    assert set(spec["paths"]) >= _TASK_ROUTES
