"""agy must not be attributed to a provider its launch path refuses.

``_KEY_AUTH_FAMILY`` files antigravity under the OpenAI family, so provider
resolution handed it whichever credential served that family — a codex
subscription, or merely an ambient ``OPENROUTER_API_KEY``. The apply half of
the same resolver *raises* for exactly that case:
``configure_agent_harness_with_provider`` refuses antigravity because it
"authenticates Gemini-natively (API key or Vertex AI) and does not support
generic providers or gateway routing". A readout naming a route the launch
would reject is worse than one naming nothing: it sends the operator to fix a
provider that was never used. A real user asked why an OpenRouter key had
anything to do with their Google subscription, and the answer was that it did
not.

Two behaviours are pinned. The guard keeps antigravity out of generic provider
resolution. The fallback then reports the sign-in agy actually performs — but
only for the spellings that launch the CLI, since the in-process Gemini SDK
harness cannot use a browser session.
"""

from __future__ import annotations

import pytest

from omnigent.model_catalog import (
    _NO_GENERIC_PROVIDER_HARNESSES,
    _OWN_CLI_LOGIN_SPELLINGS,
    _PROVIDER_RESOLUTION_HARNESS,
    NONE_KIND,
    SUBSCRIPTION_KIND,
    resolve_model_provider,
)

#: The spelling polly's ``agy`` worker actually carries, plus its siblings.
_NATIVE_AGY = ("antigravity-native", "native-antigravity", "agy-native", "native-agy")

#: In-process SDK harnesses: no CLI is launched, so no CLI login applies.
_SDK_HARNESSES = ("agy", "antigravity", "codex", "pi", "qwen")


class _Executor:
    """An executor with every credential field empty."""

    auth = None
    model = None
    profile = None
    config: dict[str, object] = {}


class _Spec:
    """A spec that configures nothing.

    The point is that a signed-in operator has no provider config, so anything
    carried here would weaken the test. It still needs the executor attributes
    the legacy-auth step reads: an AttributeError there is swallowed by the
    catch-all wrapper into the same "none" this file asserts against, so a
    barer stub would pass for the wrong reason.
    """

    executor = _Executor()


@pytest.mark.parametrize("harness", _NATIVE_AGY)
def test_native_agy_falls_back_to_its_browser_sign_in(harness: str) -> None:
    """With nothing configured, the readout names the sign-in agy performs.

    :param harness: The harness spelling under test.
    """
    resolved = resolve_model_provider(_Spec(), harness)
    assert resolved.kind == SUBSCRIPTION_KIND
    assert resolved.cli == "agy"
    assert "sign-in" in (resolved.detail or "")


@pytest.mark.parametrize("harness", ["agy", "antigravity", *_NATIVE_AGY])
def test_antigravity_never_consults_generic_provider_resolution(
    harness: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard: agy must not be handed a provider the launch path rejects.

    Any call at all is the failure — a returned entry would be reported as
    agy's route even though applying it raises.

    :param harness: The harness spelling under test.
    :param monkeypatch: Pytest fixture used to trip the forbidden call.
    """
    import omnigent.runtime.workflow as workflow

    def _forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("generic provider resolution ran for antigravity")

    monkeypatch.setattr(workflow, "_resolve_provider_for_build", _forbidden)
    assert resolve_model_provider(_Spec(), harness).kind in (SUBSCRIPTION_KIND, NONE_KIND)


def test_other_harnesses_still_consult_provider_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard is narrow: codex keeps its provider path.

    :param monkeypatch: Pytest fixture used to observe the call.
    """
    import omnigent.runtime.workflow as workflow

    seen: list[str] = []

    def _record(*args: object, **kwargs: object) -> None:
        seen.append(str(kwargs.get("harness_type")))
        return

    monkeypatch.setattr(workflow, "_resolve_provider_for_build", _record)
    resolve_model_provider(_Spec(), "codex")
    assert seen == ["codex"]


@pytest.mark.parametrize("harness", _SDK_HARNESSES)
def test_in_process_harnesses_never_get_the_cli_fallback(harness: str) -> None:
    """An SDK harness launches no CLI, so no CLI login can stand in for a key.

    Claiming one would be the same lie pointing the other way: the operator
    would be told they are ready when the spawned child has no credential.

    Asserts the absence of the fallback rather than a bare "none": whether
    these resolve at all depends on ambient credentials in the environment,
    and a machine that happens to export one would make a "none" assertion
    fail for a reason this change has nothing to do with.

    :param harness: The harness spelling under test.
    """
    resolved = resolve_model_provider(_Spec(), harness)
    assert resolved.cli != "agy"
    assert "sign-in" not in (resolved.detail or "")


def test_fallback_table_is_keyed_by_spelling() -> None:
    """Keys are user-facing spellings, not canonical harness types.

    A harness type here would silently never match, making the fallback dead
    code that still reads as a fix.
    """
    unknown = set(_OWN_CLI_LOGIN_SPELLINGS) - set(_PROVIDER_RESOLUTION_HARNESS)
    assert unknown == set(), f"not harness spellings: {sorted(unknown)}"


def test_guard_table_is_keyed_by_harness_type() -> None:
    """The guard, by contrast, is keyed by type — it gates the type-level call."""
    unknown = _NO_GENERIC_PROVIDER_HARNESSES - set(_PROVIDER_RESOLUTION_HARNESS.values())
    assert unknown == set(), f"not harness types: {sorted(unknown)}"


def test_every_fallback_spelling_resolves_to_the_guarded_harness() -> None:
    """The fallback may only answer for harnesses the guard actually protects.

    If a spelling outside the guard reached the fallback, it would be
    short-circuiting a provider path that works — hiding real configuration.
    """
    for spelling in _OWN_CLI_LOGIN_SPELLINGS:
        assert _PROVIDER_RESOLUTION_HARNESS[spelling] in _NO_GENERIC_PROVIDER_HARNESSES


def test_the_browser_sign_in_claim_comes_from_the_install_spec() -> None:
    """The claim is the product's own, not invented in this module.

    Without this tie the fallback's hint is just a sentence in a comment, free
    to drift from what the CLI actually asks of the operator.
    """
    from omnigent.onboarding.harness_install import GEMINI_FAMILY, harness_install_spec

    spec = harness_install_spec(GEMINI_FAMILY)
    assert spec is not None
    assert spec.login_args == ()
    assert "browser sign-in" in (spec.auth_hint or "")
