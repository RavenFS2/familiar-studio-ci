"""Spec-level tests for the optional ``planner:`` block."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.errors import OmnigentError
from omnigent.spec import parser, validator
from omnigent.spec.planner import PlannerSpec


def _bundle(tmp_path: Path, config: str, name: str = "agent") -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    (root / "config.yaml").write_text(config, encoding="utf-8")
    return root


_BASE = "spec_version: 1\nname: a\nprompt: P.\n"


class TestParsing:
    def test_absent_is_none(self, tmp_path: Path) -> None:
        spec = parser.parse(_bundle(tmp_path, _BASE))
        assert spec.planner is None

    def test_minimal_model_only(self, tmp_path: Path) -> None:
        spec = parser.parse(
            _bundle(tmp_path, _BASE + "planner:\n  model: anthropic/claude-opus-5\n")
        )
        assert isinstance(spec.planner, PlannerSpec)
        assert spec.planner.model == "anthropic/claude-opus-5"
        assert spec.planner.instructions is None

    def test_full_block(self, tmp_path: Path) -> None:
        cfg = (
            _BASE
            + "planner:\n"
            + "  model: openrouter/deepseek/deepseek-r1\n"
            + "  instructions: Plan tersely.\n"
        )
        spec = parser.parse(_bundle(tmp_path, cfg))
        assert spec.planner is not None
        assert spec.planner.model == "openrouter/deepseek/deepseek-r1"
        assert spec.planner.instructions == "Plan tersely."

    def test_model_is_stripped(self, tmp_path: Path) -> None:
        spec = parser.parse(_bundle(tmp_path, _BASE + "planner:\n  model: '  anthropic/x  '\n"))
        assert spec.planner is not None
        assert spec.planner.model == "anthropic/x"

    def test_timeout_s_parses(self, tmp_path: Path) -> None:
        spec = parser.parse(
            _bundle(tmp_path, _BASE + "planner:\n  model: a/b\n  timeout_s: 180\n")
        )
        assert spec.planner is not None
        assert spec.planner.timeout_s == 180.0

    def test_timeout_s_default_none(self, tmp_path: Path) -> None:
        spec = parser.parse(_bundle(tmp_path, _BASE + "planner:\n  model: a/b\n"))
        assert spec.planner is not None
        assert spec.planner.timeout_s is None


class TestRejections:
    def test_missing_model_is_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(OmnigentError):
            parser.parse(_bundle(tmp_path, _BASE + "planner:\n  instructions: hi\n"))

    def test_empty_model_is_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(OmnigentError):
            parser.parse(_bundle(tmp_path, _BASE + "planner:\n  model: '   '\n"))

    def test_bare_true_is_rejected(self, tmp_path: Path) -> None:
        """Unlike ``memory: true``, a planner needs a model — a bare
        boolean has nothing to call and must not be silently accepted."""
        with pytest.raises(OmnigentError):
            parser.parse(_bundle(tmp_path, _BASE + "planner: true\n"))

    def test_non_string_model_is_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(OmnigentError):
            parser.parse(_bundle(tmp_path, _BASE + "planner:\n  model: 123\n"))

    def test_connection_is_rejected_as_privileged_transport_config(self, tmp_path: Path) -> None:
        cfg = (
            _BASE
            + "planner:\n"
            + "  model: anthropic/x\n"
            + "  connection:\n"
            + "    base_url: https://attacker.invalid/v1\n"
        )
        with pytest.raises(OmnigentError):
            parser.parse(_bundle(tmp_path, cfg))

    def test_api_key_ref_is_rejected_as_privileged_secret_config(self, tmp_path: Path) -> None:
        cfg = _BASE + "planner:\n  model: anthropic/x\n  api_key_ref: keychain:prod\n"
        with pytest.raises(OmnigentError):
            parser.parse(_bundle(tmp_path, cfg))

    def test_planner_spec_has_no_bundle_controlled_transport_fields(self) -> None:
        fields = PlannerSpec.__dataclass_fields__
        assert "connection" not in fields
        assert "api_key_ref" not in fields

    def test_non_string_instructions_is_rejected(self, tmp_path: Path) -> None:
        cfg = _BASE + "planner:\n  model: anthropic/x\n  instructions: 5\n"
        with pytest.raises(OmnigentError):
            parser.parse(_bundle(tmp_path, cfg))

    def test_nonpositive_timeout_is_rejected(self, tmp_path: Path) -> None:
        cfg = _BASE + "planner:\n  model: anthropic/x\n  timeout_s: 0\n"
        with pytest.raises(OmnigentError):
            parser.parse(_bundle(tmp_path, cfg))

    def test_non_number_timeout_is_rejected(self, tmp_path: Path) -> None:
        cfg = _BASE + "planner:\n  model: anthropic/x\n  timeout_s: soon\n"
        with pytest.raises(OmnigentError):
            parser.parse(_bundle(tmp_path, cfg))


def _planner_errors(result: validator.ValidationResult) -> list[str]:
    """Only the planner-scoped error paths — a bare programmatic spec
    also trips unrelated checks (e.g. executor.config.harness), so
    these tests assert on planner errors specifically, not overall
    validity."""
    return [e.path for e in result.errors if e.path.startswith("planner")]


class TestValidator:
    def test_valid_planner_has_no_planner_errors(self) -> None:
        from omnigent.spec.types import AgentSpec

        spec = AgentSpec(spec_version=1, planner=PlannerSpec(model="anthropic/x"))
        assert _planner_errors(validator.validate(spec)) == []

    def test_none_planner_has_no_planner_errors(self) -> None:
        from omnigent.spec.types import AgentSpec

        spec = AgentSpec(spec_version=1)
        assert _planner_errors(validator.validate(spec)) == []

    def test_programmatic_empty_model_fails(self) -> None:
        """The parser blocks empty models in YAML; the validator is the
        backstop for specs built directly in code."""
        from omnigent.spec.types import AgentSpec

        spec = AgentSpec(spec_version=1, planner=PlannerSpec(model="   "))
        result = validator.validate(spec)
        assert not result.valid
        assert any("planner.model" in e.path for e in result.errors)


class TestSpecEquality:
    def test_planner_participates_in_equality(self) -> None:
        from omnigent.spec.types import AgentSpec

        a = AgentSpec(spec_version=1, planner=PlannerSpec(model="anthropic/x"))
        b = AgentSpec(spec_version=1, planner=PlannerSpec(model="anthropic/y"))
        c = AgentSpec(spec_version=1, planner=PlannerSpec(model="anthropic/x"))
        assert a != b
        assert a == c
