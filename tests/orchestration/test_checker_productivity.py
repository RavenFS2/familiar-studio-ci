"""Executable checker seams for the non-actuating productivity kernels."""

from __future__ import annotations

import json
from typing import Any

from omnigent.orchestration.checker import (
    EXIT_INVALID,
    EXIT_MALFORMED,
    EXIT_VALID,
    run,
)


def _run_payload() -> dict[str, object]:
    return {
        "schema_version": 1,
        "run_id": "run-1",
        "task_stratum": "bugfix",
        "task_id": "task-1",
        "attempt": 1,
        "contract_digest": "a" * 64,
        "graph_digest": "b" * 64,
        "policy_digest": "c" * 64,
        "starting_revision": "d" * 40,
        "source_revision": "e" * 40,
        "package_revision": None,
        "live_revision": None,
        "artifact_digest": "f" * 64,
        "requested_model": "model-a",
        "observed_provider": "provider-a",
        "observed_model": "model-a",
        "terminal_state": "accepted",
        "accepted": True,
        "evidence_scope": "platform_observed",
        "quality_floor": ["tests"],
        "quality_checks": [
            {
                "check_id": "check-1",
                "predicate_id": "tests",
                "task_id": "task-1",
                "attempt": 1,
                "artifact_digest": "f" * 64,
                "passed": True,
                "evidence_scope": "platform_observed",
            }
        ],
        "contract_frozen_s": 10.0,
        "observed_until_s": 30.0,
        "accepted_at_s": 30.0,
        "stage_timings": [{"name": "execution", "duration_s": 20.0, "on_accepted_path": True}],
        "interventions": [],
        "conflicting_evidence": False,
        "uncertain_effect": False,
        "cost_usd": None,
        "tokens": None,
    }


def _policy(**overrides: object) -> dict[str, object]:
    value: dict[str, object] = {
        "schema_version": 1,
        "dag_shape_digest": "a" * 64,
        "writer_limit": 1,
        "reviewer_limit": 1,
        "route_digest": "b" * 64,
        "context_digest": "c" * 64,
        "checkpoint_timeout_s": 300.0,
        "integration_order_digest": "d" * 64,
        "tool_surface_digest": "e" * 64,
        "write_scope_digest": "f" * 64,
        "delegation_digest": "1" * 64,
        "sandbox_digest": "2" * 64,
        "admission_digest": "3" * 64,
        "approval_digest": "4" * 64,
    }
    value.update(overrides)
    return value


def _shadow_payload(**overrides: object) -> dict[str, object]:
    value: dict[str, object] = {
        "base": _policy(),
        "candidate": _policy(writer_limit=2),
        "bottleneck": {
            "kind": "queue_wait",
            "duration_s": 8.0,
            "evidence_refs": ["stage_timings[0]"],
        },
        "applicable_strata": ["bugfix"],
        "risk_classes": ["low"],
        "rejected_fingerprints": [],
    }
    value.update(overrides)
    return value


def _run(kind: str, payload: dict[str, object]) -> tuple[int, dict[str, Any]]:
    code, raw = run(["--kind", kind], json.dumps(payload))
    return code, json.loads(raw)


def test_eligible_productivity_run_exits_clean() -> None:
    code, report = _run("productivity_run", _run_payload())

    assert code == EXIT_VALID
    assert report == {
        "outcome": "ELIGIBLE",
        "reason_codes": [],
        "time_to_accepted_s": 20.0,
    }


def test_ineligible_productivity_run_exits_invalid() -> None:
    payload = _run_payload()
    payload["observed_model"] = None

    code, report = _run("productivity_run", payload)

    assert code == EXIT_INVALID
    assert report["outcome"] == "INELIGIBLE"
    assert "MODEL_SELECTION_UNVERIFIED" in report["reason_codes"]


def test_valid_shadow_candidate_exits_clean_without_actuation_fields() -> None:
    code, report = _run("productivity_shadow", _shadow_payload())

    assert code == EXIT_VALID
    assert report["outcome"] == "VALID_SHADOW"
    assert report["changed_axis"] == "writer_limit"
    assert len(report["fingerprint"]) == 64
    assert set(report) == {"outcome", "reason_codes", "fingerprint", "changed_axis"}


def test_malformed_shadow_envelope_fails_closed() -> None:
    code, report = _run(
        "productivity_shadow",
        _shadow_payload(bottleneck={"kind": "queue_wait"}),
    )

    assert code == EXIT_MALFORMED
    assert report["reason_codes"] == ["MALFORMED_PAYLOAD"]
    assert "duration_s" in report["detail"]


def test_huge_shadow_duration_cannot_escape_total_boundary() -> None:
    payload = _shadow_payload()
    payload["bottleneck"] = {
        "kind": "queue_wait",
        "duration_s": 10**400,
        "evidence_refs": ["stage_timings[0]"],
    }

    code, report = _run("productivity_shadow", payload)

    assert code == EXIT_MALFORMED
    assert report["reason_codes"] == ["MALFORMED_PAYLOAD"]
    assert "duration_s" in report["detail"]


def test_productivity_checker_report_is_deterministic() -> None:
    payload = _shadow_payload()

    assert _run("productivity_shadow", payload) == _run("productivity_shadow", payload)
