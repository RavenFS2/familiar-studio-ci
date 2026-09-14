from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.cloud_execution.adapter import (
    CloudAuthenticationError,
    CloudProviderError,
    CloudProviderUnavailable,
    CloudQuotaRefusal,
    CloudTransientError,
)
from omnigent.cloud_execution.fake import FakeCloudCodingProvider
from omnigent.cloud_execution.models import CloudSource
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


class _Provider(FakeCloudCodingProvider):
    def __init__(self) -> None:
        super().__init__()
        self.failure: Exception | None = None
        self.calls = 0

    async def list_sources(self) -> tuple[CloudSource, ...]:
        self.calls += 1
        if self.failure is not None:
            raise self.failure
        return (
            CloudSource(
                provider_id="sources/github/acme/widgets",
                display_name="acme/widgets",
                private=True,
                default_branch="trunk",
                branches=("trunk", "release"),
            ),
            CloudSource(
                provider_id="sources/github/acme/unknown-branches",
                display_name="acme/unknown-branches",
                private=False,
            ),
        )


class _HopliteProvider(FakeCloudCodingProvider):
    """A Hoplite source is a project id whose display name is its repository."""

    async def list_sources(self) -> tuple[CloudSource, ...]:
        return (
            CloudSource(
                provider_id="sources/hoplite/proj_42/acme/widgets",
                display_name="acme/widgets",
                private=True,
                default_branch="main",
                branches=("main",),
            ),
        )


@pytest.fixture()
def source_app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    provider = _Provider()
    registry = ProviderRegistry()
    registry.register("jules", provider, secret_ref="env:JULES_API_KEY")
    registry.register("hoplite", _HopliteProvider(), secret_ref="env:HOPLITE_API_KEY")
    service = CloudWorkflowService(
        store=SqlAlchemyCloudWorkflowStore(db_uri), registry=registry, clock=lambda: 100
    )
    app = create_app(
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
    app.state.source_provider = provider
    return app


@pytest_asyncio.fixture()
async def source_client(source_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=source_app), base_url="http://test"
    ) as client:
        yield client


async def test_source_discovery_requires_auth_and_returns_only_safe_typed_fields(
    source_app: FastAPI, source_client: httpx.AsyncClient
) -> None:
    unauthenticated = await source_client.get("/v1/cloud/providers/jules/sources")
    assert unauthenticated.status_code == 401
    assert source_app.state.source_provider.calls == 0

    response = await source_client.get("/v1/cloud/providers/jules/sources", headers=ALICE)

    assert response.status_code == 200
    assert response.json() == {
        "object": "list",
        "data": [
            {
                "object": "cloud.source",
                "provider": "jules",
                "source_id": "sources/github/acme/widgets",
                "display_name": "acme/widgets",
                "private": True,
                "default_branch": "trunk",
                "branches": ["trunk", "release"],
                "canonical_remote": "github.com/acme/widgets",
            },
            {
                "object": "cloud.source",
                "provider": "jules",
                "source_id": "sources/github/acme/unknown-branches",
                "display_name": "acme/unknown-branches",
                "private": False,
                "default_branch": None,
                "branches": [],
                "canonical_remote": "github.com/acme/unknown-branches",
            },
        ],
    }
    assert source_app.state.source_provider.calls == 1
    lowered = response.text.lower()
    for forbidden in ("api_key", "secret", "credential", "raw"):
        assert forbidden not in lowered


@pytest.mark.parametrize(
    ("failure", "status", "code"),
    [
        (CloudAuthenticationError("credential=do-not-leak"), 403, "cloud_auth_refused"),
        (CloudQuotaRefusal("raw secret body"), 429, "cloud_quota_refused"),
        (
            CloudProviderUnavailable("raw secret body"),
            503,
            "cloud_provider_unavailable",
        ),
        (CloudTransientError("raw secret body"), 503, "cloud_provider_unavailable"),
        (CloudProviderError("raw secret body"), 502, "cloud_provider_error"),
    ],
)
async def test_source_discovery_maps_failures_without_leaking_provider_details(
    source_app: FastAPI,
    source_client: httpx.AsyncClient,
    failure: Exception,
    status: int,
    code: str,
) -> None:
    source_app.state.source_provider.failure = failure

    response = await source_client.get("/v1/cloud/providers/jules/sources", headers=ALICE)

    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert "do-not-leak" not in response.text
    assert "raw secret body" not in response.text


async def test_source_discovery_serves_a_hoplite_project_as_its_bound_repository(
    source_client: httpx.AsyncClient,
) -> None:
    response = await source_client.get("/v1/cloud/providers/hoplite/sources", headers=ALICE)

    assert response.status_code == 200
    assert response.json() == {
        "object": "list",
        "data": [
            {
                "object": "cloud.source",
                "provider": "hoplite",
                "source_id": "sources/hoplite/proj_42/acme/widgets",
                "display_name": "acme/widgets",
                "private": True,
                "default_branch": "main",
                "branches": ["main"],
                "canonical_remote": "github.com/acme/widgets",
            }
        ],
    }


async def test_source_discovery_refuses_a_provider_the_api_does_not_name(
    source_client: httpx.AsyncClient,
) -> None:
    response = await source_client.get("/v1/cloud/providers/not-a-provider/sources", headers=ALICE)

    assert response.status_code == 404


def test_source_discovery_openapi_is_concrete_and_owner_authenticated(source_app: FastAPI) -> None:
    operation = source_app.openapi()["paths"]["/v1/cloud/providers/{provider_name}/sources"]["get"]

    assert operation["operationId"] == "list_cloud_sources"
    assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/CloudSourceListResponse"
    }
    for status in ("401", "403", "404", "412", "429", "502", "503"):
        assert operation["responses"][status]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/CloudWorkflowErrorResponse"
        }
    schemas = source_app.openapi()["components"]["schemas"]
    for name in (
        "CloudSourceResponse",
        "CloudSourceListResponse",
    ):
        assert schemas[name]["additionalProperties"] is False
