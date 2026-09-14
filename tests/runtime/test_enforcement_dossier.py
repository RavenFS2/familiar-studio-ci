"""Tests for the policy-seam Decision Dossier hook (enforcement.py).

The contract: recording is off unless ``OMNIGENT_DECISION_DOSSIER`` is set;
"interventions" records ASK/DENY but not ALLOW; "all" records everything; the
recorder NEVER raises into enforcement; and a recorded dossier verifies and
commits to the request by hash only.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.runtime import decision_dossier as dd
from omnigent.runtime.policies import enforcement


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    return tmp_path


def _result(action: str, *, reason: str | None = None, deciding=("guard",)):  # type: ignore[no-untyped-def]
    return SimpleNamespace(
        action=SimpleNamespace(value=action),
        reason=reason,
        deciding_policies=list(deciding) if deciding else None,
        deciding_policy=(deciding[0] if deciding else None),
    )


def _ctx(tool="sys_os_shell", content=None, actor=None):  # type: ignore[no-untyped-def]
    return SimpleNamespace(
        phase=SimpleNamespace(value="tool_call"),
        content=content if content is not None else {"name": tool, "arguments": {"cmd": "x"}},
        tool_name=tool,
        actor=actor,
        model="claude-opus-5",
        harness="claude-sdk",
    )


def _ledger_lines() -> list[str]:
    p = dd.default_ledger_path()
    return p.read_text(encoding="utf-8").splitlines() if p.exists() else []


class TestGating:
    def test_disabled_by_default(self, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("OMNIGENT_DECISION_DOSSIER", raising=False)
        assert enforcement._record_decision_dossier(_ctx(), _result("ask")) is False
        assert _ledger_lines() == []

    def test_off_values(self, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        for val in ("0", "off", "false", "no", ""):
            monkeypatch.setenv("OMNIGENT_DECISION_DOSSIER", val)
            assert enforcement._record_decision_dossier(_ctx(), _result("deny")) is False
        assert _ledger_lines() == []

    def test_interventions_skips_allow(self, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OMNIGENT_DECISION_DOSSIER", "1")
        assert enforcement._record_decision_dossier(_ctx(), _result("allow")) is False
        assert _ledger_lines() == []

    def test_interventions_records_ask_and_deny(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OMNIGENT_DECISION_DOSSIER", "on")
        assert enforcement._record_decision_dossier(_ctx(), _result("ask")) is True
        assert enforcement._record_decision_dossier(_ctx(), _result("deny")) is True
        assert len(_ledger_lines()) == 2

    def test_all_records_allow(self, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OMNIGENT_DECISION_DOSSIER", "all")
        assert enforcement._record_decision_dossier(_ctx(), _result("allow")) is True
        assert len(_ledger_lines()) == 1


class TestRecordedContent:
    def test_ask_dossier_verifies_and_maps_verdict(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OMNIGENT_DECISION_DOSSIER", "interventions")
        enforcement._record_decision_dossier(
            _ctx(actor={"run_as": "op@whocpa.asia"}),
            _result("ask", reason="high blast radius", deciding=("shell-guard",)),
        )
        env = json.loads(_ledger_lines()[0])
        signed = dd.signed_dossier_from_envelope(env)
        assert dd.verify_dossier(signed) is True
        assert signed.dossier.verdict == dd.VERDICT_HOLD
        # A pending ASK has no approver yet: run_as identifies the requester,
        # never a human decision (codex/zero-residual-20260902 blocker fix).
        assert signed.dossier.approver is None
        assert signed.dossier.execution_context["run_as"] == "op@whocpa.asia"
        assert signed.dossier.policy_id == "shell-guard"
        assert "shell-guard" in signed.dossier.reason_codes

    def test_raw_arguments_not_in_ledger(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OMNIGENT_DECISION_DOSSIER", "interventions")
        ctx = _ctx(content={"name": "sys_os_shell", "arguments": {"cmd": "SECRET_COMMAND_TOKEN"}})
        enforcement._record_decision_dossier(ctx, _result("deny"))
        assert "SECRET_COMMAND_TOKEN" not in _ledger_lines()[0]

    def test_deny_has_no_approver(self, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OMNIGENT_DECISION_DOSSIER", "interventions")
        enforcement._record_decision_dossier(_ctx(actor={"run_as": "x"}), _result("deny"))
        env = json.loads(_ledger_lines()[0])
        assert dd.signed_dossier_from_envelope(env).dossier.approver is None


class TestBestEffort:
    def test_recorder_never_raises(self, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OMNIGENT_DECISION_DOSSIER", "all")

        def boom(**_kwargs):  # type: ignore[no-untyped-def]
            raise RuntimeError("ledger disk full")

        monkeypatch.setattr("omnigent.runtime.decision_dossier.record_decision", boom)
        # Must swallow the failure and report False, never propagate.
        assert enforcement._record_decision_dossier(_ctx(), _result("deny")) is False

    def test_non_serialisable_content_does_not_raise(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OMNIGENT_DECISION_DOSSIER", "all")
        ctx = _ctx(content={"obj": object()})  # not JSON-serialisable
        assert enforcement._record_decision_dossier(ctx, _result("deny")) is True
        assert len(_ledger_lines()) == 1
