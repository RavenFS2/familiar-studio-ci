"""Wiring for a second cloud provider: registry, capability-driven create, admission."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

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
    build_cloud_registry,
    build_jules_registry,
)
from omnigent.cloud_execution.workflow_store import SqlAlchemyCloudWorkflowStore

PROJECT = "2" * 32
USER = "alice@example.com"
HOPLITE_SOURCE = "sources/hoplite/prj_1/acme/repo"


@dataclass
class _StubProvider:
    """A provider whose capabilities and recorded request the test inspects."""

    patch: bool = False
    pull_request: bool = True
    plan_approval: bool = False
    source_id: str = HOPLITE_SOURCE
    display_name: str = "acme/repo"
    requests: list[CreateCloudTask] = field(default_factory=list)

    @property
    def capabilities(self) -> CloudCapabilities:
        return CloudCapabilities(
            private_github=True,
            polling=True,
            streaming=False,
            cancel=False,
            patch=self.patch,
            branch=True,
            pull_request=self.pull_request,
            artifacts=False,
            logs=True,
            plan_approval=self.plan_approval,
        )

    async def list_sources(self) -> tuple[CloudSource, ...]:
        return (
            CloudSource(
                provider_id=self.source_id,
                display_name=self.display_name,
                private=None,
                default_branch="main",
                branches=("main",),
            ),
        )

    async def create_task(self, request: CreateCloudTask) -> CloudTask:
        self.requests.append(request)
        return CloudTask(provider_id="thr_1", state=CloudTaskState.QUEUED)

    async def get_task(self, provider_id: str) -> CloudTask:
        return CloudTask(provider_id=provider_id, state=CloudTaskState.RUNNING)

    async def list_events(self, provider_id: str) -> tuple[object, ...]:
        return ()

    async def send_message(self, provider_id: str, message: str) -> CloudTask:
        raise AssertionError("send_message is unsupported")

    async def approve_plan(self, provider_id: str) -> CloudTask:
        raise AssertionError("approve_plan is unsupported")

    async def cancel_task(self, provider_id: str) -> CloudTask:
        raise AssertionError("cancel is unsupported")


def _service(store: SqlAlchemyCloudWorkflowStore, provider: _StubProvider, name: str):
    registry = ProviderRegistry()
    registry.register(name, provider, secret_ref=f"env:{name.upper()}_API_KEY")
    return CloudWorkflowService(store=store, registry=registry, clock=lambda: 100)


async def _create(service: CloudWorkflowService, name: str, *, prompt: str = "Fix it"):
    return await service.create(
        project_id=PROJECT,
        user_id=USER,
        provider_name=name,
        source_id=HOPLITE_SOURCE,
        starting_branch="main",
        base_sha=None,
        prompt=prompt,
        title=None,
    )


def test_build_cloud_registry_configures_only_the_providers_with_a_secret() -> None:
    registry = build_cloud_registry(
        {"jules": "env:JULES", "hoplite": "env:HOPLITE"},
        resolver=lambda ref: f"secret-for-{ref}",
    )
    assert registry.status("jules")["configured"] is True
    assert registry.status("hoplite")["configured"] is True

    only_hoplite = build_cloud_registry(
        {"jules": None, "hoplite": "env:HOPLITE"},
        resolver=lambda ref: f"secret-for-{ref}",
    )
    assert only_hoplite.status("jules")["configured"] is False
    assert only_hoplite.status("hoplite")["configured"] is True


def test_build_cloud_registry_pins_the_hoplite_model_when_given() -> None:
    registry = build_cloud_registry(
        {"hoplite": "env:HOPLITE"},
        resolver=lambda ref: "hop_secret",
        hoplite_model="gpt-6-astra",
    )
    provider = registry.provider("hoplite")
    assert provider.model == "gpt-6-astra"
    assert provider.capabilities.pull_request is True


def test_build_jules_registry_still_works() -> None:
    registry = build_jules_registry("env:JULES", resolver=lambda ref: "jules_secret")
    assert registry.status("jules")["configured"] is True
    assert registry.status("hoplite")["configured"] is False


async def test_create_asks_a_pr_provider_for_a_pull_request_without_plan_approval(
    db_uri: str,
) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    provider = _StubProvider()
    created = await _create(_service(store, provider, "hoplite"), "hoplite")

    assert created.state is CloudWorkflowState.QUEUED
    assert provider.requests[0].output_mode == "pull_request"
    assert provider.requests[0].require_plan_approval is False


async def test_create_still_asks_a_patch_provider_for_a_patch_and_plan_approval(
    db_uri: str,
) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    provider = _StubProvider(patch=True, pull_request=False, plan_approval=True)
    await _create(_service(store, provider, "jules"), "jules")

    assert provider.requests[0].output_mode == "patch"
    assert provider.requests[0].require_plan_approval is True


async def test_create_refuses_a_provider_that_delivers_neither_patch_nor_pr(
    db_uri: str,
) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    provider = _StubProvider(patch=False, pull_request=False)
    with pytest.raises(CloudWorkflowError) as exc:
        await _create(_service(store, provider, "hoplite"), "hoplite")
    assert exc.value.code == "cloud_provider_error"


async def test_hoplite_admission_allows_one_active_task_at_a_time(db_uri: str) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    service = _service(store, _StubProvider(), "hoplite")
    await _create(service, "hoplite")

    with pytest.raises(CloudWorkflowError, match="one active Hoplite task") as exc:
        await _create(service, "hoplite", prompt="Another")
    assert exc.value.code == "cloud_concurrency_limit"


async def test_hoplite_sources_expose_the_canonical_github_remote(db_uri: str) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    service = _service(store, _StubProvider(), "hoplite")
    sources = await service.list_sources(provider_name="hoplite")

    assert sources[0]["source_id"] == HOPLITE_SOURCE
    assert sources[0]["canonical_remote"] == "github.com/acme/repo"
    assert sources[0]["default_branch"] == "main"


@pytest.mark.parametrize(
    ("source_id", "display_name"),
    [
        ("sources/hoplite/", "acme/repo"),
        ("sources/hoplite/prj_1/extra", "acme/repo"),
        # The pre-multi-repo shape named a project without its repository.
        ("sources/hoplite/prj_1", "acme/repo"),
        (HOPLITE_SOURCE, "acme"),
        (HOPLITE_SOURCE, "acme/repo/deep"),
        ("sources/github/acme/repo", "acme/repo"),
    ],
)
async def test_hoplite_sources_reject_a_malformed_identity(
    db_uri: str, source_id: str, display_name: str
) -> None:
    store = SqlAlchemyCloudWorkflowStore(db_uri)
    provider = _StubProvider(source_id=source_id, display_name=display_name)
    service = _service(store, provider, "hoplite")

    with pytest.raises(CloudWorkflowError) as exc:
        await service.list_sources(provider_name="hoplite")
    assert exc.value.code == "cloud_provider_error"


def test_env_registry_reads_the_names_the_cli_used_to_spell_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The provider→env-var mapping lives with the providers, not in the CLI.

    It was a literal inside ``omnigent/cli.py``, which the hot-file ratchet
    rejects: adding a provider should edit the module that owns providers,
    not a 12k-line CLI. This pins the mapping that moved.
    """
    from omnigent.cloud_execution import workflow_service

    captured: dict[str, object] = {}

    def _capture(secret_refs: object, **kwargs: object) -> str:
        captured["secret_refs"] = secret_refs
        captured.update(kwargs)
        return "registry"

    monkeypatch.setattr(workflow_service, "build_cloud_registry", _capture)

    result = workflow_service.build_cloud_registry_from_env(
        {
            "OMNIGENT_JULES_API_KEY_REF": "env:JULES",
            "OMNIGENT_HOPLITE_API_KEY_REF": "env:HOPLITE",
            "OMNIGENT_HOPLITE_MODEL": "gpt-6-astra",
            "OMNIGENT_HOPLITE_REASONING_MODE": "deep",
            "OMNIGENT_HOPLITE_SPEED": "fast",
        }
    )

    assert result == "registry"
    assert captured["secret_refs"] == {"jules": "env:JULES", "hoplite": "env:HOPLITE"}
    assert captured["hoplite_model"] == "gpt-6-astra"
    assert captured["hoplite_reasoning_mode"] == "deep"
    assert captured["hoplite_speed"] == "fast"


def test_env_registry_leaves_an_unconfigured_provider_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An absent reference stays absent rather than becoming an empty string."""
    from omnigent.cloud_execution import workflow_service

    captured: dict[str, object] = {}

    def _capture(secret_refs: object, **kwargs: object) -> str:
        captured["secret_refs"] = secret_refs
        return "registry"

    monkeypatch.setattr(workflow_service, "build_cloud_registry", _capture)

    workflow_service.build_cloud_registry_from_env({})

    assert captured["secret_refs"] == {"jules": None, "hoplite": None}
