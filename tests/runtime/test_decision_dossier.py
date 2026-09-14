"""Tests for signed Decision Dossiers (omnigent/runtime/decision_dossier.py).

The contract: a signed dossier verifies; any change to a payload field, the
signature, or the public key makes verification fail; the ledger is
append-only; the signing key persists across calls.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from omnigent.runtime import decision_dossier as dd


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    return tmp_path


def _key(home: Path):  # type: ignore[no-untyped-def]
    return dd.load_or_create_signing_key()


class TestVerdictMapping:
    def test_policy_outcomes_map(self) -> None:
        assert dd.verdict_from_policy_outcome("allow") == dd.VERDICT_PROCEED
        assert dd.verdict_from_policy_outcome("ASK") == dd.VERDICT_HOLD
        assert dd.verdict_from_policy_outcome(" deny ") == dd.VERDICT_BLOCK

    def test_unknown_outcome_raises(self) -> None:
        with pytest.raises(ValueError):
            dd.verdict_from_policy_outcome("maybe")


class TestHashing:
    def test_request_stored_only_as_hash(self) -> None:
        d = dd.new_dossier(tool="t", verdict=dd.VERDICT_HOLD, request={"cmd": "rm -rf /"})
        assert d.request_hash == dd.sha256_hex({"cmd": "rm -rf /"})
        # the raw request never appears in the payload
        assert "rm -rf" not in json.dumps(d.to_payload())

    def test_dict_hash_is_order_independent(self) -> None:
        assert dd.sha256_hex({"a": 1, "b": 2}) == dd.sha256_hex({"b": 2, "a": 1})

    def test_evidence_hash_optional(self) -> None:
        assert dd.new_dossier(tool="t", verdict="PROCEED", request="x").evidence_hash is None
        d = dd.new_dossier(tool="t", verdict="PROCEED", request="x", evidence="result")
        assert d.evidence_hash == dd.sha256_hex("result")


class TestSignVerify:
    def test_roundtrip_verifies(self, home: Path) -> None:
        key = _key(home)
        d = dd.new_dossier(tool="sys_os_shell", verdict=dd.VERDICT_HOLD, request={"cmd": "x"})
        signed = dd.sign_dossier(d, key)
        assert dd.verify_dossier(signed) is True

    def test_envelope_roundtrips_through_json(self, home: Path) -> None:
        key = _key(home)
        d = dd.new_dossier(
            tool="t",
            verdict=dd.VERDICT_PROCEED,
            request="r",
            reason_codes=("A", "B"),
            policy_id="p1",
            approver="user@example",
            execution_context={"session": "s1"},
        )
        signed = dd.sign_dossier(d, key)
        env = json.loads(json.dumps(signed.to_envelope()))
        restored = dd.signed_dossier_from_envelope(env)
        assert dd.verify_dossier(restored) is True
        assert restored.dossier == d

    def test_tampered_field_fails(self, home: Path) -> None:
        key = _key(home)
        d = dd.new_dossier(tool="t", verdict=dd.VERDICT_HOLD, request="r")
        signed = dd.sign_dossier(d, key)
        forged = dataclasses.replace(signed, dossier=dataclasses.replace(d, verdict="PROCEED"))
        assert dd.verify_dossier(forged) is False

    def test_tampered_reason_codes_fail(self, home: Path) -> None:
        key = _key(home)
        d = dd.new_dossier(tool="t", verdict="BLOCK", request="r", reason_codes=("ORIG",))
        signed = dd.sign_dossier(d, key)
        forged = dataclasses.replace(
            signed, dossier=dataclasses.replace(d, reason_codes=("INJECTED",))
        )
        assert dd.verify_dossier(forged) is False

    def test_tampered_signature_fails(self, home: Path) -> None:
        key = _key(home)
        d = dd.new_dossier(tool="t", verdict="HOLD", request="r")
        signed = dd.sign_dossier(d, key)
        bad = dataclasses.replace(signed, signature_b64=dd.base64.b64encode(b"\x00" * 64).decode())
        assert dd.verify_dossier(bad) is False

    def test_swapped_public_key_fails(self, home: Path, tmp_path: Path) -> None:
        key = _key(home)
        d = dd.new_dossier(tool="t", verdict="HOLD", request="r")
        signed = dd.sign_dossier(d, key)
        other = dd.Ed25519PrivateKey.generate()
        attacker_pub = dd._public_key_b64(other)
        # Replacing the embedded key without a matching signature must fail.
        forged = dataclasses.replace(signed, public_key_b64=attacker_pub)
        assert dd.verify_dossier(forged) is False

    def test_trusted_key_mismatch_fails(self, home: Path) -> None:
        key = _key(home)
        d = dd.new_dossier(tool="t", verdict="HOLD", request="r")
        signed = dd.sign_dossier(d, key)
        assert dd.verify_dossier(signed, trusted_public_key_b64="not-the-key") is False
        assert dd.verify_dossier(signed, trusted_public_key_b64=signed.public_key_b64) is True


class TestKeyPersistence:
    def test_key_created_once_and_reused(self, home: Path) -> None:
        k1 = dd.load_or_create_signing_key()
        assert dd.default_key_path().exists()
        k2 = dd.load_or_create_signing_key()
        assert dd._public_key_b64(k1) == dd._public_key_b64(k2)

    def test_key_id_stable(self, home: Path) -> None:
        key = _key(home)
        s1 = dd.sign_dossier(dd.new_dossier(tool="t", verdict="HOLD", request="a"), key)
        s2 = dd.sign_dossier(dd.new_dossier(tool="t", verdict="HOLD", request="b"), key)
        assert s1.key_id == s2.key_id


class TestLedger:
    def test_append_only_accumulates(self, home: Path) -> None:
        signed = dd.record_decision(tool="t", verdict="HOLD", request="one")
        dd.record_decision(tool="t", verdict="PROCEED", request="two")
        lines = dd.default_ledger_path().read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2
        first = dd.signed_dossier_from_envelope(json.loads(lines[0]))
        assert dd.verify_dossier(first) is True
        assert first.dossier.evaluation_id == signed.dossier.evaluation_id

    def test_record_decision_signs_and_appends(self, home: Path) -> None:
        signed = dd.record_decision(
            tool="sys_os_shell",
            verdict=dd.VERDICT_HOLD,
            request={"cmd": "deploy"},
            reason_codes=("high_blast_radius",),
            policy_id="shell-guard",
            approver="op@example",
        )
        assert dd.verify_dossier(signed) is True
        assert signed.dossier.approver == "op@example"
        assert dd.default_ledger_path().exists()
