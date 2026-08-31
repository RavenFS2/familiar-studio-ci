"""
FS-OMNI-11 ``DeliveryReceipt`` — the durable, append-only record of one
delivery-gate evaluation.

``omnigent.orchestration.artifact_bound_delivery_gate`` (FS-OMNI-10) is a
pure evaluator: it answers READY/NOT_READY and forgets. This entity is the
persistence half of that vertical: one row per evaluation, written once,
never updated, never deleted, so "the gate said READY for candidate X
against target Y, reviewed by Z" survives crashes, restarts, and later
target drift as evidence rather than as a claim.

Identity is server-resolved: ``implementer_conversation_id`` /
``reviewer_conversation_id`` must be direct child sessions of
``parent_conversation_id``, and the ``*_agent`` / ``*_model`` /
``*_provider`` fields are copied from the server's own conversation
records at evaluation time — never from the request body. The receipt is
a report, not an actuator: nothing in this module (or its store) merges,
pushes, or mutates a worktree.

Reason codes
------------

``reason_codes`` carries the gate's own codes (see
``artifact_bound_delivery_gate``) followed by the vertical-level codes
defined here, in this order:

1. :data:`PROVIDER_UNRESOLVED` — the implementer child has no
   server-reported model, so its provider family cannot be resolved.
   Fail-closed: an unresolvable provider blocks readiness. (The
   reviewer's missing provider is already reported by the gate's
   ``REVIEWER_PROVIDER_MISSING``.)
2. :data:`PROVIDER_NOT_INDEPENDENT` — implementer and reviewer resolve
   to the same provider family, so the review is not an independent
   second opinion.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from omnigent.orchestration.artifact_bound_delivery_gate import ArtifactRef, EvidenceRef

# ── Vertical-level reason codes (appended after the gate's codes) ────

PROVIDER_UNRESOLVED = "PROVIDER_UNRESOLVED"
PROVIDER_NOT_INDEPENDENT = "PROVIDER_NOT_INDEPENDENT"

# Canonical order for the vertical codes, mirroring the gate's fixed
# ordering discipline: the receipt's reason_codes are always gate codes
# (already ordered by the gate) followed by these, in this order.
VERTICAL_REASON_CODE_ORDER: tuple[str, ...] = (
    PROVIDER_UNRESOLVED,
    PROVIDER_NOT_INDEPENDENT,
)

# Domain separator for the request fingerprint. Bumping the version
# suffix is a deliberate breaking change to the replay-identity scheme.
_REQUEST_FINGERPRINT_DOMAIN = "omnigent.entities.delivery_receipt.request.v1"

# ── Provider family resolution ───────────────────────────────────────

# Ordered (token, family) rules. First substring hit wins, so "claude"
# is checked before the wire-compatibility families. Deliberately finer
# than model_catalog.model_family_token: that helper answers "which
# harness wire can serve this id" (where GLM and Kimi collapse into
# "openai"), while review independence needs the model VENDOR — a Kiro
# seat running GLM reviewing a Codex GPT diff IS a second opinion.
_PROVIDER_FAMILY_RULES: tuple[tuple[str, str], ...] = (
    ("claude", "claude"),
    ("gpt", "openai"),
    ("codex", "openai"),
    ("o1", "openai"),
    ("o3", "openai"),
    ("gemini", "gemini"),
    ("glm", "glm"),
    ("kimi", "kimi"),
    ("grok", "grok"),
    ("qwen", "qwen"),
    ("deepseek", "deepseek"),
)


def provider_family(model_id: str | None) -> str | None:
    """Resolve a reported model id to its vendor family, fail-closed.

    :param model_id: The model id a harness reported for a session,
        e.g. ``"claude-opus-4-8[1m]"`` or ``"databricks-gpt-5-5"``.
        ``None`` or empty when no report has arrived.
    :returns: A family token (``"claude"``, ``"openai"``, ``"gemini"``,
        ``"glm"``, ``"kimi"``, ``"grok"``, ``"qwen"``, ``"deepseek"``),
        or ``None`` when the id is missing or matches no rule — callers
        must treat ``None`` as "cannot prove independence".
    """
    if not model_id:
        return None
    lowered = model_id.lower()
    for token, family in _PROVIDER_FAMILY_RULES:
        if token in lowered:
            return family
    return None


# ── Request fingerprint (idempotent crash/restart replay) ────────────


def compute_request_fingerprint(
    *,
    parent_conversation_id: str,
    implementer_conversation_id: str,
    reviewer_conversation_id: str,
    artifacts: Sequence[Mapping[str, object]],
    candidate_digest: str,
    self_check_evidence: Mapping[str, object],
    review: Mapping[str, object],
    current_target_digest: str,
) -> str:
    """Derive the replay identity of one delivery-receipt request.

    A pure function of the CALLER-SUPPLIED request plus the parent
    session it targets — deliberately excluding everything the server
    resolves (agent names, models, providers) and everything
    nondeterministic (receipt id, timestamps), so the same request
    replayed after a crash or restart maps to the same stored receipt
    even if a child's ``reported_model`` changed in between.

    :param parent_conversation_id: The parent session the receipt is
        recorded under.
    :param implementer_conversation_id: The implementer child session id
        as supplied by the caller.
    :param reviewer_conversation_id: The reviewer child session id as
        supplied by the caller.
    :param artifacts: The candidate artifact set as plain mappings with
        ``path`` / ``sha256`` / ``size_bytes``. Order-insensitive: the
        fingerprint sorts by ``path`` (and the full mapping as a
        tiebreaker) before hashing.
    :param candidate_digest: The caller-declared aggregate digest.
    :param self_check_evidence: The self-check evidence mapping.
    :param review: The full review submission mapping (digests, verdict,
        evidence, tree digests).
    :param current_target_digest: The target digest observed at request
        time.
    :returns: 64 lowercase hex characters.
    """
    canonical = {
        "domain": _REQUEST_FINGERPRINT_DOMAIN,
        "parent_conversation_id": parent_conversation_id,
        "implementer_conversation_id": implementer_conversation_id,
        "reviewer_conversation_id": reviewer_conversation_id,
        "artifacts": sorted(
            (dict(artifact) for artifact in artifacts),
            key=lambda item: (str(item.get("path", "")), json.dumps(item, sort_keys=True)),
        ),
        "candidate_digest": candidate_digest,
        "self_check_evidence": dict(self_check_evidence),
        "review": dict(review),
        "current_target_digest": current_target_digest,
    }
    payload = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ── Entity ───────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class DeliveryReceipt:
    """One immutable delivery-gate evaluation, as persisted.

    :param id: Receipt id, bare 32-char uuid4 hex.
    :param parent_conversation_id: The parent session both children
        belong to; the receipt is listed under this session.
    :param implementer_conversation_id: Direct child session that
        produced the candidate. Used verbatim as the gate's
        ``author_identity``.
    :param reviewer_conversation_id: Direct child session that reviewed
        the candidate. Used verbatim as the gate's ``reviewer_identity``.
    :param implementer_agent: The implementer child's ``sub_agent_name``
        from the server's conversation record, or ``None`` when unset.
    :param reviewer_agent: The reviewer child's ``sub_agent_name``.
    :param implementer_model: The implementer child's ``reported_model``
        at evaluation time (server-resolved), or ``None`` when the
        harness never reported one.
    :param reviewer_model: The reviewer child's ``reported_model``.
    :param implementer_provider: :func:`provider_family` of
        ``implementer_model``; ``None`` when unresolved.
    :param reviewer_provider: :func:`provider_family` of
        ``reviewer_model``; ``None`` when unresolved.
    :param outcome: ``READY_FOR_HUMAN_MERGE`` or ``NOT_READY`` —
        the gate outcome demoted to ``NOT_READY`` whenever any
        vertical-level code is present. Immutable once persisted.
    :param reason_codes: Gate codes in gate order, then vertical codes
        in :data:`VERTICAL_REASON_CODE_ORDER`. Empty exactly when
        ``outcome`` is ``READY_FOR_HUMAN_MERGE``.
    :param candidate_digest: The caller-declared aggregate digest of
        ``artifacts`` (the gate recomputes and flags mismatch).
    :param reviewed_candidate_digest: The digest the reviewer evaluated.
    :param reviewed_target_digest: The target digest the reviewer
        expected the change to land on.
    :param current_target_digest: The target digest observed at request
        time; drift against ``reviewed_target_digest`` is persisted as a
        ``NOT_READY`` receipt with ``TARGET_DRIFT``.
    :param verdict: The reviewer's structured verdict as submitted
        (only exactly ``"APPROVE"`` approves; recorded verbatim).
    :param artifacts: The candidate artifact set, as submitted.
    :param self_check_evidence: Producer self-check evidence reference.
    :param review_evidence: Review evidence reference.
    :param pre_tree_digest: Workspace tree digest before the reviewer's
        read-only pass.
    :param post_tree_digest: Workspace tree digest after it.
    :param request_fingerprint: :func:`compute_request_fingerprint` of
        the originating request; unique per workspace, so an identical
        replay returns this receipt instead of appending a duplicate.
    :param created_at: Unix timestamp (seconds) when the receipt was
        persisted.
    :param created_by: Email of the requesting user, or ``None`` in
        single-user mode.
    """

    id: str
    parent_conversation_id: str
    implementer_conversation_id: str
    reviewer_conversation_id: str
    implementer_agent: str | None
    reviewer_agent: str | None
    implementer_model: str | None
    reviewer_model: str | None
    implementer_provider: str | None
    reviewer_provider: str | None
    outcome: str
    reason_codes: tuple[str, ...]
    candidate_digest: str
    reviewed_candidate_digest: str
    reviewed_target_digest: str
    current_target_digest: str
    verdict: str
    artifacts: tuple[ArtifactRef, ...]
    self_check_evidence: EvidenceRef
    review_evidence: EvidenceRef
    pre_tree_digest: str
    post_tree_digest: str
    request_fingerprint: str
    created_at: int
    created_by: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason_codes", tuple(self.reason_codes))
        object.__setattr__(self, "artifacts", tuple(self.artifacts))
