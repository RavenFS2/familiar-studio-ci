"""Validate delivery observations against the same task evidence as mission closure."""

import hashlib
import json
from typing import Any

from omnigent.orchestration.artifact_bound_delivery_gate import (
    ArtifactRef,
    compute_artifact_set_digest,
)
from omnigent.orchestration.task_evidence import verified_task_check

EVIDENCE_ROLES = ("self_check", "review", "target")
OBSERVATION_VERSION = 1


def delivery_checks(body: dict[str, Any], facts: dict[str, Any], parent: str) -> dict[str, Any]:
    refs = body.get("task_evidence")
    if not isinstance(refs, dict) or set(refs) != set(EVIDENCE_ROLES):
        raise ValueError("PLATFORM_EVIDENCE_REQUIRED")
    checks = {}
    owners = {
        "self_check": body["implementer_conversation_id"],
        "review": body["reviewer_conversation_id"],
        "target": parent,
    }
    for role in EVIDENCE_ROLES:
        ref = refs[role]
        if (
            not isinstance(ref, dict)
            or not isinstance(ref.get("task_id"), str)
            or ref["task_id"] not in facts
        ):
            raise ValueError("PLATFORM_EVIDENCE_REQUIRED")
        task, rows = facts[ref["task_id"]]
        checks[role] = verified_task_check(
            task,
            rows,
            ref,
            conversation_id=owners[role],
            kind="command" if role == "self_check" else "artifact",
        )
    recorded = checks["self_check"].get("detail", {}).get("artifacts")
    if not isinstance(recorded, list) or sorted(recorded, key=lambda x: x["path"]) != sorted(
        body["artifacts"], key=lambda x: x["path"]
    ):
        raise ValueError("SELF_CHECK_ARTIFACT_MISMATCH")
    return checks


def validate_delivery_observation(
    body: dict[str, Any], facts: dict[str, Any], parent: str
) -> dict[str, Any]:
    checks = delivery_checks(body, facts, parent)
    observation = body.get("verification")
    if not isinstance(observation, dict) or observation.get("version") != OBSERVATION_VERSION:
        raise ValueError("PLATFORM_EVIDENCE_REQUIRED")
    documents = {}
    for role in ("review", "target"):
        raw = observation.get(f"{role}_document")
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > 1_048_576:
            raise ValueError("INVALID_EVIDENCE_DOCUMENT")
        if hashlib.sha256(raw.encode("utf-8")).hexdigest() != checks[role].get("detail", {}).get(
            "sha256"
        ):
            raise ValueError("EVIDENCE_DOCUMENT_CHANGED")
        documents[role] = json.loads(raw)
    if documents["review"] != body["review"]:
        raise ValueError("REVIEW_SUBMISSION_MISMATCH")
    target_artifacts = (
        documents["target"].get("artifacts") if isinstance(documents["target"], dict) else None
    )
    if not isinstance(target_artifacts, list) or not 1 <= len(target_artifacts) <= 1024:
        raise ValueError("TARGET_ARTIFACTS_REQUIRED")
    digest = compute_artifact_set_digest([ArtifactRef(**item) for item in target_artifacts])
    if digest != body["current_target_digest"]:
        raise ValueError("TARGET_DIGEST_MISMATCH")
    # Only this server-derived snapshot is persisted. No requester-selected flags.
    return {
        "version": OBSERVATION_VERSION,
        "task_evidence": body["task_evidence"],
        "candidate_digest": body["candidate_digest"],
        "target_digest": digest,
        "checks": {
            role: {"id": check["id"], "task_id": check["task_id"], "attempt": check["attempt"]}
            for role, check in checks.items()
        },
    }
