from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.server.routes.tasks import create_tasks_router
from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore


def test_preview_apply_and_missing_snapshot_contract(db_uri):
    store = SqlAlchemyTaskStore(db_uri)
    task = store.create(
        goal="fixture",
        acceptance_kind="command",
        acceptance_spec={"command": "echo fixture"},
        now=1,
    )
    app = FastAPI()
    app.include_router(create_tasks_router(store), prefix="/v1")
    client = TestClient(app)
    response = client.post("/v1/tasks/reconciliation", json={})
    assert response.status_code == 200
    data = response.json()["data"]
    assert store.get(task.id).state == "draft"
    assert client.post("/v1/tasks/reconciliation", json={"dry_run": False}).status_code == 422
    applied = client.post("/v1/tasks/reconciliation", json={"dry_run": False, "expected": data})
    assert applied.status_code == 200
    assert store.get(task.id).state == "abandoned"
    assert (
        client.post("/v1/tasks/reconciliation", json={"dry_run": False, "expected": data}).json()
        == applied.json()
    )


def test_changed_snapshot_is_http_conflict(db_uri):
    store = SqlAlchemyTaskStore(db_uri)
    store.create(
        goal="fixture",
        acceptance_kind="command",
        acceptance_spec={"command": "echo fixture"},
        now=1,
    )
    app = FastAPI()
    app.include_router(create_tasks_router(store), prefix="/v1")
    client = TestClient(app)
    data = client.post("/v1/tasks/reconciliation", json={}).json()["data"]
    data[0]["expected_updated_at"] += 1
    assert (
        client.post(
            "/v1/tasks/reconciliation", json={"dry_run": False, "expected": data}
        ).status_code
        == 409
    )
