"""Integration proof: a real policy DENY through the real _enforce_policy path
produces a verifiable signed Decision Dossier, and the decision is unchanged.

This exercises the production seam (``_enforce_policy`` → ``engine.evaluate`` →
``_record_decision_dossier``) with a real ``PolicyEngine`` and real
``EvaluationContext`` — not the duck-typed fakes of the unit tests.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnigent.policies.types import EvaluationContext
from omnigent.runtime import decision_dossier as dd
from omnigent.runtime.policies.enforcement import _enforce_policy
from omnigent.runtime.policies.engine import PolicyEngine
from omnigent.spec.types import Phase, PhaseSelector, PolicyAction
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.runtime.policies.conftest import make_fixed_policy


def _deny_engine(store: SqlAlchemyConversationStore) -> PolicyEngine:
    conv = store.create_conversation()
    deny = make_fixed_policy(
        name="shell-guard",
        action=PolicyAction.DENY,
        reason="high blast radius: delete outside workspace",
        on=[PhaseSelector(phase=Phase.TOOL_CALL)],
    )
    return PolicyEngine(
        policies=[deny],
        label_defs={},
        ask_timeout=30,
        conversation_id=conv.id,
        initial_labels={},
        conversation_store=store,
    )


def _ask_engine(store: SqlAlchemyConversationStore) -> PolicyEngine:
    conv = store.create_conversation()
    ask = make_fixed_policy(
        name="human-gate",
        action=PolicyAction.ASK,
        reason="sensitive internal reason",
        on=[PhaseSelector(phase=Phase.TOOL_CALL)],
    )
    return PolicyEngine(
        policies=[ask],
        label_defs={},
        ask_timeout=30,
        conversation_id=conv.id,
        initial_labels={},
        conversation_store=store,
    )


def _read_signed_dossiers() -> list[dd.SignedDossier]:
    lines = dd.default_ledger_path().read_text(encoding="utf-8").splitlines()
    return [dd.signed_dossier_from_envelope(json.loads(line)) for line in lines]


@pytest.mark.asyncio
async def test_real_deny_produces_verifiable_dossier(
    conversation_store: SqlAlchemyConversationStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DECISION_DOSSIER", "interventions")

    engine = _deny_engine(conversation_store)
    ctx = EvaluationContext(
        phase=Phase.TOOL_CALL,
        content={"name": "sys_os_shell", "arguments": {"cmd": "rm -rf /srv/prod"}},
        tool_name="sys_os_shell",
        actor={"run_as": "agent@whocpa.asia"},
    )

    result = await _enforce_policy(engine, ctx)

    # The decision itself is unchanged by the audit layer.
    assert result.action is PolicyAction.DENY

    # A signed dossier landed and verifies.
    ledger = dd.default_ledger_path()
    assert ledger.exists()
    lines = ledger.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    signed = dd.signed_dossier_from_envelope(json.loads(lines[0]))
    assert dd.verify_dossier(signed) is True
    assert signed.dossier.verdict == dd.VERDICT_BLOCK
    assert signed.dossier.tool == "sys_os_shell"
    assert signed.dossier.policy_id == "shell-guard"
    # The raw command is committed to only by hash, never stored.
    assert "rm -rf" not in lines[0]
    assert signed.dossier.request_hash


@pytest.mark.asyncio
async def test_disabled_records_nothing_through_real_path(
    conversation_store: SqlAlchemyConversationStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("OMNIGENT_DECISION_DOSSIER", raising=False)

    engine = _deny_engine(conversation_store)
    ctx = EvaluationContext(
        phase=Phase.TOOL_CALL,
        content={"name": "sys_os_shell", "arguments": {"cmd": "x"}},
        tool_name="sys_os_shell",
    )
    result = await _enforce_policy(engine, ctx)
    assert result.action is PolicyAction.DENY
    assert not dd.default_ledger_path().exists()


@pytest.mark.asyncio
async def test_large_requests_differing_after_8192_chars_have_distinct_hashes(
    conversation_store: SqlAlchemyConversationStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DECISION_DOSSIER", "interventions")
    engine = _deny_engine(conversation_store)

    for suffix in ("A", "B"):
        ctx = EvaluationContext(
            phase=Phase.TOOL_CALL,
            content={"payload": "x" * 9000 + suffix},
            tool_name="sys_os_shell",
        )
        await _enforce_policy(engine, ctx)

    signed = _read_signed_dossiers()
    assert len(signed) == 2
    assert signed[0].dossier.request_hash != signed[1].dossier.request_hash


@pytest.mark.asyncio
async def test_pending_ask_does_not_claim_approver_or_store_raw_reason(
    conversation_store: SqlAlchemyConversationStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DECISION_DOSSIER", "interventions")
    engine = _ask_engine(conversation_store)
    ctx = EvaluationContext(
        phase=Phase.TOOL_CALL,
        content={"name": "sys_os_write", "arguments": {"path": "x"}},
        tool_name="sys_os_write",
        actor={"run_as": "agent@whocpa.asia"},
    )

    result = await _enforce_policy(engine, ctx)

    assert result.action is PolicyAction.ASK
    dossier = _read_signed_dossiers()[0].dossier
    assert dossier.approver is None
    assert "reason" not in dossier.execution_context
    assert "sensitive internal reason" not in json.dumps(dossier.to_payload())
