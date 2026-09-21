"""Server-owned cloud provider registry and durable create lifecycle."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from typing import Any, TypedDict

from omnigent.cloud_execution.adapter import (
    CloudAuthenticationError,
    CloudCodingProvider,
    CloudConflictError,
    CloudNotFoundError,
    CloudProviderError,
    CloudProviderUnavailable,
    CloudQuotaRefusal,
    CloudTransientError,
)
from omnigent.cloud_execution.models import CloudSource, CreateCloudTask
from omnigent.cloud_execution.workflow_models import (
    SLOTTED_CLOUD_PROVIDERS,
    CloudWorkflowState,
    CloudWorkflowTask,
    cloud_provider_display_name,
)
from omnigent.cloud_execution.workflow_store import (
    CloudWorkflowConcurrencyLimit,
    SqlAlchemyCloudWorkflowStore,
)


class CloudWorkflowError(Exception):
    """Stable safe workflow error suitable for API responses."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class CloudWorkflowSource(TypedDict):
    """Provider source metadata normalized at the server boundary."""

    source_id: str
    display_name: str
    private: bool | None
    default_branch: str | None
    branches: tuple[str, ...]
    canonical_remote: str


class ProviderRegistry:
    """Process-owned provider instances; secret references never leave this boundary."""

    def __init__(self) -> None:
        self._providers: dict[str, CloudCodingProvider] = {}
        self._secret_refs: dict[str, str | None] = {}

    def register(
        self, name: str, provider: CloudCodingProvider, *, secret_ref: str | None = None
    ) -> None:
        """Register a provider instance under *name*.

        ``secret_ref`` is the opaque reference the provider's credential was
        built from. It is kept so a diagnostic can later say where a credential
        came from without this process ever holding the credential itself.

        It is ``None`` for a provider whose credential lives outside this
        process altogether: a CLI-backed provider authenticates with its own
        stored session, so there is no reference for us to record, and
        demanding one would only invite a fake. A blank string stays an error
        -- absent is a decision, empty is a mistake.
        """
        if not name.strip():
            raise ValueError("provider name must not be blank")
        if secret_ref is not None and not secret_ref.strip():
            raise ValueError("secret reference must not be blank when one is given")
        self._providers[name] = provider
        self._secret_refs[name] = secret_ref

    def provider(self, name: str) -> CloudCodingProvider:
        try:
            return self._providers[name]
        except KeyError:
            raise CloudWorkflowError(
                "cloud_provider_not_configured", "Provider is not configured"
            ) from None

    def status(self, name: str) -> dict[str, object]:
        configured = name in self._providers
        return {
            "provider": name,
            "configured": configured,
            "status": "ready" if configured else "not_configured",
        }

    async def aclose(self) -> None:
        for provider in self._providers.values():
            close = getattr(provider, "aclose", None)
            if close is not None:
                await close()


class CloudWorkflowService:
    """Admission and create orchestration around the durable store."""

    def __init__(
        self,
        *,
        store: SqlAlchemyCloudWorkflowStore,
        registry: ProviderRegistry,
        clock: Callable[[], int],
    ) -> None:
        self.store = store
        self.registry = registry
        self._clock = clock

    async def list_sources(self, *, provider_name: str) -> tuple[CloudWorkflowSource, ...]:
        """Discover bounded provider sources and expose only normalized metadata."""
        provider = self.registry.provider(provider_name)
        try:
            sources = await provider.list_sources()
        except CloudAuthenticationError:
            raise CloudWorkflowError(
                "cloud_auth_refused", "Provider authentication or access was refused"
            ) from None
        except CloudQuotaRefusal:
            raise CloudWorkflowError(
                "cloud_quota_refused", "Provider quota refused source discovery"
            ) from None
        except (CloudTransientError, CloudProviderUnavailable):
            raise CloudWorkflowError(
                "cloud_provider_unavailable", "Provider is unavailable"
            ) from None
        except CloudProviderError:
            raise CloudWorkflowError(
                "cloud_provider_error", "Provider source discovery failed"
            ) from None

        try:
            if not isinstance(sources, tuple):
                raise ValueError("source collection must be a tuple")
            return tuple(
                self._source_metadata(source, provider_name=provider_name) for source in sources
            )
        except (TypeError, ValueError, AttributeError):
            raise CloudWorkflowError(
                "cloud_provider_error", "Provider returned malformed source metadata"
            ) from None

    @staticmethod
    def _source_metadata(source: CloudSource, *, provider_name: str) -> CloudWorkflowSource:
        if not isinstance(source, CloudSource):
            raise TypeError("source must be normalized")
        parts = source.provider_id.split("/")
        if provider_name == "hoplite":
            # A Hoplite source is one repository of one project: the id names
            # the project the thread belongs to and the repository it runs
            # against, which the provider also reports as the display name.
            if len(parts) != 5 or parts[:2] != ["sources", "hoplite"] or not all(parts[2:]):
                raise ValueError("source repository identity is unavailable")
            owner, name = parts[3:]
            if source.display_name != f"{owner}/{name}":
                raise ValueError("source repository identity is malformed")
        else:
            if len(parts) != 4 or parts[:2] != ["sources", "github"]:
                raise ValueError("source repository identity is unavailable")
            owner, name = parts[2:]
            if not owner or not name or source.display_name != f"{owner}/{name}":
                raise ValueError("source repository identity is malformed")
        if source.private is not None and not isinstance(source.private, bool):
            raise ValueError("source privacy is malformed")
        return {
            "source_id": source.provider_id,
            "display_name": source.display_name,
            "private": source.private,
            "default_branch": source.default_branch,
            "branches": source.branches,
            "canonical_remote": f"github.com/{owner}/{name}",
        }

    async def create(
        self,
        *,
        project_id: str,
        user_id: str | None,
        provider_name: str,
        source_id: str,
        starting_branch: str,
        base_sha: str | None,
        prompt: str,
        title: str | None,
        output_mode: str | None = None,
    ) -> CloudWorkflowTask:
        provider = self.registry.provider(provider_name)
        try:
            sources = await provider.list_sources()
        except CloudAuthenticationError:
            raise CloudWorkflowError(
                "cloud_auth_refused", "Provider authentication or access was refused"
            ) from None
        except CloudQuotaRefusal:
            raise CloudWorkflowError(
                "cloud_quota_refused", "Provider quota refused source discovery"
            ) from None
        except (CloudTransientError, CloudProviderUnavailable):
            raise CloudWorkflowError(
                "cloud_provider_unavailable", "Provider is unavailable"
            ) from None
        except CloudProviderError:
            raise CloudWorkflowError(
                "cloud_provider_error", "Provider source discovery failed"
            ) from None
        source = next((item for item in sources if item.provider_id == source_id), None)
        if source is None:
            raise CloudWorkflowError("cloud_source_not_found", "Cloud source not found")
        advertised_branches = source.branches or (
            (source.default_branch,) if source.default_branch is not None else ()
        )
        if starting_branch not in advertised_branches:
            raise CloudWorkflowError("cloud_branch_not_found", "Starting branch not found")
        capabilities = provider.capabilities
        if capabilities.patch:
            effective_output_mode = "patch"
        elif capabilities.pull_request:
            effective_output_mode = "pull_request"
        else:
            raise CloudWorkflowError(
                "cloud_provider_error", "Provider delivers neither a patch nor a pull request"
            )
        if output_mode is not None and output_mode != effective_output_mode:
            raise CloudWorkflowError(
                "cloud_output_mode_unsupported",
                f"{cloud_provider_display_name(provider_name)} delivers "
                f"{effective_output_mode.replace('_', ' ')}, not "
                f"{output_mode.replace('_', ' ')}",
            )
        display_name = cloud_provider_display_name(provider_name)
        if (
            provider_name in SLOTTED_CLOUD_PROVIDERS
            and self.store.count_nonterminal(provider=provider_name) >= 1
        ):
            raise CloudWorkflowError(
                "cloud_concurrency_limit",
                f"Studio allows one active {display_name} task at a time",
            )

        now = self._clock()
        try:
            task = self.store.create_intent(
                task_id=uuid.uuid4().hex,
                project_id=project_id,
                user_id=user_id,
                provider=provider_name,
                source_id=source_id,
                starting_branch=starting_branch,
                base_sha=base_sha,
                prompt=prompt,
                title=title,
                now=now,
            )
        except CloudWorkflowConcurrencyLimit:
            raise CloudWorkflowError(
                "cloud_concurrency_limit",
                f"Studio allows one active {display_name} task at a time",
            ) from None
        self.store.mark_create_attempted(task.id, now=now)
        try:
            created = await provider.create_task(
                CreateCloudTask(
                    prompt=prompt,
                    provider_source_id=source_id,
                    starting_branch=starting_branch,
                    title=title,
                    require_plan_approval=capabilities.plan_approval,
                    output_mode=effective_output_mode,
                )
            )
            return self.store.attach_provider_task(
                task.id,
                provider_task_id=created.provider_id,
                web_url=created.web_url,
                now=now,
            )
        except CloudTransientError:
            self.store.fail_create(
                task.id,
                state=CloudWorkflowState.CREATE_AMBIGUOUS,
                error_code="cloud_create_ambiguous",
                safe_error="Provider creation outcome is unknown",
                now=now,
            )
            raise CloudWorkflowError(
                "cloud_create_ambiguous", "Provider creation outcome is unknown"
            ) from None
        except CloudAuthenticationError:
            self.store.fail_create(
                task.id,
                state=CloudWorkflowState.FAILED,
                error_code="cloud_auth_refused",
                safe_error="Provider authentication or access was refused",
                now=now,
            )
            raise CloudWorkflowError(
                "cloud_auth_refused", "Provider authentication or access was refused"
            ) from None
        except CloudQuotaRefusal:
            self.store.fail_create(
                task.id,
                state=CloudWorkflowState.FAILED,
                error_code="cloud_quota_refused",
                safe_error="Provider quota refused the task",
                now=now,
            )
            raise CloudWorkflowError(
                "cloud_quota_refused", "Provider quota refused the task"
            ) from None
        except CloudProviderUnavailable:
            self.store.fail_create(
                task.id,
                state=CloudWorkflowState.CREATE_AMBIGUOUS,
                error_code="cloud_create_ambiguous",
                safe_error="Provider creation outcome is unknown",
                now=now,
            )
            raise CloudWorkflowError(
                "cloud_create_ambiguous", "Provider creation outcome is unknown"
            ) from None
        except CloudNotFoundError:
            self.store.fail_create(
                task.id,
                state=CloudWorkflowState.FAILED,
                error_code="cloud_source_not_found",
                safe_error="Provider source or starting branch was not found",
                now=now,
            )
            raise CloudWorkflowError(
                "cloud_source_not_found", "Provider source or starting branch was not found"
            ) from None
        except CloudConflictError:
            self.store.fail_create(
                task.id,
                state=CloudWorkflowState.FAILED,
                error_code="cloud_provider_error",
                safe_error="Provider rejected task creation due to a conflict",
                now=now,
            )
            raise CloudWorkflowError(
                "cloud_provider_error", "Provider rejected task creation"
            ) from None
        except CloudProviderError:
            self.store.fail_create(
                task.id,
                state=CloudWorkflowState.FAILED,
                error_code="cloud_provider_error",
                safe_error="Provider rejected task creation",
                now=now,
            )
            raise CloudWorkflowError(
                "cloud_provider_error", "Provider rejected task creation"
            ) from None
        except Exception:  # noqa: BLE001 - unknown post-dispatch failures are ambiguous
            self.store.fail_create(
                task.id,
                state=CloudWorkflowState.CREATE_AMBIGUOUS,
                error_code="cloud_create_ambiguous",
                safe_error="Provider creation outcome is unknown",
                now=now,
            )
            raise CloudWorkflowError(
                "cloud_create_ambiguous", "Provider creation outcome is unknown"
            ) from None


def build_cloud_registry_from_env(
    env: Mapping[str, str] | None = None,
) -> ProviderRegistry:
    """Build the registry every cloud provider's environment describes.

    The names and their env vars live here rather than at the CLI call site:
    a provider is added by editing the module that owns providers, not the
    12k-line CLI, and the hot-file ratchet keeps it that way.

    :param env: Environment to read, defaulting to the process environment.
    :returns: The configured :class:`ProviderRegistry`. A provider whose
        reference is unset is simply absent, which the status endpoint
        reports as ``not_configured``.
    """
    import os

    source = os.environ if env is None else env
    return build_cloud_registry(
        {
            "jules": source.get("OMNIGENT_JULES_API_KEY_REF"),
            "hoplite": source.get("OMNIGENT_HOPLITE_API_KEY_REF"),
        },
        hoplite_model=source.get("OMNIGENT_HOPLITE_MODEL"),
        hoplite_reasoning_mode=source.get("OMNIGENT_HOPLITE_REASONING_MODE"),
        hoplite_speed=source.get("OMNIGENT_HOPLITE_SPEED"),
    )


def build_cloud_registry(
    secret_refs: Mapping[str, str | None],
    *,
    resolver: Callable[[str], str] | None = None,
    provider_factories: Mapping[str, Callable[[str], Any]] | None = None,
    hoplite_model: str | None = None,
    hoplite_reasoning_mode: str | None = None,
    hoplite_speed: str | None = None,
) -> ProviderRegistry:
    """Register every configured cloud provider from its secret reference.

    Plaintext exists only for the duration of adapter construction: the
    registry keeps the opaque reference, never the credential.

    :param secret_refs: ``{provider name: secret reference or None}``. A
        provider with no reference is simply not configured, which the status
        endpoint reports as ``not_configured`` rather than an error.
    :param resolver: Turns a reference into plaintext; defaults to the
        onboarding secret resolver.
    :param provider_factories: Overrides the adapter constructed for a
        provider, for tests.
    :param hoplite_model: Pins the model every Hoplite thread runs. ``None``
        leaves the choice to the Hoplite project's own default.
    """
    registry = ProviderRegistry()
    if resolver is None:
        from omnigent.onboarding.provider_config import resolve_secret

        resolver = resolve_secret
    factories = dict(provider_factories or {})
    for name, secret_ref in secret_refs.items():
        if secret_ref is None or not secret_ref.strip():
            continue
        factory = factories.get(name)
        if factory is None:
            factory = _default_cloud_factory(
                name,
                hoplite_model=hoplite_model,
                hoplite_reasoning_mode=hoplite_reasoning_mode,
                hoplite_speed=hoplite_speed,
            )
        registry.register(name, factory(resolver(secret_ref)), secret_ref=secret_ref)
    return registry


def _default_cloud_factory(
    name: str,
    *,
    hoplite_model: str | None,
    hoplite_reasoning_mode: str | None,
    hoplite_speed: str | None,
) -> Callable[[str], Any]:
    if name == "jules":
        from omnigent.cloud_execution.jules import JulesApiKey, JulesCloudCodingProvider

        def _jules(plaintext: str) -> Any:
            return JulesCloudCodingProvider(api_key=JulesApiKey(plaintext))

        return _jules
    if name == "hoplite":
        from omnigent.cloud_execution.hoplite import (
            HopliteApiKey,
            HopliteCloudCodingProvider,
        )

        def _hoplite(plaintext: str) -> Any:
            return HopliteCloudCodingProvider(
                api_key=HopliteApiKey(plaintext),
                model=hoplite_model,
                reasoning_mode=hoplite_reasoning_mode,
                speed=hoplite_speed,
            )

        return _hoplite
    raise ValueError(f"unknown cloud provider {name!r}")


def build_jules_registry(
    secret_ref: str | None,
    *,
    resolver: Callable[[str], str] | None = None,
    provider_factory: Callable[[Any], Any] | None = None,
) -> ProviderRegistry:
    """Build a Jules-only registry (the original single-provider entry point)."""
    factories = None
    if provider_factory is not None:
        from omnigent.cloud_execution.jules import JulesApiKey

        def _wrapped(plaintext: str) -> Any:
            return provider_factory(JulesApiKey(plaintext))

        factories = {"jules": _wrapped}
    return build_cloud_registry(
        {"jules": secret_ref},
        resolver=resolver,
        provider_factories=factories,
    )
