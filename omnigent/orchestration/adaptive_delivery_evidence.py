"""Exact candidate and independent review bindings for versioned delivery graphs."""

from __future__ import annotations

import re
from copy import deepcopy

from omnigent.orchestration.adaptive_delivery import bounded_json, contains, require, text
from omnigent.orchestration.artifact_bound_delivery_gate import (
    ArtifactRef,
    compute_artifact_set_digest,
)


def observed_snapshot(task: dict, check: dict) -> dict:
    require(task.get("state") == "succeeded", "A completed Task is required")
    require(
        check.get("provenance") == "platform_observed" and check.get("outcome") == "passed",
        "Platform-observed passing check required",
    )
    require(
        type(task.get("attempts")) is int
        and task["attempts"] > 0
        and check.get("attempt") == task["attempts"],
        "Current-attempt check required",
    )
    detail = check.get("detail", {}).get("delivery")
    require(
        isinstance(detail, dict) and detail.get("clean") is True,
        "Clean observed delivery snapshot required",
    )
    require(
        isinstance(detail.get("revision"), str)
        and bool(re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", detail["revision"])),
        "Exact observed revision required",
    )
    artifacts = detail.get("artifacts")
    require(
        isinstance(artifacts, list) and 1 <= len(artifacts) <= 100, "Observed artifacts required"
    )
    try:
        refs = [ArtifactRef(**artifact) for artifact in artifacts]
        digest = compute_artifact_set_digest(refs)
    except (ValueError, TypeError) as exc:
        raise ValueError("Malformed observed artifact set") from exc
    require(
        len({ref.path.casefold() for ref in refs}) == len(refs), "Duplicate observed artifact path"
    )
    return {**deepcopy(detail), "artifact_digest": digest}


def candidate_from_check(node: dict, task: dict, check: dict) -> dict:
    snapshot = observed_snapshot(task, check)
    require(
        task["id"] == node["task_id"] and task["conversation_id"] == node.get("session_id"),
        "Candidate Task binding changed",
    )
    require(
        snapshot.get("packet_digest") == node["packet"]["digest"], "Candidate Task Packet changed"
    )
    scopes = node["delivery"]["artifact_scope"]
    require(
        all(
            any(contains(scope, artifact["path"]) for scope in scopes)
            for artifact in snapshot["artifacts"]
        ),
        "Candidate artifact exceeds scope",
    )
    require(
        all(
            any(contains(scope, artifact["path"]) for artifact in snapshot["artifacts"])
            for scope in scopes
        ),
        "Candidate is missing declared artifacts",
    )
    return {
        **snapshot,
        "task_id": task["id"],
        "attempt": task["attempts"],
        "writer_id": node["member_id"],
        "writer_session_id": task["conversation_id"],
        "check_id": check["id"],
        "node_id": node["id"],
    }


def review_from_check(
    candidate: dict, member: dict, task: dict, check: dict, *, verdict: str, findings: list
) -> dict:
    snapshot = observed_snapshot(task, check)
    require(
        member.get("scope") == "" and member["id"] != candidate["writer_id"],
        "Independent read-only reviewer required",
    )
    require(
        member.get("session_id") == task["conversation_id"]
        and task["conversation_id"] != candidate["writer_session_id"],
        "Review Task identity changed",
    )
    require(
        snapshot["artifact_digest"] == candidate["artifact_digest"]
        and snapshot["revision"] == candidate["revision"],
        "Review does not bind the exact candidate",
    )
    require(verdict in {"passed", "rejected"}, "Invalid review verdict")
    require(isinstance(findings, list) and len(findings) <= 32, "Bounded findings required")
    bounded_json(findings, 16000)
    for finding in findings:
        require(
            isinstance(finding, dict) and set(finding) == {"kind", "text", "evidence"},
            "Invalid review finding",
        )
        require(finding["kind"] in {"objective", "subjective"}, "Invalid finding kind")
        text(finding["text"], "finding")
        text(finding["evidence"], "finding evidence")
    require(
        verdict != "passed" or not any(f["kind"] == "objective" for f in findings),
        "Objective failure blocks integration",
    )
    return {
        "reviewer_id": member["id"],
        "provider_family": member["provider_family"],
        "task_id": task["id"],
        "attempt": task["attempts"],
        "check_id": check["id"],
        "artifact_digest": candidate["artifact_digest"],
        "revision": candidate["revision"],
        "verdict": verdict,
        "findings": deepcopy(findings),
    }
