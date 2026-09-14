"""Readiness must resolve a CLI the same way the launch path does.

The spawn-env builders locate a vendor CLI through ``OMNIGENT_<NAME>_PATH`` or
the config ``harness.<id>.command``; readiness used to ask ``shutil.which``
alone. The disagreement hides a harness the launch would run — the mirror of
the failure ``native_terminals_supported`` exists to prevent, where the picker
offered what the launch refused.

It bites hardest on Windows. A GUI app started from a shortcut inherits
Explorer's environment snapshot, refreshed only at logon, so a CLI installed
since then is absent from its ``PATH`` while every shell finds it — the
runner's own advice for that case is "set OMNIGENT_CODEX_PATH", which readiness
then ignored. And ``shutil.which("pi")`` prefers npm's extensionless shell
script over ``pi.cmd``: Windows cannot execute it, the ``--version`` probe
raises, and a raising probe is read as "version too low" — an up-to-date 0.85.0
reported as older than the 0.84.2 floor.
"""

from __future__ import annotations

import pytest

from omnigent.onboarding.harness_install import (
    ANTHROPIC_FAMILY,
    GEMINI_FAMILY,
    OPENAI_FAMILY,
    PI_KEY,
    harness_install_spec,
    resolve_spec_cli,
)


@pytest.fixture
def fake_cli(tmp_path: pytest.TempPathFactory) -> str:
    """Return a path to a file that exists and can stand in for a CLI.

    :param tmp_path: Pytest fixture providing a temp directory.
    :returns: The path as a string.
    """
    target = tmp_path / "pi-override.cmd"  # type: ignore[operator]
    target.write_text("@echo off\n", encoding="utf-8")
    return str(target)


def test_env_override_wins_over_path(monkeypatch: pytest.MonkeyPatch, fake_cli: str) -> None:
    """``OMNIGENT_PI_PATH`` decides, even when something else is on PATH.

    :param monkeypatch: Pytest fixture.
    :param fake_cli: A stand-in CLI path.
    """
    monkeypatch.setenv("OMNIGENT_PI_PATH", fake_cli)
    spec = harness_install_spec(PI_KEY)
    assert spec is not None
    assert resolve_spec_cli(PI_KEY, spec) == fake_cli


def test_config_override_is_used_when_no_env_var(
    monkeypatch: pytest.MonkeyPatch, fake_cli: str
) -> None:
    """A config-only override must work: the env var is what the GUI cannot get.

    Setting a User environment variable has the same staleness problem as PATH
    itself, so config is the only fix that takes effect without a logout.

    :param monkeypatch: Pytest fixture.
    :param fake_cli: A stand-in CLI path.
    """
    monkeypatch.delenv("OMNIGENT_PI_PATH", raising=False)
    monkeypatch.delenv("HARNESS_PI_PATH", raising=False)
    monkeypatch.setattr(
        "omnigent.onboarding.harness_install.load_config",
        lambda: {"harness": {"pi": {"command": fake_cli}}},
    )
    spec = harness_install_spec(PI_KEY)
    assert spec is not None
    assert resolve_spec_cli(PI_KEY, spec) == fake_cli


def test_a_broken_config_falls_through_instead_of_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Readiness is a report; a malformed config must not turn it into a crash.

    :param monkeypatch: Pytest fixture.
    """
    monkeypatch.delenv("OMNIGENT_PI_PATH", raising=False)

    def _explode() -> dict[str, object]:
        raise ValueError("config is not valid YAML")

    monkeypatch.setattr("omnigent.onboarding.harness_install.load_config", _explode)
    spec = harness_install_spec(PI_KEY)
    assert spec is not None
    resolve_spec_cli(PI_KEY, spec)  # must not raise; PATH answer is acceptable


@pytest.mark.parametrize(
    ("key", "env_var"),
    [
        (ANTHROPIC_FAMILY, "OMNIGENT_CLAUDE_PATH"),
        (OPENAI_FAMILY, "OMNIGENT_CODEX_PATH"),
        (GEMINI_FAMILY, "OMNIGENT_ANTIGRAVITY_PATH"),
        (PI_KEY, "OMNIGENT_PI_PATH"),
    ],
)
def test_family_keys_map_to_the_variable_the_launch_path_uses(
    key: str, env_var: str, monkeypatch: pytest.MonkeyPatch, fake_cli: str
) -> None:
    """The two families whose key is not the harness id must still line up.

    ``anthropic`` → ``claude`` and ``openai`` → ``codex``: getting this wrong
    would read a variable nobody sets, silently restoring the old behaviour.

    :param key: The harness family key.
    :param env_var: The variable the launch path threads.
    :param monkeypatch: Pytest fixture.
    :param fake_cli: A stand-in CLI path.
    """
    monkeypatch.setenv(env_var, fake_cli)
    spec = harness_install_spec(key)
    assert spec is not None
    assert resolve_spec_cli(key, spec) == fake_cli
