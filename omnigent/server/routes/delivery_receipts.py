"""Routes for durable delivery receipts (FS-OMNI-11).

One POST evaluates a candidate/review/target triple through the pure
FS-OMNI-10 delivery gate
(:mod:`omnigent.orchestration.artifact_bound_delivery_gate`) and
persists the decision as an append-only
:class:`omnigent.entities.DeliveryReceipt` under the parent session.
Identity is server-resolved: the implementer and reviewer are named by
child session id only, and their agent/model/provider fields are read
from the server's own conversation records. Candidate artifacts,
self-check evidence, review content (including verdict), and target
digest are requester-reported; this route does not read the referenced
evidence or independently observe either workspace tree.

The receipt is a report, not an actuator: ``READY_FOR_HUMAN_MERGE``
means the pure gate passed for the submitted facts, not that the server
attested those facts or that a merge occurred. A human must verify every
input whose response provenance flag is false. Nothing here mutates a
worktree or updates/deletes a persisted receipt; replaying the same
request returns the original decision unchanged.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from omnigent.db.utils import now_epoch_us
from omnigent.entities import Conversation, DeliveryReceipt
from omnigent.entities.delivery_receipt import (
    PROVIDER_NOT_INDEPENDENT,
    PROVIDER_UNRESOLVED,
    compute_request_fingerprint,
    provider_family,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.orchestration.artifact_bound_delivery_gate import (
    NOT_READY,
    READY_FOR_HUMAN_MERGE,
    ArtifactRef,
    CandidateReceipt,
    EvidenceRef,
    ReviewReceipt,
    TargetSnapshot,
    evaluate_delivery,
)
from omnigent.orchestration.evidence_tier import SELF_REPORTED, EvidenceItem, grade_evidence
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ, AuthProvider
from omnigent.server.routes._auth_helpers import (
    attribution_user,
    get_user_id,
    require_access,
)
from omnigent.server.routes._errors import session_not_found
from omnigent.stores import ConversationStore
from omnigent.stores.agent_store import AgentStore
from omnigent.stores.delivery_receipt_store import DeliveryReceiptStore
from omnigent.stores.permission_store import PermissionStore

# Shape gate for every top-level digest field: 64 lowercase hex chars.
# Artifact-level digests are deliberately NOT shape-gated here — the
# delivery gate itself reports MALFORMED_ARTIFACT_SHA256 and digest
# mismatches, and those refusals must land as persisted NOT_READY
# receipts, not as rejected requests.
_SHA256_PATTERN = r"^[0-9a-f]{64}$"


class ArtifactRefModel(BaseModel):
    """One artifact of the candidate set, as submitted."""

    path: str = Field(max_length=4096)
    sha256: str = Field(max_length=128)
    size_bytes: int


class EvidenceRefModel(BaseModel):
    """Pointer to self-check or review evidence, as submitted."""

    kind: str = Field(max_length=64)
    reference: str = Field(max_length=2048)
    succeeded: bool


class ReviewSubmission(BaseModel):
    """Requester-submitted review content attributed to a reviewer child."""

    reviewed_candidate_digest: str = Field(pattern=_SHA256_PATTERN)
    reviewed_target_digest: str = Field(pattern=_SHA256_PATTERN)
    verdict: str = Field(max_length=64)
    review_evidence: EvidenceRefModel
    pre_tree_digest: str = Field(pattern=_SHA256_PATTERN)
    post_tree_digest: str = Field(pattern=_SHA256_PATTERN)


class CreateDeliveryReceiptRequest(BaseModel):
    """Request body for ``POST /sessions/{session_id}/delivery-receipts``."""

    implementer_conversation_id: str = Field(max_length=64)
    reviewer_conversation_id: str = Field(max_length=64)
    artifacts: list[ArtifactRefModel] = Field(max_length=1024)
    candidate_digest: str = Field(pattern=_SHA256_PATTERN)
    self_check_evidence: EvidenceRefModel
    review: ReviewSubmission
    current_target_digest: str = Field(
        pattern=_SHA256_PATTERN,
        description=(
            "Requester-reported merge-target digest; the server does not "
            "independently observe the target tree."
        ),
    )


_logger = logging.getLogger(__name__)


def _receipt_evidence_grade(
    receipt: DeliveryReceipt, evidence: EvidenceRef, subject_session_id: str
) -> dict[str, Any]:
    """Grade persisted submissions without treating resolved identity as observation.

    A requester supplies both evidence pointers. Even a kind named
    FRAMEWORK_RUN or INDEPENDENT_REVIEW does not prove either execution.
    The parent is the submitting actor; the child is only the named subject.
    """
    grade = grade_evidence(
        EvidenceItem(
            kind=SELF_REPORTED,
            actor=receipt.parent_conversation_id,
            artifact=evidence.reference,
        ),
        producer=receipt.implementer_conversation_id,
        producer_family=receipt.implementer_provider or "",
    )
    return {
        "tier": grade.tier,
        "reason_codes": list(grade.reason_codes),
        "observed": False,
        "subject_session_id": subject_session_id,
    }


def _receipt_json(receipt: DeliveryReceipt) -> dict[str, Any]:
    return {
        "id": receipt.id,
        "object": "delivery.receipt",
        "session_id": receipt.parent_conversation_id,
        "implementer": {
            "conversation_id": receipt.implementer_conversation_id,
            "agent": receipt.implementer_agent,
            "model": receipt.implementer_model,
            "provider": receipt.implementer_provider,
        },
        "reviewer": {
            "conversation_id": receipt.reviewer_conversation_id,
            "agent": receipt.reviewer_agent,
            "model": receipt.reviewer_model,
            "provider": receipt.reviewer_provider,
        },
        "outcome": receipt.outcome,
        "reason_codes": list(receipt.reason_codes),
        "candidate_digest": receipt.candidate_digest,
        "reviewed_candidate_digest": receipt.reviewed_candidate_digest,
        "reviewed_target_digest": receipt.reviewed_target_digest,
        "current_target_digest": receipt.current_target_digest,
        "target_digest_observed": False,
        "review_submission_observed": False,
        "self_check_evidence_observed": False,
        "artifacts_observed": False,
        "evidence_grades": {
            "self_check": _receipt_evidence_grade(
                receipt, receipt.self_check_evidence, receipt.implementer_conversation_id
            ),
            "review": _receipt_evidence_grade(
                receipt, receipt.review_evidence, receipt.reviewer_conversation_id
            ),
        },
        "verdict": receipt.verdict,
        "artifacts": [
            {"path": item.path, "sha256": item.sha256, "size_bytes": item.size_bytes}
            for item in receipt.artifacts
        ],
        "self_check_evidence": {
            "kind": receipt.self_check_evidence.kind,
            "reference": receipt.self_check_evidence.reference,
            "succeeded": receipt.self_check_evidence.succeeded,
        },
        "review_evidence": {
            "kind": receipt.review_evidence.kind,
            "reference": receipt.review_evidence.reference,
            "succeeded": receipt.review_evidence.succeeded,
        },
        "pre_tree_digest": receipt.pre_tree_digest,
        "post_tree_digest": receipt.post_tree_digest,
        "request_fingerprint": receipt.request_fingerprint,
        "created_at": receipt.created_at,
        "created_by": receipt.created_by,
    }


def resolve_child_model(
    child: Conversation,
    *,
    agent_store: AgentStore | None,
    agent_cache: AgentCache | None,
) -> tuple[str | None, str | None]:
    """Resolve the model a child session runs, and the family it belongs to.

    ``reported_model`` is written only by native-terminal forwarders
    (``external_model_change``); an in-process or ACP worker never reports,
    so on the live server both receipts ever recorded had ``NULL`` models,
    ``PROVIDER_UNRESOLVED`` / ``REVIEWER_PROVIDER_MISSING`` — and the gate
    could not say READY for any non-native pair, whatever the review said.
    The resolution order here is the order of evidence quality:

    1. ``reported_model`` — what the harness itself said it runs;
    2. ``model_override`` — what the dispatch pinned on the child row;
    3. the sub-agent's declared ``executor.model`` in the parent's spec;
    4. failing a model, the child's declared harness id, which
       :func:`provider_family` can still classify when it names a vendor
       (``kimi-native``, ``codex-native``…).

    :param child: The child conversation.
    :param agent_store: Store to resolve the child's agent bundle, or ``None``.
    :param agent_cache: Cache that loads the bundle's spec, or ``None``.
    :returns: ``(model_id, provider_family)``; either may be ``None`` when
        nothing on record classifies the child. ``None`` still means
        "cannot prove independence" — fail closed, as before.
    """
    model = child.reported_model or child.model_override
    harness: str | None = child.harness_override
    if (model is None or harness is None) and child.sub_agent_name and child.agent_id:
        sub_spec = _load_sub_agent_spec(
            child.agent_id, child.sub_agent_name, agent_store=agent_store, agent_cache=agent_cache
        )
        if sub_spec is not None:
            executor = getattr(sub_spec, "executor", None)
            spec_model = getattr(executor, "model", None)
            if model is None and isinstance(spec_model, str) and spec_model:
                model = spec_model
            if harness is None:
                from omnigent.model_catalog import spec_harness

                harness = spec_harness(sub_spec)
    family = provider_family(model)
    if family is None and harness:
        family = provider_family(harness)
    return model, family


def _load_sub_agent_spec(
    agent_id: str,
    sub_agent_name: str,
    *,
    agent_store: AgentStore | None,
    agent_cache: AgentCache | None,
) -> Any | None:
    """Best-effort lookup of a named sub-agent in the agent's bundle.

    :param agent_id: The agent that owns the bundle.
    :param sub_agent_name: The sub-agent to find.
    :param agent_store: Store to resolve the bundle location, or ``None``.
    :param agent_cache: Loader for the bundle, or ``None``.
    :returns: The sub-agent spec, or ``None`` when anything along the way
        is missing — an unreadable bundle must not turn a receipt into a 500.
    """
    if agent_store is None or agent_cache is None:
        return None
    try:
        agent = agent_store.get(agent_id)
        if agent is None:
            return None
        loaded = agent_cache.load(
            agent.id, agent.bundle_location, expand_env=agent.session_id is None
        )
    except Exception:  # noqa: BLE001 — provenance lookup is best-effort by contract
        _logger.debug("delivery receipt: sub-agent spec unavailable for %s", agent_id)
        return None
    for sub in getattr(loaded.spec, "sub_agents", None) or []:
        if getattr(sub, "name", None) == sub_agent_name:
            return sub
    return None


def create_delivery_receipts_router(
    store: DeliveryReceiptStore,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    agent_store: AgentStore | None = None,
    agent_cache: AgentCache | None = None,
) -> APIRouter:
    """Build the delivery receipts router.

    All routes are scoped to ``/sessions/{session_id}/delivery-receipts``.
    When ``permission_store`` is provided (multi-user mode), the POST
    requires ``LEVEL_EDIT`` on the parent session and the reads require
    ``LEVEL_READ``, matching the comments router's enforcement.

    :param store: The shared :class:`DeliveryReceiptStore` instance.
    :param conversation_store: Conversation store used to resolve the
        parent session and both child sessions server-side.
    :param auth_provider: Auth provider used to identify the requesting
        user. ``None`` in single-user mode (no attribution stored).
    :param permission_store: Permission store used to check
        session-level access grants. ``None`` disables permission
        enforcement.
    :param agent_store: Store used to resolve a child's sub-agent spec when
        the harness never reported a model (see :func:`resolve_child_model`).
    :param agent_cache: Loader for that spec. Both optional: without them
        resolution stops at the child row.
    :returns: A configured :class:`APIRouter`.
    """
    router = APIRouter()

    async def _require_session_access(user_id: str | None, session_id: str, level: int) -> None:
        """Require access and a real parent session.

        :param user_id: The authenticated caller, or the single-user sentinel.
        :param session_id: The parent session, e.g. ``"conv_abc123"``.
        :param level: Required permission level for auth-enabled servers.
        :raises OmnigentError: 404 when the session does not exist, or the
            auth helper's 401/403/404 when permission enforcement is active.
        """
        if permission_store is not None:
            await require_access(user_id, session_id, level, permission_store, conversation_store)
        conversation = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conversation is None:
            raise session_not_found()

    async def _resolve_direct_child(session_id: str, child_id: str, role: str) -> Conversation:
        """Resolve one child session and prove it belongs to the parent.

        :param session_id: The parent session id.
        :param child_id: The child session id named by the request.
        :param role: ``"implementer"`` or ``"reviewer"`` — used only in
            error messages.
        :returns: The child's server-side conversation record.
        :raises OmnigentError: 404 when the child does not exist;
            ``invalid_input`` when it exists but is not a direct child
            of ``session_id``.
        """
        child = await asyncio.to_thread(conversation_store.get_conversation, child_id)
        if child is None:
            raise OmnigentError(f"{role.capitalize()} session not found", code=ErrorCode.NOT_FOUND)
        if child.parent_conversation_id != session_id:
            raise OmnigentError(
                f"{role.capitalize()} session is not a direct child of this session",
                code=ErrorCode.INVALID_INPUT,
            )
        return child

    @router.post("/sessions/{session_id}/delivery-receipts")
    async def create_delivery_receipt(
        request: Request,
        session_id: str,
        body: CreateDeliveryReceiptRequest,
    ) -> dict[str, Any]:
        """Evaluate a delivery and persist the decision as a receipt.

        Requires ``LEVEL_EDIT`` on the parent session in multi-user
        mode. The evaluation itself never fails a well-shaped request:
        every gate refusal — digest mismatch, unapproved review, target
        drift — is persisted as a ``NOT_READY`` receipt and returned
        with 200, because the refusal IS the durable evidence this
        vertical exists to keep. Only structural errors (unknown
        sessions, children of a different parent, malformed shapes)
        are HTTP errors, since they leave nothing truthful to record.

        :param request: The incoming request, used to extract the user identity.
        :param session_id: The parent session, e.g. ``"conv_abc123"``.
        :param body: The candidate/review/target submission.
        :returns: The persisted receipt plus ``"replayed"`` — ``True``
            when an identical request had already been persisted and
            the stored decision was returned instead of a new one.
        :raises OmnigentError: 401/403/404 for auth failures, 404 for
            unknown sessions, ``invalid_input`` for non-child sessions.
        """
        user_id = get_user_id(request, auth_provider)
        await _require_session_access(user_id, session_id, LEVEL_EDIT)
        implementer = await _resolve_direct_child(
            session_id, body.implementer_conversation_id, "implementer"
        )
        reviewer = await _resolve_direct_child(
            session_id, body.reviewer_conversation_id, "reviewer"
        )

        implementer_model, implementer_provider = resolve_child_model(
            implementer, agent_store=agent_store, agent_cache=agent_cache
        )
        reviewer_model, reviewer_provider = resolve_child_model(
            reviewer, agent_store=agent_store, agent_cache=agent_cache
        )

        artifacts = tuple(
            ArtifactRef(path=item.path, sha256=item.sha256, size_bytes=item.size_bytes)
            for item in body.artifacts
        )
        decision = evaluate_delivery(
            CandidateReceipt(
                artifacts=artifacts,
                candidate_digest=body.candidate_digest,
                # Identity is the server-resolved child session id, not a
                # caller-supplied name: the same durable id the transcript,
                # labels, and spawn tree already hang off.
                author_identity=implementer.id,
                self_check_evidence=EvidenceRef(
                    kind=body.self_check_evidence.kind,
                    reference=body.self_check_evidence.reference,
                    succeeded=body.self_check_evidence.succeeded,
                ),
            ),
            ReviewReceipt(
                reviewed_candidate_digest=body.review.reviewed_candidate_digest,
                reviewed_target_digest=body.review.reviewed_target_digest,
                verdict=body.review.verdict,
                reviewer_identity=reviewer.id,
                reviewer_provider=reviewer_provider or "",
                review_evidence=EvidenceRef(
                    kind=body.review.review_evidence.kind,
                    reference=body.review.review_evidence.reference,
                    succeeded=body.review.review_evidence.succeeded,
                ),
                pre_tree_digest=body.review.pre_tree_digest,
                post_tree_digest=body.review.post_tree_digest,
            ),
            TargetSnapshot(current_target_digest=body.current_target_digest),
        )

        # Vertical-level independence checks, appended after the gate's
        # codes. The reviewer's unresolved provider is already the gate's
        # REVIEWER_PROVIDER_MISSING; the implementer's has no gate
        # counterpart, so it fails closed here.
        vertical_codes: list[str] = []
        if implementer_provider is None:
            vertical_codes.append(PROVIDER_UNRESOLVED)
        if (
            implementer_provider is not None
            and reviewer_provider is not None
            and implementer_provider == reviewer_provider
        ):
            vertical_codes.append(PROVIDER_NOT_INDEPENDENT)

        reason_codes = tuple(decision.reason_codes) + tuple(vertical_codes)
        outcome = (
            READY_FOR_HUMAN_MERGE
            if decision.outcome == READY_FOR_HUMAN_MERGE and not reason_codes
            else NOT_READY
        )

        fingerprint = compute_request_fingerprint(
            parent_conversation_id=session_id,
            implementer_conversation_id=body.implementer_conversation_id,
            reviewer_conversation_id=body.reviewer_conversation_id,
            implementer_model=implementer_model,
            reviewer_model=reviewer_model,
            implementer_provider=implementer_provider,
            reviewer_provider=reviewer_provider,
            artifacts=[item.model_dump() for item in body.artifacts],
            candidate_digest=body.candidate_digest,
            self_check_evidence=body.self_check_evidence.model_dump(),
            review=body.review.model_dump(),
            current_target_digest=body.current_target_digest,
        )
        receipt = DeliveryReceipt(
            id=uuid.uuid4().hex,
            parent_conversation_id=session_id,
            implementer_conversation_id=implementer.id,
            reviewer_conversation_id=reviewer.id,
            implementer_agent=implementer.sub_agent_name,
            reviewer_agent=reviewer.sub_agent_name,
            implementer_model=implementer_model,
            reviewer_model=reviewer_model,
            implementer_provider=implementer_provider,
            reviewer_provider=reviewer_provider,
            outcome=outcome,
            reason_codes=reason_codes,
            candidate_digest=body.candidate_digest,
            reviewed_candidate_digest=body.review.reviewed_candidate_digest,
            reviewed_target_digest=body.review.reviewed_target_digest,
            current_target_digest=body.current_target_digest,
            verdict=body.review.verdict,
            artifacts=artifacts,
            self_check_evidence=EvidenceRef(
                kind=body.self_check_evidence.kind,
                reference=body.self_check_evidence.reference,
                succeeded=body.self_check_evidence.succeeded,
            ),
            review_evidence=EvidenceRef(
                kind=body.review.review_evidence.kind,
                reference=body.review.review_evidence.reference,
                succeeded=body.review.review_evidence.succeeded,
            ),
            pre_tree_digest=body.review.pre_tree_digest,
            post_tree_digest=body.review.post_tree_digest,
            request_fingerprint=fingerprint,
            created_at=now_epoch_us() // 1_000_000,
            created_by=attribution_user(user_id),
        )
        stored, created = await asyncio.to_thread(store.add, receipt)
        return {**_receipt_json(stored), "replayed": not created}

    @router.get("/sessions/{session_id}/delivery-receipts")
    async def list_delivery_receipts(request: Request, session_id: str) -> dict[str, Any]:
        """List receipts recorded under a session, oldest first.

        Requires ``LEVEL_READ`` on the session in multi-user mode.

        :param request: The incoming request, used to extract the user identity.
        :param session_id: The parent session, e.g. ``"conv_abc123"``.
        :returns: ``{"object": "list", "data": [...]}``.
        :raises OmnigentError: 401/403/404 if the user lacks read permission.
        """
        user_id = get_user_id(request, auth_provider)
        await _require_session_access(user_id, session_id, LEVEL_READ)
        receipts = await asyncio.to_thread(store.list_for_parent, session_id)
        return {"object": "list", "data": [_receipt_json(item) for item in receipts]}

    @router.get("/sessions/{session_id}/delivery-receipts/{receipt_id}")
    async def get_delivery_receipt(
        request: Request, session_id: str, receipt_id: str
    ) -> dict[str, Any]:
        """Fetch one receipt, scoped to its session.

        Requires ``LEVEL_READ`` on the session in multi-user mode.

        :param request: The incoming request, used to extract the user identity.
        :param session_id: The parent session the receipt must belong to.
        :param receipt_id: The receipt id, e.g. ``"a1b2c3d4..."``.
        :returns: The receipt as a serialized dict.
        :raises OmnigentError: 404 when no such receipt exists under this
            session; 401/403/404 for auth failures.
        """
        user_id = get_user_id(request, auth_provider)
        await _require_session_access(user_id, session_id, LEVEL_READ)
        receipt = await asyncio.to_thread(store.get, receipt_id, session_id)
        if receipt is None:
            raise OmnigentError("Delivery receipt not found", code=ErrorCode.NOT_FOUND)
        return _receipt_json(receipt)

    return router
