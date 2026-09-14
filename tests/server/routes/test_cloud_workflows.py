from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.cloud_execution.fake import FakeCloudCodingProvider
from omnigent.cloud_execution.models import CloudArtifact, CloudEvent
from omnigent.cloud_execution.workflow_service import CloudWorkflowService, ProviderRegistry
from omnigent.cloud_execution.workflow_store import SqlAlchemyCloudWorkflowStore
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

ALICE = {"X-Forwarded-Email": "alice@example.com"}
BOB = {"X-Forwarded-Email": "bob@example.com"}


@pytest.fixture()
def cloud_app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    registry = ProviderRegistry()
    registry.register("jules", FakeCloudCodingProvider(), secret_ref="env:JULES_API_KEY")
    service = CloudWorkflowService(
        store=SqlAlchemyCloudWorkflowStore(db_uri), registry=registry, clock=lambda: 100
    )
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        project_store=SqlAlchemyProjectStore(db_uri),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        cloud_workflow_service=service,
    )


@pytest_asyncio.fixture()
async def cloud_client(cloud_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=cloud_app), base_url="http://test"
    ) as client:
        yield client


async def test_cloud_routes_require_auth_create_and_owner_scope(
    cloud_client: httpx.AsyncClient,
) -> None:
    assert (await cloud_client.get("/v1/cloud/providers/jules")).status_code == 401
    provider = await cloud_client.get("/v1/cloud/providers/jules", headers=ALICE)
    assert provider.json()["configured"] is True
    assert "secret" not in provider.text.lower()

    project = (
        await cloud_client.post("/v1/projects", json={"name": "Cloud"}, headers=ALICE)
    ).json()
    created = await cloud_client.post(
        f"/v1/projects/{project['id']}/cloud/tasks",
        headers=ALICE,
        json={
            "provider": "jules",
            "source_id": "fake-source-1",
            "starting_branch": "main",
            "prompt": "Fix it",
            "output_mode": "patch",
        },
    )
    assert created.status_code == 200
    task = created.json()
    assert task["state"] == "queued"
    assert "prompt" not in task

    assert (
        await cloud_client.get(
            f"/v1/projects/{project['id']}/cloud/tasks/{task['id']}", headers=BOB
        )
    ).status_code == 404
    listed = await cloud_client.get(f"/v1/projects/{project['id']}/cloud/tasks", headers=ALICE)
    assert [item["id"] for item in listed.json()["data"]] == [task["id"]]
    events = await cloud_client.get(
        f"/v1/projects/{project['id']}/cloud/tasks/{task['id']}/events", headers=ALICE
    )
    assert events.json() == {"object": "list", "data": [], "has_more": False}


async def test_cloud_create_refuses_an_output_mode_the_provider_cannot_deliver(
    cloud_client: httpx.AsyncClient,
) -> None:
    project = (
        await cloud_client.post("/v1/projects", json={"name": "Cloud"}, headers=ALICE)
    ).json()
    response = await cloud_client.post(
        f"/v1/projects/{project['id']}/cloud/tasks",
        headers=ALICE,
        json={
            "provider": "jules",
            "source_id": "fake-source-1",
            "starting_branch": "main",
            "prompt": "Fix it",
            "output_mode": "pull_request",
        },
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "cloud_output_mode_unsupported"


async def test_cloud_create_rejects_unknown_request_fields(
    cloud_client: httpx.AsyncClient,
) -> None:
    project = (
        await cloud_client.post("/v1/projects", json={"name": "Cloud"}, headers=ALICE)
    ).json()

    response = await cloud_client.post(
        f"/v1/projects/{project['id']}/cloud/tasks",
        headers=ALICE,
        json={
            "provider": "jules",
            "source_id": "fake-source-1",
            "starting_branch": "main",
            "prompt": "Fix it",
            "unexpected": "not part of the wire contract",
        },
    )

    assert response.status_code == 422


def test_cloud_openapi_uses_stable_operations_and_concrete_models(cloud_app: FastAPI) -> None:
    spec = cloud_app.openapi()
    expected_operations = {
        ("get", "/v1/cloud/providers/{provider_name}"): (
            "get_cloud_provider_status",
            "CloudProviderStatusResponse",
        ),
        ("post", "/v1/projects/{project_id}/cloud/tasks"): (
            "create_cloud_workflow_task",
            "CloudWorkflowTaskResponse",
        ),
        ("get", "/v1/projects/{project_id}/cloud/tasks"): (
            "list_cloud_workflow_tasks",
            "CloudWorkflowTaskListResponse",
        ),
        ("get", "/v1/projects/{project_id}/cloud/tasks/{task_id}"): (
            "get_cloud_workflow_task",
            "CloudWorkflowTaskResponse",
        ),
        ("get", "/v1/projects/{project_id}/cloud/tasks/{task_id}/events"): (
            "list_cloud_workflow_events",
            "CloudWorkflowEventListResponse",
        ),
        (
            "get",
            "/v1/projects/{project_id}/cloud/tasks/{task_id}/artifacts/{artifact_id}/preview",
        ): ("preview_cloud_workflow_artifact", "CloudWorkflowArtifactPreviewResponse"),
        (
            "get",
            "/v1/projects/{project_id}/cloud/tasks/{task_id}/artifacts/{artifact_id}/download",
        ): ("download_cloud_workflow_artifact", None),
    }

    for (method, path), (operation_id, response_schema) in expected_operations.items():
        operation = spec["paths"][path][method]
        assert operation["operationId"] == operation_id
        if response_schema is not None:
            assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
                "$ref": f"#/components/schemas/{response_schema}"
            }
        for status in ("401", "403", "404", "409", "412", "429", "502", "503"):
            response = operation["responses"].get(status)
            if response is not None:
                assert response["content"]["application/json"]["schema"] == {
                    "$ref": "#/components/schemas/CloudWorkflowErrorResponse"
                }

    schemas = spec["components"]["schemas"]
    for name in (
        "CloudCapabilitiesResponse",
        "CloudProviderStatusResponse",
        "CreateCloudWorkflowRequest",
        "CloudWorkflowTaskResponse",
        "CloudWorkflowTaskListResponse",
        "CloudWorkflowArtifactMetadataResponse",
        "CloudWorkflowEventResponse",
        "CloudWorkflowEventListResponse",
        "CloudWorkflowArtifactPreviewResponse",
        "CloudWorkflowErrorDetail",
        "CloudWorkflowErrorResponse",
    ):
        assert schemas[name]["additionalProperties"] is False

    def assert_no_unconstrained_object(node: object) -> None:
        if isinstance(node, dict):
            assert node.get("additionalProperties") is not True
            for value in node.values():
                assert_no_unconstrained_object(value)
        elif isinstance(node, list):
            for value in node:
                assert_no_unconstrained_object(value)

    for method, path in expected_operations:
        assert_no_unconstrained_object(spec["paths"][path][method]["responses"]["200"])


async def test_artifact_preview_and_download_are_bounded_and_owner_scoped(
    cloud_app: FastAPI, cloud_client: httpx.AsyncClient
) -> None:
    project = (
        await cloud_client.post("/v1/projects", json={"name": "Cloud"}, headers=ALICE)
    ).json()
    task = (
        await cloud_client.post(
            f"/v1/projects/{project['id']}/cloud/tasks",
            headers=ALICE,
            json={
                "provider": "jules",
                "source_id": "fake-source-1",
                "starting_branch": "main",
                "prompt": "Fix it",
            },
        )
    ).json()
    service = cloud_app.state.cloud_workflow_service
    service.store.add_events(
        task["id"],
        (
            CloudEvent(
                provider_event_id="event-1",
                timestamp=datetime(2026, 8, 26, tzinfo=UTC),
                originator="agent",
                description="Patch ready",
                artifacts=(
                    CloudArtifact(kind="patch", media_type="text/x-diff", patch="0123456789"),
                ),
            ),
        ),
        now=101,
    )
    artifact_id = service.store.list_events(task["id"])[0].artifacts[0].id
    base = f"/v1/projects/{project['id']}/cloud/tasks/{task['id']}/artifacts/{artifact_id}"

    preview = await cloud_client.get(f"{base}/preview?limit=4", headers=ALICE)
    assert preview.json()["content"] == "0123"
    assert preview.json()["truncated"] is True
    download = await cloud_client.get(f"{base}/download", headers=ALICE)
    assert download.text == "0123456789"
    assert download.headers["content-disposition"].startswith("attachment;")
    assert (await cloud_client.get(f"{base}/preview", headers=BOB)).status_code == 404


async def test_events_are_metadata_only_and_page_size_is_bounded(
    cloud_app: FastAPI, cloud_client: httpx.AsyncClient
) -> None:
    project = (
        await cloud_client.post("/v1/projects", json={"name": "Cloud"}, headers=ALICE)
    ).json()
    task = (
        await cloud_client.post(
            f"/v1/projects/{project['id']}/cloud/tasks",
            headers=ALICE,
            json={
                "provider": "jules",
                "source_id": "fake-source-1",
                "starting_branch": "main",
                "prompt": "Fix it",
            },
        )
    ).json()
    service = cloud_app.state.cloud_workflow_service
    for index in range(2):
        service.store.add_events(
            task["id"],
            (
                CloudEvent(
                    provider_event_id=f"event-{index}",
                    timestamp=datetime(2026, 8, 26, 0, index, tzinfo=UTC),
                    originator="agent",
                    description="Patch ready",
                    artifacts=(
                        CloudArtifact(kind="patch", media_type="text/x-diff", patch="x" * 60_000),
                    ),
                ),
            ),
            now=101 + index,
        )

    response = await cloud_client.get(
        f"/v1/projects/{project['id']}/cloud/tasks/{task['id']}/events?limit=1",
        headers=ALICE,
    )

    body = response.json()
    assert len(body["data"]) == 1
    assert body["has_more"] is True
    artifact = body["data"][0]["artifacts"][0]
    assert artifact == {
        "id": artifact["id"],
        "object": "cloud.artifact",
        "kind": "patch",
        "media_type": "text/x-diff",
        "base_commit": None,
        "checksum": artifact["checksum"],
        "byte_size": 60_000,
        "created_at": 101,
    }


async def test_artifact_download_content_type_is_restricted_to_text_allowlist(
    cloud_app: FastAPI, cloud_client: httpx.AsyncClient
) -> None:
    project = (
        await cloud_client.post("/v1/projects", json={"name": "Cloud"}, headers=ALICE)
    ).json()
    task = (
        await cloud_client.post(
            f"/v1/projects/{project['id']}/cloud/tasks",
            headers=ALICE,
            json={
                "provider": "jules",
                "source_id": "fake-source-1",
                "starting_branch": "main",
                "prompt": "Fix it",
            },
        )
    ).json()
    service = cloud_app.state.cloud_workflow_service
    service.store.add_events(
        task["id"],
        (
            CloudEvent(
                provider_event_id="event-html",
                timestamp=datetime(2026, 8, 26, tzinfo=UTC),
                originator="agent",
                description="Unsafe media declaration",
                artifacts=(CloudArtifact(kind="log", media_type="text/html", text="<b>x</b>"),),
            ),
        ),
        now=101,
    )
    artifact_id = service.store.list_events(task["id"])[0].artifacts[0].id

    response = await cloud_client.get(
        f"/v1/projects/{project['id']}/cloud/tasks/{task['id']}/artifacts/{artifact_id}/download",
        headers=ALICE,
    )

    assert response.headers["content-type"] == "text/plain; charset=utf-8"
