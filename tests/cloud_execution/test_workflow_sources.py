from __future__ import annotations

from dataclasses import dataclass

import pytest

from omnigent.cloud_execution.adapter import (
    CloudAuthenticationError,
    CloudProviderError,
    CloudProviderUnavailable,
    CloudQuotaRefusal,
    CloudTransientError,
)
from omnigent.cloud_execution.fake import FakeCloudCodingProvider
from omnigent.cloud_execution.models import CloudSource
from omnigent.cloud_execution.workflow_service import (
    CloudWorkflowError,
    CloudWorkflowService,
    ProviderRegistry,
)
from omnigent.cloud_execution.workflow_store import SqlAlchemyCloudWorkflowStore


@dataclass
class _SourceProvider(FakeCloudCodingProvider):
    result: object = ()
    failure: Exception | None = None
    calls: int = 0

    async def list_sources(self) -> tuple[CloudSource, ...]:
        self.calls += 1
        if self.failure is not None:
            raise self.failure
        return self.result  # type: ignore[return-value]


def _service(db_uri: str, provider: _SourceProvider) -> CloudWorkflowService:
    registry = ProviderRegistry()
    registry.register("jules", provider, secret_ref="env:JULES_API_KEY")
    return CloudWorkflowService(
        store=SqlAlchemyCloudWorkflowStore(db_uri), registry=registry, clock=lambda: 100
    )


async def test_list_sources_returns_safe_repository_identity_and_branch_metadata(
    db_uri: str,
) -> None:
    provider = _SourceProvider(
        result=(
            CloudSource(
                provider_id="sources/github/acme/widgets",
                display_name="acme/widgets",
                private=True,
                default_branch="trunk",
                branches=("trunk", "release"),
            ),
        )
    )

    sources = await _service(db_uri, provider).list_sources(provider_name="jules")

    assert provider.calls == 1
    assert sources == (
        {
            "source_id": "sources/github/acme/widgets",
            "display_name": "acme/widgets",
            "private": True,
            "default_branch": "trunk",
            "branches": ("trunk", "release"),
            "canonical_remote": "github.com/acme/widgets",
        },
    )


async def test_list_sources_marks_missing_branch_metadata_unavailable_without_assuming_main(
    db_uri: str,
) -> None:
    provider = _SourceProvider(
        result=(
            CloudSource(
                provider_id="sources/github/acme/widgets",
                display_name="acme/widgets",
                private=None,
            ),
        )
    )

    sources = await _service(db_uri, provider).list_sources(provider_name="jules")

    assert sources[0]["default_branch"] is None
    assert sources[0]["branches"] == ()
    assert "main" not in sources[0]["branches"]


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (CloudAuthenticationError("api_key=do-not-leak"), "cloud_auth_refused"),
        (CloudQuotaRefusal("secret quota body"), "cloud_quota_refused"),
        (CloudProviderUnavailable("secret unavailable body"), "cloud_provider_unavailable"),
        (CloudTransientError("secret transient body"), "cloud_provider_unavailable"),
        (CloudProviderError("secret malformed body"), "cloud_provider_error"),
    ],
)
async def test_list_sources_maps_provider_failures_to_stable_safe_errors(
    db_uri: str, failure: Exception, code: str
) -> None:
    service = _service(db_uri, _SourceProvider(failure=failure))

    with pytest.raises(CloudWorkflowError) as raised:
        await service.list_sources(provider_name="jules")

    assert raised.value.code == code
    assert "secret" not in str(raised.value).lower()
    assert "api_key" not in str(raised.value).lower()


@pytest.mark.parametrize(
    "result",
    [
        [{"provider_id": "raw-provider-body", "credential": "do-not-leak"}],
        (
            CloudSource(
                provider_id="sources/github/acme/widgets",
                display_name="not-a-canonical-repository",
            ),
        ),
    ],
)
async def test_list_sources_rejects_malformed_provider_results_safely(
    db_uri: str, result: object
) -> None:
    service = _service(db_uri, _SourceProvider(result=result))

    with pytest.raises(CloudWorkflowError) as raised:
        await service.list_sources(provider_name="jules")

    assert raised.value.code == "cloud_provider_error"
    assert str(raised.value) == "Provider returned malformed source metadata"
    assert "credential" not in str(raised.value)
