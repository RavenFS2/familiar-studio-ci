"""
Tests for the Trae Agent harness (``harness: trae``).

Each test pins a fact established by driving the real ``trae-cli`` on
2026-09-11, so a regression shows up here rather than as a turn that burns a
provider's free quota and reports nothing. No subprocess is spawned: the
config writer, the argv builder and the trajectory reader are pure, and the
wrap's refusal path is a constructor call.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
import yaml

from omnigent.inner.trae_executor import (
    DEFAULT_MAX_STEPS,
    build_trae_args,
    build_trae_config,
    summarize_trajectory,
    write_trae_config,
)

# Every field the vendor's ``ModelConfig`` declares without a default. A config
# missing any one of them fails at startup with a bare ``TypeError`` naming
# missing positional arguments, several seconds into the run.
_REQUIRED_MODEL_FIELDS = (
    "model_provider",
    "model",
    "max_tokens",
    "temperature",
    "top_p",
    "top_k",
    "parallel_tool_calls",
    "max_retries",
)


def _config() -> dict[str, object]:
    """Build a representative config for assertions."""
    return build_trae_config(
        model="google/gemini-2.5-flash",
        base_url="https://openrouter.ai/api/v1",
        api_key="sk-test-token",
    )


def test_generated_config_names_every_field_the_vendor_requires() -> None:
    """Trae's ModelConfig has no defaults; omitting one breaks the run."""
    models = _config()["models"]
    assert isinstance(models, dict)
    entry = next(iter(models.values()))
    assert isinstance(entry, dict)
    for field in _REQUIRED_MODEL_FIELDS:
        assert field in entry, f"ModelConfig requires {field}"


def test_generated_config_routes_any_provider_through_the_openai_family() -> None:
    """Trae is told "openai + base URL"; the real vendor stays Omnigent's business."""
    config = _config()
    providers = config["model_providers"]
    assert isinstance(providers, dict)
    assert list(providers) == ["openai"]
    assert providers["openai"] == {
        "provider": "openai",
        "api_key": "sk-test-token",
        "base_url": "https://openrouter.ai/api/v1",
    }


def test_generated_config_disables_the_second_model_summarizer() -> None:
    """Lakeview would spend the same provider's quota on console prose."""
    agents = _config()["agents"]
    assert isinstance(agents, dict)
    assert agents["trae_agent"]["enable_lakeview"] is False


def test_config_is_written_owner_only_outside_the_workspace(tmp_path: Path) -> None:
    """The file holds a live bearer token the agent must not be able to read."""
    state_dir = tmp_path / "state"
    path = write_trae_config(state_dir, _config())

    assert path.parent == state_dir
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["models"]
    if os.name != "nt":  # POSIX mode bits are meaningless on Windows.
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode == 0o600, f"config mode {mode:o}"


def test_args_pin_the_line_oriented_console(tmp_path: Path) -> None:
    """The rich console redraws panels, which stream as control codes."""
    args = build_trae_args(
        trae_path="/usr/bin/trae-cli",
        task="do the thing",
        config_file=tmp_path / "trae_config.yaml",
        working_dir=tmp_path / "ws",
        trajectory_file=tmp_path / "traj.json",
        max_steps=7,
    )

    assert args[:3] == ["/usr/bin/trae-cli", "run", "do the thing"]
    assert "--console-type" in args
    assert args[args.index("--console-type") + 1] == "simple"
    assert args[args.index("--max-steps") + 1] == "7"
    assert args[args.index("--working-dir") + 1] == str(tmp_path / "ws")


def test_args_omit_working_dir_when_there_is_none(tmp_path: Path) -> None:
    """An absent workspace inherits the process cwd rather than passing ``None``."""
    args = build_trae_args(
        trae_path="trae-cli",
        task="t",
        config_file=tmp_path / "c.yaml",
        working_dir=None,
        trajectory_file=tmp_path / "t.json",
        max_steps=DEFAULT_MAX_STEPS,
    )

    assert "--working-dir" not in args


def _write_trajectory(path: Path, payload: dict[str, object]) -> Path:
    """Write a trajectory file and return its path."""
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_trajectory_reports_the_newest_assistant_text(tmp_path: Path) -> None:
    """The last step that actually said something is the turn's answer."""
    path = _write_trajectory(
        tmp_path / "t.json",
        {
            "success": True,
            "agent_steps": [
                {"step_number": 1, "llm_response": {"content": "first"}},
                {"step_number": 2, "llm_response": {"content": "  second  "}},
            ],
        },
    )

    response, _usage, success = summarize_trajectory(path)

    assert response == "second"
    assert success is True


def test_a_silent_successful_run_still_reports_something(tmp_path: Path) -> None:
    """A run that ends on ``task_done`` leaves every content field empty.

    Observed on 2026-09-11: three steps, files written, and not one word of
    assistant text. Reporting nothing would describe a turn that did work as
    a turn that did nothing.
    """
    path = _write_trajectory(
        tmp_path / "t.json",
        {
            "success": True,
            "final_result": "",
            "agent_steps": [
                {"step_number": 1, "llm_response": {"content": ""}},
                {"step_number": 2, "llm_response": {"content": ""}},
            ],
        },
    )

    response, _usage, success = summarize_trajectory(path)

    assert success is True
    assert response is not None
    assert "2 step(s)" in response


def test_trajectory_falls_back_to_the_vendors_final_result(tmp_path: Path) -> None:
    """When steps are silent but the vendor summarized, use its summary."""
    path = _write_trajectory(
        tmp_path / "t.json",
        {
            "success": True,
            "final_result": "patched the parser",
            "agent_steps": [{"step_number": 1, "llm_response": {"content": ""}}],
        },
    )

    response, _usage, _success = summarize_trajectory(path)

    assert response == "patched the parser"


def test_usage_is_summed_across_interactions(tmp_path: Path) -> None:
    """Trae's usage keys already match Omnigent's; only the totals are ours."""
    path = _write_trajectory(
        tmp_path / "t.json",
        {
            "success": True,
            "agent_steps": [],
            "llm_interactions": [
                {"response": {"usage": {"input_tokens": 100, "output_tokens": 7}}},
                {"response": {"usage": {"input_tokens": 40, "output_tokens": 3}}},
            ],
        },
    )

    _response, usage, _success = summarize_trajectory(path)

    assert usage == {"input_tokens": 140, "output_tokens": 10, "total_tokens": 150}


def test_an_unreadable_trajectory_is_not_reported_as_a_silent_success(
    tmp_path: Path,
) -> None:
    """No file means no verdict — the caller must surface an error instead."""
    response, usage, success = summarize_trajectory(tmp_path / "missing.json")

    assert response is None
    assert usage is None
    assert success is False


def test_the_wrap_refuses_to_run_without_a_resolved_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falling back to Trae's own config would run someone else's key.

    Trae reads ``trae_config.yaml`` from the current directory by default, so
    a wrap that started without the gateway transport would quietly bill
    whatever key sits in the operator's home instead of the provider the
    agent spec selected.
    """
    from omnigent.inner import trae_harness

    for name in (
        "HARNESS_TRAE_MODEL",
        "HARNESS_TRAE_GATEWAY_BASE_URL",
        "HARNESS_TRAE_GATEWAY_AUTH_COMMAND",
    ):
        monkeypatch.delenv(name, raising=False)

    with pytest.raises(RuntimeError) as excinfo:
        trae_harness._build_trae_executor()

    message = str(excinfo.value)
    assert "HARNESS_TRAE_MODEL" in message
    assert "HARNESS_TRAE_GATEWAY_BASE_URL" in message
    assert "HARNESS_TRAE_GATEWAY_AUTH_COMMAND" in message


def test_the_wrap_builds_an_executor_once_the_transport_is_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The three gateway vars are the whole contract."""
    from omnigent.inner import trae_harness

    monkeypatch.setenv("HARNESS_TRAE_MODEL", "google/gemini-2.5-flash")
    monkeypatch.setenv("HARNESS_TRAE_GATEWAY_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("HARNESS_TRAE_GATEWAY_AUTH_COMMAND", "printf secret")
    monkeypatch.setenv("HARNESS_TRAE_MAX_STEPS", "11")

    executor = trae_harness._build_trae_executor()

    assert executor.handles_tools_internally() is True
    assert executor._max_steps == 11


def test_an_unusable_step_ceiling_falls_back_instead_of_failing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A typo'd knob should not take the session down."""
    from omnigent.inner import trae_harness

    monkeypatch.setenv("HARNESS_TRAE_MODEL", "m")
    monkeypatch.setenv("HARNESS_TRAE_GATEWAY_BASE_URL", "https://example.test/v1")
    monkeypatch.setenv("HARNESS_TRAE_GATEWAY_AUTH_COMMAND", "printf secret")
    monkeypatch.setenv("HARNESS_TRAE_MAX_STEPS", "not-a-number")

    executor = trae_harness._build_trae_executor()

    assert executor._max_steps == DEFAULT_MAX_STEPS


def test_the_registry_routes_trae_and_its_alias() -> None:
    """A harness the registry does not know is a module nothing can reach."""
    import omnigent.harness_plugins as plugins

    assert "trae" in plugins.valid_harnesses()
    assert plugins.harness_modules()["trae"] == "omnigent.inner.trae_harness"
    assert plugins.model_env_keys()["trae"] == "HARNESS_TRAE_MODEL"
    assert plugins.harness_labels()["trae"] == "Trae Agent"
    assert plugins.harness_install_keys()["trae-agent"] == "trae"


def test_the_install_spec_carries_the_two_undeclared_dependencies() -> None:
    """A plain install produces a binary that cannot import itself.

    ``trae_agent.agent.base_agent`` imports ``docker`` and ``pexpect``
    unconditionally and the package declares neither, so the hint must carry
    both ``--with`` flags or the first run dies on ``ModuleNotFoundError``.
    """
    import omnigent.harness_plugins as plugins

    spec = plugins.install_specs()["trae"]

    assert spec.binary == "trae-cli"
    assert spec.install_hint is not None
    assert "--with docker" in spec.install_hint
    assert "--with pexpect" in spec.install_hint


def test_trae_declares_an_omnigent_credentialed_cli_profile() -> None:
    """It brings an executor, not a provider — the capability row must say so."""
    from omnigent.harness_capabilities import AuthModel, IntegrationMode, ModelFamily
    from omnigent.harness_plugins import harness_capabilities

    caps = harness_capabilities()["trae"]

    assert caps.integration_mode is IntegrationMode.CLI_SUBPROCESS
    assert caps.auth is AuthModel.OMNIGENT_CREDENTIAL
    assert caps.model_family is ModelFamily.MULTI


def test_windows_reports_trae_unrunnable_rather_than_uninstalled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Installing the CLI on Windows does not make it work, so offer no setup.

    Every Trae tool call on Windows dies decoding ``cmd.exe`` output as UTF-8,
    which spends the whole step budget before failing. ``binary-missing``
    would invite a user to install their way out of a platform problem.
    """
    from omnigent.onboarding import harness_readiness

    monkeypatch.setattr(harness_readiness, "IS_WINDOWS", True)

    assert harness_readiness.configured_harness_map(harnesses=["trae"]) == {
        "trae": harness_readiness.HARNESS_UNSUPPORTED_PLATFORM
    }


def test_a_posix_host_gates_trae_on_its_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    """On Linux the ordinary install gate applies, like any other CLI harness."""
    from omnigent.onboarding import harness_readiness

    monkeypatch.setattr(harness_readiness, "IS_WINDOWS", False)
    monkeypatch.setattr(harness_readiness, "resolve_cli_binary", lambda name: "/usr/bin/trae-cli")

    assert harness_readiness.configured_harness_map(harnesses=["trae"]) == {"trae": True}

    monkeypatch.setattr(harness_readiness, "resolve_cli_binary", lambda name: None)

    assert harness_readiness.configured_harness_map(harnesses=["trae"]) == {"trae": False}
