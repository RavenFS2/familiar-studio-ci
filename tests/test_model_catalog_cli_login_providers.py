"""Provider resolution for harnesses that own their own CLI login.

Some CLIs keep their credential entirely to themselves — Omnigent stores
nothing for them and has nothing to resolve. Reporting those as "harness has
no model-provider resolution" is not a harmless imprecision: it reads as a
broken configuration, and it sent a real user hunting for a provider that was
never supposed to exist. The readout has to say "this CLI owns its login, here
is the command" instead.

The claim that each of these owns its own login is not invented here; it is
the product's own statement in ``onboarding/opencode_auth.py``,
``acp_cli_harnesses.py`` and ``onboarding/harness_install.py``. These tests pin
the behaviour so a later edit to the harness map cannot silently put one of
them back into the false-negative branch.
"""

from __future__ import annotations

import pytest

from omnigent.model_catalog import (
    _PROVIDER_RESOLUTION_HARNESS,
    NONE_KIND,
    SUBSCRIPTION_KIND,
    resolve_model_provider,
)

#: The harness spellings a user actually meets, and the CLI that owns each
#: one's login.
_OWN_LOGIN: tuple[tuple[str, str], ...] = (
    ("cursor", "cursor-agent"),
    ("cursor-native", "cursor-agent"),
    ("opencode", "opencode"),
    ("opencode-native", "opencode"),
    ("grok", "grok"),
    ("grok-acp", "grok"),
    ("kiro", "kiro-cli"),
    ("kiro-native", "kiro-cli"),
    ("goose", "goose"),
    ("hermes", "hermes"),
)


class _Spec:
    """A spec with nothing configured on it.

    Deliberately bare: the point of these harnesses is that resolution must
    succeed *without* any omnigent-side provider, so anything this object
    carried would weaken the test.
    """


@pytest.mark.parametrize(("harness", "cli"), _OWN_LOGIN)
def test_cli_login_harness_reports_its_own_cli(harness: str, cli: str) -> None:
    """Resolution names the CLI whose login grants access.

    :param harness: The harness spelling under test.
    :param cli: The CLI expected in the readout.
    """
    resolved = resolve_model_provider(_Spec(), harness)
    assert resolved.kind == SUBSCRIPTION_KIND
    assert resolved.cli == cli
    assert resolved.detail


@pytest.mark.parametrize(("harness", "cli"), _OWN_LOGIN)
def test_cli_login_harness_never_reports_missing_resolution(harness: str, cli: str) -> None:
    """The false report this change exists to remove.

    :param harness: The harness spelling under test.
    :param cli: The CLI expected in the readout (unused; keeps the ids paired).
    """
    del cli
    resolved = resolve_model_provider(_Spec(), harness)
    assert resolved.kind != NONE_KIND
    assert "no model-provider resolution" not in (resolved.detail or "")


@pytest.mark.parametrize(
    ("harness", "expected"),
    [
        ("grok", "grok login --device-auth"),
        ("opencode", "opencode auth login"),
        ("kiro-native", "kiro-cli login"),
        ("goose", "goose configure"),
    ],
)
def test_detail_names_the_command_a_user_would_run(harness: str, expected: str) -> None:
    """A readout that only says "logged out" leaves the user nowhere.

    :param harness: The harness spelling under test.
    :param expected: Substring of the command the detail must name.
    """
    detail = resolve_model_provider(_Spec(), harness).detail or ""
    assert expected in detail


def test_an_unknown_harness_still_reports_missing_resolution() -> None:
    """The honest negative must survive: this change narrows it, not removes it."""
    resolved = resolve_model_provider(_Spec(), "totally-made-up-harness")
    assert resolved.kind == NONE_KIND
    assert "no model-provider resolution" in (resolved.detail or "")


def test_no_harness_is_claimed_by_both_tables() -> None:
    """A harness cannot both own its login and resolve an omnigent provider.

    Overlap would make the answer depend on which branch runs first, which is
    exactly the kind of quiet ambiguity that produced the original wrong
    readout.
    """
    from omnigent.model_catalog import _CLI_LOGIN_HARNESSES

    overlap = set(_CLI_LOGIN_HARNESSES) & set(_PROVIDER_RESOLUTION_HARNESS)
    assert overlap == set(), f"claimed by both tables: {sorted(overlap)}"


def test_resolution_needs_no_provider_config() -> None:
    """These harnesses resolve on a spec that configures nothing at all.

    If this ever needed a provider entry, the harness would belong in the
    other table.
    """
    for harness, _cli in _OWN_LOGIN:
        assert resolve_model_provider(_Spec(), harness).kind == SUBSCRIPTION_KIND
