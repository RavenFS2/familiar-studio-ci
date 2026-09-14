from __future__ import annotations

from dataclasses import dataclass

import httpx
import pytest

from omnigent.cloud_execution.adapter import (
    CloudAuthenticationError,
    CloudProviderUnavailable,
    CloudTransientError,
)
from omnigent.cloud_execution.jules import JulesApiKey, JulesCloudCodingProvider
from omnigent.cloud_execution.models import (
    CloudCapabilities,
    CloudSource,
    CloudTask,
    CloudTaskState,
    CreateCloudTask,
)
from omnigent.cloud_execution.workflow_models import CloudWorkflowState
from omnigent.cloud_execution.workflow_service import (
    CloudWorkflowError,
    CloudWorkflowService,
    ProviderRegistry,
    build_jules_registry,
)
from omnigent.cloud_execution.workflow_store import SqlAlchemyCloudWorkflowStore


@dataclass
class _Provider:
    store: SqlAlchemyCloudWorkflowStore
    fail: Exception | None = None
    source_fail: Exception | None = None
    branches: tuple[str, ...] = ("main", "release")
    default_branch: str | None = "main"
    create_calls: int = 0

    @property
    def capabilities(self) -> CloudCapabilities:
        return CloudCapabilities(True, True, False, False, True, False, False, True, True)

    async def list_sources(self) -> tuple[CloudSource, ...]:
        if self.source_fail:
            raise self.source_fail
        return (
            CloudSource(
                provider_id="sources/github/acme/repo",
                display_name="acme/repo",
                private=True,
                default_branch=self.default_branch,
                branches=self.branches,
            ),
        )

    async def create_task(self, request: CreateCloudTask) -> CloudTask:
        self.create_calls += 1
        rows = self.store.list_tasks(project_id="2" * 32, user_id="alice@example.com")
        creating = [row for row in rows if row.state is CloudWorkflowState.CREATING]
        assert len(creating) == 1
        assert creating[0].create_attempted_at is not None
        if self.fail:
            raise self.fail
        return CloudTask(provider_id="provider-1", state=CloudTaskState.QUEUED)

    async def get_task(self, provider_id: str) -> CloudTask:
        return CloudTask(provider_id=provider_id, state=CloudTaskState.RUNNING)

    async def list_events(self, provider_id: str) -> tuple[object, ...]:
        return ()

    async def send_message(self, provider_id: str, message: str) -> CloudTask:
        return await self.get_task(provider_id)

    async def approve_plan(self, provider_id: str) -> CloudTask:
        return await self.get_task(provider_id)

    async def cancel_task(self, provider_id: str) -> CloudTask:
        raise AssertionError("cancel is unsupported")


def _service(db_uri: str, provider: _Provider) -> CloudWorkflowService:
    registry = ProviderRegistry()
    registry.register("jules", provider, secret_ref="env:JULES_API_KEY")
    return CloudWorkflowService(store=provider.store, registry=registry, clock=lambda: 100)


async def test_create_records_intent_before_provider_post_and_enforces_cap(db_uri: str) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    service = _service(db_uri, _Provider(store))

    created = await service.create(
        project_id="2" * 32,
        user_id="alice@example.com",
        provider_name="jules",
        source_id="sources/github/acme/repo",
        starting_branch="main",
        base_sha="a" * 40,
        prompt="Fix it",
        title=None,
    )

    assert created.state is CloudWorkflowState.QUEUED
    with pytest.raises(CloudWorkflowError, match="one active Jules task") as exc:
        await service.create(
            project_id="2" * 32,
            user_id="alice@example.com",
            provider_name="jules",
            source_id="sources/github/acme/repo",
            starting_branch="main",
            base_sha=None,
            prompt="Try another",
            title=None,
        )
    assert exc.value.code == "cloud_concurrency_limit"


async def test_create_rejects_unknown_branch_before_recording_intent(db_uri: str) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    service = _service(db_uri, _Provider(store))

    with pytest.raises(CloudWorkflowError) as exc:
        await service.create(
            project_id="2" * 32,
            user_id="alice@example.com",
            provider_name="jules",
            source_id="sources/github/acme/repo",
            starting_branch="missing",
            base_sha=None,
            prompt="Fix it",
            title=None,
        )
    assert exc.value.code == "cloud_branch_not_found"
    assert store.list_tasks(project_id="2" * 32, user_id="alice@example.com") == []


@pytest.mark.parametrize(
    ("branches", "default_branch", "requested", "allowed"),
    [
        ((), None, "main", False),
        ((), "main", "release", False),
        ((), "main", "main", True),
    ],
)
async def test_create_fails_closed_when_source_branch_metadata_is_empty(
    db_uri: str,
    branches: tuple[str, ...],
    default_branch: str | None,
    requested: str,
    allowed: bool,
) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    service = _service(db_uri, _Provider(store, branches=branches, default_branch=default_branch))

    if allowed:
        task = await service.create(
            project_id="2" * 32,
            user_id="alice@example.com",
            provider_name="jules",
            source_id="sources/github/acme/repo",
            starting_branch=requested,
            base_sha=None,
            prompt="Fix it",
            title=None,
        )
        assert task.state is CloudWorkflowState.QUEUED
    else:
        with pytest.raises(CloudWorkflowError) as exc:
            await service.create(
                project_id="2" * 32,
                user_id="alice@example.com",
                provider_name="jules",
                source_id="sources/github/acme/repo",
                starting_branch=requested,
                base_sha=None,
                prompt="Fix it",
                title=None,
            )
        assert exc.value.code == "cloud_branch_not_found"
        assert store.list_tasks(project_id="2" * 32, user_id="alice@example.com") == []


async def test_unmapped_create_exception_retains_slot_as_ambiguous(db_uri: str) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    service = _service(db_uri, _Provider(store, fail=RuntimeError("provider internals")))

    with pytest.raises(CloudWorkflowError) as exc:
        await service.create(
            project_id="2" * 32,
            user_id="alice@example.com",
            provider_name="jules",
            source_id="sources/github/acme/repo",
            starting_branch="main",
            base_sha=None,
            prompt="Fix it",
            title=None,
        )
    assert exc.value.code == "cloud_create_ambiguous"
    row = store.list_tasks(project_id="2" * 32, user_id="alice@example.com")[0]
    assert row.state is CloudWorkflowState.CREATE_AMBIGUOUS

    with pytest.raises(CloudWorkflowError) as blocked:
        await _service(db_uri, _Provider(store)).create(
            project_id="2" * 32,
            user_id="alice@example.com",
            provider_name="jules",
            source_id="sources/github/acme/repo",
            starting_branch="main",
            base_sha=None,
            prompt="Try safely again",
            title=None,
        )
    assert blocked.value.code == "cloud_concurrency_limit"


@pytest.mark.parametrize(
    ("failure", "code", "state"),
    [
        (
            CloudTransientError("secret provider body"),
            "cloud_create_ambiguous",
            CloudWorkflowState.CREATE_AMBIGUOUS,
        ),
        (
            CloudAuthenticationError("secret provider body"),
            "cloud_auth_refused",
            CloudWorkflowState.FAILED,
        ),
        (
            CloudProviderUnavailable("connection lost after dispatch"),
            "cloud_create_ambiguous",
            CloudWorkflowState.CREATE_AMBIGUOUS,
        ),
    ],
)
async def test_create_failures_are_safe_terminal_and_never_retried(
    db_uri: str, failure: Exception, code: str, state: CloudWorkflowState
) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    provider = _Provider(store, fail=failure)
    service = _service(db_uri, provider)

    with pytest.raises(CloudWorkflowError) as exc:
        await service.create(
            project_id="2" * 32,
            user_id="alice@example.com",
            provider_name="jules",
            source_id="sources/github/acme/repo",
            starting_branch="main",
            base_sha=None,
            prompt="Fix it",
            title=None,
        )
    row = store.list_tasks(project_id="2" * 32, user_id="alice@example.com")[0]
    assert exc.value.code == code
    assert "secret provider body" not in str(exc.value)
    assert exc.value.__cause__ is None
    assert row.state is state


async def test_post_dispatch_unavailable_is_ambiguous_once_and_blocks_replacement(
    db_uri: str,
) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    provider = _Provider(store, fail=CloudProviderUnavailable("connection lost"))
    service = _service(db_uri, provider)

    with pytest.raises(CloudWorkflowError) as caught:
        await service.create(
            project_id="2" * 32,
            user_id="alice@example.com",
            provider_name="jules",
            source_id="sources/github/acme/repo",
            starting_branch="main",
            base_sha=None,
            prompt="Fix it",
            title=None,
        )
    with pytest.raises(CloudWorkflowError) as blocked:
        await service.create(
            project_id="2" * 32,
            user_id="alice@example.com",
            provider_name="jules",
            source_id="sources/github/acme/repo",
            starting_branch="main",
            base_sha=None,
            prompt="Must not duplicate",
            title=None,
        )

    row = store.list_tasks(project_id="2" * 32, user_id="alice@example.com")[0]
    assert caught.value.code == "cloud_create_ambiguous"
    assert row.state is CloudWorkflowState.CREATE_AMBIGUOUS
    assert blocked.value.code == "cloud_concurrency_limit"
    assert provider.create_calls == 1


async def test_jules_create_http_5xx_persists_ambiguous_once_without_redispatch(
    db_uri: str,
) -> None:
    requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "sources": [
                        {
                            "name": "sources/github/acme/repo",
                            "githubRepo": {"defaultBranch": "main"},
                        }
                    ]
                },
            )
        return httpx.Response(503, json={"error": {"message": "unsafe provider body"}})

    store = SqlAlchemyCloudWorkflowStore(db_uri)
    provider = JulesCloudCodingProvider(
        api_key=JulesApiKey("test-only-key"),
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        base_url="https://mock.invalid/v1alpha",
    )
    registry = ProviderRegistry()
    registry.register("jules", provider, secret_ref="test:opaque")
    service = CloudWorkflowService(store=store, registry=registry, clock=lambda: 100)

    with pytest.raises(CloudWorkflowError) as caught:
        await service.create(
            project_id="2" * 32,
            user_id="alice@example.com",
            provider_name="jules",
            source_id="sources/github/acme/repo",
            starting_branch="main",
            base_sha=None,
            prompt="Fix it",
            title=None,
        )

    rows = store.list_tasks(project_id="2" * 32, user_id="alice@example.com")
    assert caught.value.code == "cloud_create_ambiguous"
    assert caught.value.__cause__ is None
    assert len(rows) == 1
    assert rows[0].state is CloudWorkflowState.CREATE_AMBIGUOUS
    assert rows[0].safe_error_code == "cloud_create_ambiguous"
    assert rows[0].provider_task_id is None
    assert requests == [
        ("GET", "/v1alpha/sources"),
        ("POST", "/v1alpha/sessions"),
    ]
    await provider.aclose()


def test_registry_accepts_a_provider_whose_credential_lives_outside_this_process(
    db_uri: str,
) -> None:
    """A CLI-backed provider authenticates with its own stored session.

    There is no reference for us to record, and requiring one would only
    produce a decorative string, so registration must succeed without it.
    """
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    registry = ProviderRegistry()

    registry.register("codex-cloud", _Provider(store))

    assert registry.status("codex-cloud") == {
        "provider": "codex-cloud",
        "configured": True,
        "status": "ready",
    }


def test_registry_rejects_a_blank_secret_reference(db_uri: str) -> None:
    """Absent is a decision; empty is a mistake, and must not pass silently."""
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    registry = ProviderRegistry()

    with pytest.raises(ValueError):
        registry.register("jules", _Provider(store), secret_ref="   ")


def test_registry_status_never_exposes_secret_reference_or_value(db_uri: str) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    registry = ProviderRegistry()
    registry.register("jules", _Provider(store), secret_ref="env:SECRET_VALUE")

    status = registry.status("jules")

    assert status == {"provider": "jules", "configured": True, "status": "ready"}
    assert "SECRET" not in repr(status)


async def test_source_discovery_auth_failure_is_stable_safe_and_creates_no_intent(
    db_uri: str,
) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    service = _service(
        db_uri,
        _Provider(store, source_fail=CloudAuthenticationError("secret provider body")),
    )

    with pytest.raises(CloudWorkflowError) as exc:
        await service.create(
            project_id="2" * 32,
            user_id="alice@example.com",
            provider_name="jules",
            source_id="sources/github/acme/repo",
            starting_branch="main",
            base_sha=None,
            prompt="Fix it",
            title=None,
        )
    assert exc.value.code == "cloud_auth_refused"
    assert "secret provider body" not in str(exc.value)
    assert exc.value.__cause__ is None
    assert store.list_tasks(project_id="2" * 32, user_id="alice@example.com") == []


def test_jules_registry_resolves_only_configured_opaque_reference() -> None:
    resolved: list[str] = []

    def resolver(ref: str) -> str:
        resolved.append(ref)
        return "jules-secret-never-expose"

    registry = build_jules_registry(
        "env:JULES_API_KEY", resolver=resolver, provider_factory=lambda key: key
    )

    assert resolved == ["env:JULES_API_KEY"]
    assert registry.status("jules") == {
        "provider": "jules",
        "configured": True,
        "status": "ready",
    }
    assert "jules-secret-never-expose" not in repr(registry.__dict__)


def test_jules_registry_does_not_resolve_when_reference_is_absent() -> None:
    registry = build_jules_registry(None, resolver=lambda _: pytest.fail("must not resolve"))
    assert registry.status("jules")["configured"] is False
