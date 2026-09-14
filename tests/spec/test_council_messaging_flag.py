"""Spec-level tests for the ``council_messaging`` grant flag."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.errors import OmnigentError
from omnigent.spec import parser, validator


def _bundle(tmp_path: Path, config: str, name: str = "agent") -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    (root / "config.yaml").write_text(config, encoding="utf-8")
    return root


class TestParsing:
    def test_default_is_false(self, tmp_path: Path) -> None:
        spec = parser.parse(_bundle(tmp_path, "spec_version: 1\nname: a\nprompt: P.\n"))
        assert spec.council_messaging is False

    def test_true_parses(self, tmp_path: Path) -> None:
        spec = parser.parse(
            _bundle(
                tmp_path,
                "spec_version: 1\nname: a\nprompt: P.\ncouncil_messaging: true\n",
            )
        )
        assert spec.council_messaging is True

    def test_false_parses(self, tmp_path: Path) -> None:
        spec = parser.parse(
            _bundle(
                tmp_path,
                "spec_version: 1\nname: a\nprompt: P.\ncouncil_messaging: false\n",
            )
        )
        assert spec.council_messaging is False

    def test_string_false_is_rejected_not_truthy(self, tmp_path: Path) -> None:
        """YAML '\"false\"' is a string; a grant flag must never be
        bool()-coerced (bool(\"false\") is True)."""
        with pytest.raises(OmnigentError):
            parser.parse(
                _bundle(
                    tmp_path,
                    'spec_version: 1\nname: a\nprompt: P.\ncouncil_messaging: "false"\n',
                )
            )

    def test_integer_is_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(OmnigentError):
            parser.parse(
                _bundle(
                    tmp_path,
                    "spec_version: 1\nname: a\nprompt: P.\ncouncil_messaging: 1\n",
                )
            )


class TestValidator:
    def test_child_grant_requires_parent_grant(self, tmp_path: Path) -> None:
        root = _bundle(
            tmp_path,
            "spec_version: 1\nname: chair\nprompt: P.\ntools:\n  agents:\n    - seat\n",
        )
        seat = root / "agents" / "seat"
        seat.mkdir(parents=True)
        (seat / "config.yaml").write_text(
            "spec_version: 1\nname: seat\nprompt: S.\ncouncil_messaging: true\n",
            encoding="utf-8",
        )
        spec = parser.parse(root)
        result = validator.validate(spec)
        assert not result.valid
        assert any("council_messaging" in e.message for e in result.errors)

    def test_child_grant_with_parent_grant_is_valid(self, tmp_path: Path) -> None:
        root = _bundle(
            tmp_path,
            "spec_version: 1\nname: chair\nprompt: P.\ncouncil_messaging: true\n"
            "tools:\n  agents:\n    - seat\n",
        )
        seat = root / "agents" / "seat"
        seat.mkdir(parents=True)
        (seat / "config.yaml").write_text(
            "spec_version: 1\nname: seat\nprompt: S.\ncouncil_messaging: true\n",
            encoding="utf-8",
        )
        spec = parser.parse(root)
        result = validator.validate(spec)
        assert not any("council_messaging" in e.message for e in result.errors)
