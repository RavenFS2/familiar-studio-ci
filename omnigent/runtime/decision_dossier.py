"""Signed Decision Dossiers — a tamper-evident record of consequential actions.

The concept is taken from decionis/docker (Apache-2.0): every consequential
agent action that policy evaluates produces a signed, independently-verifiable
*dossier* recording what was requested, which policy fired with what verdict,
who approved it, and when. FS already has policies and human-in-the-loop
approval, but no cryptographically signed, exportable trail of *why* an agent
was authorized. This module is that trail.

A dossier is a small set of payload fields (:class:`DecisionDossier`). Signing
canonicalises the payload to deterministic JSON, hashes nothing extra, and
signs it with an Ed25519 key held locally under the omnigent config home; the
public key travels inside the signed envelope so anyone can verify a dossier
without the private key. Any change to a signed field makes verification fail —
that is the whole point. Signed envelopes append to a JSONL ledger.

This module is self-contained: it does not touch the policy runtime. Wiring a
dossier emission at the policy-decision seam is a separate, gated step.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

_ALG = "ed25519"

# Canonical verdict vocabulary (decionis: PROCEED / HOLD / BLOCK). FS policy
# outcomes map onto these — allow → PROCEED, ask → HOLD, deny → BLOCK — so a
# dossier reads the same whichever subsystem produced it.
VERDICT_PROCEED = "PROCEED"
VERDICT_HOLD = "HOLD"
VERDICT_BLOCK = "BLOCK"

_POLICY_OUTCOME_TO_VERDICT = {
    "allow": VERDICT_PROCEED,
    "proceed": VERDICT_PROCEED,
    "ask": VERDICT_HOLD,
    "hold": VERDICT_HOLD,
    "deny": VERDICT_BLOCK,
    "block": VERDICT_BLOCK,
}


def verdict_from_policy_outcome(outcome: str) -> str:
    """Map an FS policy outcome (``allow``/``ask``/``deny``) to a verdict.

    :param outcome: The policy outcome, case-insensitive.
    :returns: One of :data:`VERDICT_PROCEED` / :data:`VERDICT_HOLD` /
        :data:`VERDICT_BLOCK`.
    :raises ValueError: If *outcome* is not a recognised policy outcome.
    """
    verdict = _POLICY_OUTCOME_TO_VERDICT.get(outcome.strip().lower())
    if verdict is None:
        raise ValueError(f"unrecognised policy outcome: {outcome!r}")
    return verdict


def sha256_hex(payload: object) -> str:
    """Return the hex SHA-256 of *payload*.

    Strings and bytes hash directly; anything else is canonicalised to JSON
    first (sorted keys, no incidental whitespace) so the hash is stable across
    dict orderings.

    :param payload: The value to hash.
    :returns: 64-char lowercase hex digest.
    """
    if isinstance(payload, bytes):
        data = payload
    elif isinstance(payload, str):
        data = payload.encode("utf-8")
    else:
        data = _canonical_json(payload).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _canonical_json(value: object) -> str:
    """Deterministic JSON: sorted keys, compact separators, non-ASCII kept."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


@dataclass(frozen=True)
class DecisionDossier:
    """The signed payload for one consequential-action decision.

    :param evaluation_id: Stable id for this evaluation (a uuid4 hex by
        default via :func:`new_dossier`).
    :param created_at: Epoch seconds when the dossier was created.
    :param tool: The tool/action name evaluated, e.g. ``"sys_os_shell"``.
    :param verdict: :data:`VERDICT_PROCEED` / :data:`VERDICT_HOLD` /
        :data:`VERDICT_BLOCK`.
    :param request_hash: SHA-256 hex of the canonical request (arguments),
        so the dossier commits to *what* was requested without storing it raw.
    :param reason_codes: Machine-readable reasons the verdict was reached.
    :param policy_id: The policy that produced the verdict, if any.
    :param policy_version: The policy registry version/hash, if any.
    :param approver: Identity of the human approver for a HOLD that was
        granted, else ``None``.
    :param execution_context: Small non-sensitive context (session id, host,
        workspace) — never secrets or raw arguments.
    :param evidence_hash: Optional SHA-256 of external evidence (e.g. a tool
        result), committing to it without storing it.
    """

    evaluation_id: str
    created_at: int
    tool: str
    verdict: str
    request_hash: str
    reason_codes: tuple[str, ...] = ()
    policy_id: str | None = None
    policy_version: str | None = None
    approver: str | None = None
    execution_context: dict[str, Any] = field(default_factory=dict)
    evidence_hash: str | None = None

    def to_payload(self) -> dict[str, Any]:
        """Return the dossier as a plain dict (reason_codes as a list)."""
        payload = asdict(self)
        payload["reason_codes"] = list(self.reason_codes)
        return payload

    def canonical_bytes(self) -> bytes:
        """Deterministic bytes that the signature commits to."""
        return _canonical_json(self.to_payload()).encode("utf-8")


def new_dossier(
    *,
    tool: str,
    verdict: str,
    request: object,
    reason_codes: tuple[str, ...] = (),
    policy_id: str | None = None,
    policy_version: str | None = None,
    approver: str | None = None,
    execution_context: dict[str, Any] | None = None,
    evidence: object | None = None,
    now: int | None = None,
) -> DecisionDossier:
    """Build a :class:`DecisionDossier`, hashing the request and evidence.

    :param request: The raw request (arguments); stored only as its SHA-256.
    :param evidence: Optional external evidence; stored only as its SHA-256.
    :param now: Epoch seconds override for deterministic tests.
    :returns: An unsigned dossier.
    """
    return DecisionDossier(
        evaluation_id=uuid.uuid4().hex,
        created_at=int(time.time()) if now is None else now,
        tool=tool,
        verdict=verdict,
        request_hash=sha256_hex(request),
        reason_codes=tuple(reason_codes),
        policy_id=policy_id,
        policy_version=policy_version,
        approver=approver,
        execution_context=dict(execution_context or {}),
        evidence_hash=None if evidence is None else sha256_hex(evidence),
    )


@dataclass(frozen=True)
class SignedDossier:
    """A dossier plus its Ed25519 signature and the public key to verify it."""

    dossier: DecisionDossier
    signature_b64: str
    public_key_b64: str
    key_id: str
    alg: str = _ALG

    def to_envelope(self) -> dict[str, Any]:
        """The JSON envelope written to the ledger and shared for verification."""
        return {
            "dossier": self.dossier.to_payload(),
            "signature": self.signature_b64,
            "public_key": self.public_key_b64,
            "key_id": self.key_id,
            "alg": self.alg,
        }


def _config_home() -> Path:
    """Omnigent config home, honouring ``$OMNIGENT_CONFIG_HOME`` for tests."""
    override = os.environ.get("OMNIGENT_CONFIG_HOME")
    return Path(override) if override else Path.home() / ".omnigent"


def _dossier_dir() -> Path:
    return _config_home() / "decision_dossier"


def default_key_path() -> Path:
    """Path to the Ed25519 signing key (PKCS8 PEM, ``0600``)."""
    return _dossier_dir() / "signing_key.pem"


def default_ledger_path() -> Path:
    """Path to the append-only JSONL dossier ledger."""
    return _dossier_dir() / "dossiers.jsonl"


def load_or_create_signing_key(path: Path | None = None) -> Ed25519PrivateKey:
    """Load the signing key, generating and persisting one on first use.

    The private key is written PKCS8 PEM with ``0600`` permissions. A missing
    parent directory is created ``0700``.

    :param path: Key path; defaults to :func:`default_key_path`.
    :returns: The Ed25519 private key.
    """
    key_path = path or default_key_path()
    if key_path.exists():
        return _load_private_key(key_path.read_bytes())
    key = Ed25519PrivateKey.generate()
    key_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    # Write then tighten perms; on POSIX a 0600 key must not be world-readable
    # even briefly, so create with a restrictive umask-independent chmod.
    key_path.write_bytes(pem)
    # Windows and some filesystems don't support chmod bits; the key still
    # lives under the user's config home. Best-effort, never fatal.
    with contextlib.suppress(OSError):
        os.chmod(key_path, 0o600)
    return key


def _load_private_key(pem: bytes) -> Ed25519PrivateKey:
    key = serialization.load_pem_private_key(pem, password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("signing key is not an Ed25519 private key")
    return key


def _public_key_b64(private_key: Ed25519PrivateKey) -> str:
    raw = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return base64.b64encode(raw).decode("ascii")


def _key_id(public_key_b64: str) -> str:
    """Short stable id for a public key: first 16 hex of its SHA-256."""
    return sha256_hex(base64.b64decode(public_key_b64))[:16]


def sign_dossier(dossier: DecisionDossier, private_key: Ed25519PrivateKey) -> SignedDossier:
    """Sign a dossier with *private_key* and embed the public key for verify.

    :param dossier: The unsigned dossier.
    :param private_key: The Ed25519 signing key.
    :returns: The signed envelope.
    """
    signature = private_key.sign(dossier.canonical_bytes())
    pub_b64 = _public_key_b64(private_key)
    return SignedDossier(
        dossier=dossier,
        signature_b64=base64.b64encode(signature).decode("ascii"),
        public_key_b64=pub_b64,
        key_id=_key_id(pub_b64),
    )


def verify_dossier(signed: SignedDossier, *, trusted_public_key_b64: str | None = None) -> bool:
    """Verify a signed dossier's Ed25519 signature over its canonical payload.

    Any tampering with a dossier field, the signature, or the public key makes
    this return ``False``. Pass ``trusted_public_key_b64`` to also require the
    envelope's key to equal a key you trust — otherwise verification only
    proves internal consistency (the envelope is self-certifying but says
    nothing about *whose* key signed it).

    :param signed: The signed envelope.
    :param trusted_public_key_b64: Optional expected public key (base64 raw).
    :returns: ``True`` iff the signature verifies (and matches the trusted key
        when given).
    """
    if trusted_public_key_b64 is not None and signed.public_key_b64 != trusted_public_key_b64:
        return False
    try:
        public_raw = base64.b64decode(signed.public_key_b64)
        signature = base64.b64decode(signed.signature_b64)
    except (ValueError, TypeError):
        return False
    try:
        public_key = Ed25519PublicKey.from_public_bytes(public_raw)
        public_key.verify(signature, signed.dossier.canonical_bytes())
    except (InvalidSignature, ValueError):
        return False
    return True


def signed_dossier_from_envelope(envelope: dict[str, Any]) -> SignedDossier:
    """Reconstruct a :class:`SignedDossier` from a ledger/JSON envelope."""
    d = envelope["dossier"]
    dossier = DecisionDossier(
        evaluation_id=d["evaluation_id"],
        created_at=int(d["created_at"]),
        tool=d["tool"],
        verdict=d["verdict"],
        request_hash=d["request_hash"],
        reason_codes=tuple(d.get("reason_codes", ())),
        policy_id=d.get("policy_id"),
        policy_version=d.get("policy_version"),
        approver=d.get("approver"),
        execution_context=dict(d.get("execution_context", {})),
        evidence_hash=d.get("evidence_hash"),
    )
    return SignedDossier(
        dossier=dossier,
        signature_b64=envelope["signature"],
        public_key_b64=envelope["public_key"],
        key_id=envelope["key_id"],
        alg=envelope.get("alg", _ALG),
    )


def append_dossier(signed: SignedDossier, *, ledger_path: Path | None = None) -> Path:
    """Append a signed dossier to the JSONL ledger (append-only).

    :param signed: The signed envelope.
    :param ledger_path: Ledger path; defaults to :func:`default_ledger_path`.
    :returns: The ledger path written to.
    """
    path = ledger_path or default_ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    line = _canonical_json(signed.to_envelope())
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    return path


def record_decision(
    *,
    tool: str,
    verdict: str,
    request: object,
    reason_codes: tuple[str, ...] = (),
    policy_id: str | None = None,
    policy_version: str | None = None,
    approver: str | None = None,
    execution_context: dict[str, Any] | None = None,
    evidence: object | None = None,
    key_path: Path | None = None,
    ledger_path: Path | None = None,
    now: int | None = None,
) -> SignedDossier:
    """Build, sign, and append a dossier in one call.

    Convenience for the eventual policy-seam hook: everything a caller needs to
    turn a resolved decision into a persisted, signed dossier.

    :returns: The signed dossier that was appended.
    """
    dossier = new_dossier(
        tool=tool,
        verdict=verdict,
        request=request,
        reason_codes=reason_codes,
        policy_id=policy_id,
        policy_version=policy_version,
        approver=approver,
        execution_context=execution_context,
        evidence=evidence,
        now=now,
    )
    signed = sign_dossier(dossier, load_or_create_signing_key(key_path))
    append_dossier(signed, ledger_path=ledger_path)
    return signed
