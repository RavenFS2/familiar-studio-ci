"""Candidates and reviews bind current observed artifacts, never a convenient old pass."""

import pytest

from omnigent.orchestration.adaptive_delivery_evidence import (
    candidate_from_check,
    review_from_check,
)
from omnigent.orchestration.project_work_queue import QueueError


def task():
    return {"id": "task", "attempts": 1, "conversation_id": "writer-session", "state": "succeeded"}


def node():
    return {
        "id": "node",
        "task_id": "task",
        "session_id": "writer-session",
        "member_id": "writer",
        "packet": {"digest": "p"},
        "delivery": {"artifact_scope": ["src/file.py"]},
    }


def check():
    return {
        "id": "check",
        "attempt": 1,
        "outcome": "passed",
        "provenance": "platform_observed",
        "detail": {
            "delivery": {
                "packet_digest": "p",
                "revision": "a" * 40,
                "clean": True,
                "workspace": "/tmp/isolated",
                "artifacts": [{"path": "src/file.py", "sha256": "b" * 64, "size_bytes": 1}],
            }
        },
    }


def test_candidate_is_derived_from_platform_artifacts():
    candidate = candidate_from_check(node(), task(), check())
    assert candidate["task_id"] == "task" and candidate["attempt"] == 1
    assert candidate["revision"] == "a" * 40
    assert len(candidate["artifact_digest"]) == 64


@pytest.mark.parametrize(
    "field,value", [("attempt", 2), ("provenance", "agent_reported"), ("outcome", "failed")]
)
def test_stale_or_unobserved_candidate_is_rejected(field, value):
    evidence = check()
    evidence[field] = value
    with pytest.raises(QueueError):
        candidate_from_check(node(), task(), evidence)


@pytest.mark.parametrize(
    "field,value",
    [("packet_digest", "wrong"), ("clean", False), ("revision", "HEAD"), ("artifacts", [])],
)
def test_missing_dirty_or_different_artifact_is_rejected(field, value):
    evidence = check()
    evidence["detail"]["delivery"][field] = value
    with pytest.raises(QueueError):
        candidate_from_check(node(), task(), evidence)


def test_review_requires_own_observation_of_exact_candidate_and_read_only_identity():
    candidate = candidate_from_check(node(), task(), check())
    review_task = {**task(), "id": "review-task", "conversation_id": "review-session"}
    evidence = check()
    member = {
        "id": "reviewer",
        "scope": "",
        "session_id": "review-session",
        "provider_family": "anthropic",
    }
    review = review_from_check(
        candidate, member, review_task, evidence, verdict="passed", findings=[]
    )
    assert review["reviewer_id"] == "reviewer"
    member["id"] = "writer"
    with pytest.raises(QueueError):
        review_from_check(candidate, member, review_task, evidence, verdict="passed", findings=[])


def test_review_of_different_revision_or_mutated_artifact_cannot_approve():
    candidate = candidate_from_check(node(), task(), check())
    review_task = {**task(), "id": "review-task", "conversation_id": "review-session"}
    member = {
        "id": "reviewer",
        "scope": "",
        "session_id": "review-session",
        "provider_family": "anthropic",
    }
    evidence = check()
    evidence["detail"]["delivery"]["revision"] = "c" * 40
    with pytest.raises(QueueError):
        review_from_check(candidate, member, review_task, evidence, verdict="passed", findings=[])
