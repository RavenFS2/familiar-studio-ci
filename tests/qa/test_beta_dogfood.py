"""Synthetic evidence tests; they do not count as a real dogfood run."""

import copy
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from qa.beta_dogfood import evaluate


def receipt(root):
    roles = ["parent", "A", "B", "C", "denied", "restarted"]
    ids = {role: f"{index + 1:032x}" for index, role in enumerate(roles)}
    tasks, checks, artifacts, writes, executions, reservations = [], [], [], [], [], []
    for index, role in enumerate(roles):
        task = {
            "role": role,
            "id": ids[role],
            "parent_task_id": ids["parent"] if role != "parent" else None,
            "state": "failed" if role == "denied" else "succeeded",
            "attempt": 1,
        }
        tasks.append(task)
        if role == "denied":
            continue
        check = {
            "id": f"check-{role}",
            "task_id": ids[role],
            "attempt": 1,
            "outcome": "passed",
            "provenance": "platform_observed",
            "at": 100 if role == "parent" else 30 + index * 10,
        }
        task["check_id"] = check["id"]
        checks.append(check)
        if role == "parent":
            continue
        path = root / role / "marker.txt"
        path.parent.mkdir()
        path.write_text(role)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        artifact = {
            "id": f"artifact-{role}",
            "task_id": ids[role],
            "attempt": 1,
            "path": f"{role}/marker.txt",
            "sha256": digest,
        }
        artifacts.append(artifact)
        check["artifact_id"] = artifact["id"]
        check["sha256"] = digest
        writes.append(
            {
                "task_id": ids[role],
                "artifact_id": artifact["id"],
                "sha256": digest,
                "at": check["at"] - 1,
            }
        )
        executions.append(
            {
                "task_id": ids[role],
                "start": 51 if role == "C" else 10,
                "end": check["at"],
                "scope": role,
                "provider_probe_id": "p1" if role != "B" else "p2",
            }
        )
        reservations.append(
            {
                "id": f"r-{role}",
                "task_id": ids[role],
                "state": "released",
                "released_at": check["at"],
            }
        )
    return {
        "schema_version": 1,
        "scenario": "beta-parallel-recovery-v1",
        "mode": "live",
        "collector": "server_api",
        "run_id": "fixture-only",
        "scope_snapshot_complete": True,
        "source_commit": "a" * 40,
        "packaged_commit": "a" * 40,
        "live_commit": "a" * 40,
        "signatures": [
            {
                "artifact": kind,
                "status": "Valid",
                "publisher": "Fixture",
                "timestamp": "fixture",
                "thumbprint": "b" * 40,
            }
            for kind in ("desktop", "backend", "installer")
        ],
        "provider_probes": [
            {
                "id": f"p{i}",
                "provider": f"provider-{i}",
                "model": "returned-model",
                "response_sha256": "c" * 64,
                "at": 1,
            }
            for i in (1, 2)
        ],
        "tasks": tasks,
        "checks": checks,
        "artifacts": artifacts,
        "writes": writes,
        "executions": executions,
        "reservations": reservations,
        "denial": {
            "event_id": "denial-1",
            "task_id": ids["denied"],
            "verdict": "DENY",
            "before_mutation": True,
        },
        "recovery": {
            "task_id": ids["restarted"],
            "runner_id": "owned-runner",
            "durable_bind_at": 5,
            "interrupt_at": 12,
            "restart_at": 15,
            "reconcile_at": 18,
            "action": "resume_without_replay",
            "mutation_replayed": False,
        },
    }


def test_complete_fixture_and_empty_evidence(tmp_path):
    assert evaluate(receipt(tmp_path), tmp_path)["passed"] is True
    assert evaluate({}, tmp_path)["passed"] is False


@pytest.mark.parametrize("fault", [None, "early_release", "unproven_release", "late_write"])
def test_lost_runner_releases_capacity_before_read_only_recovery(tmp_path, fault):
    data = receipt(tmp_path)
    recovery = data["recovery"]
    recovery["action"] = "observed_complete"
    reservation = next(r for r in data["reservations"] if r["task_id"] == recovery["task_id"])
    reservation.update(released_at=15, release_reason="runner_lost")
    write = next(w for w in data["writes"] if w["task_id"] == recovery["task_id"])
    write["at"] = 11
    if fault == "early_release":
        reservation["released_at"] = 11
    elif fault == "unproven_release":
        reservation["release_reason"] = "caller_claimed_complete"
    elif fault == "late_write":
        write["at"] = 16
    assert evaluate(data, tmp_path)["passed"] is (fault is None)


def test_readiness_cli_consumes_and_rejects_incomplete_evidence(tmp_path):
    evidence = tmp_path / "evidence.json"
    output = tmp_path / "report.json"
    evidence.write_text("{}", encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).resolve().parents[2] / "qa/project_readiness_eval.py"),
            "--beta-evidence",
            str(evidence),
            "--artifact-root",
            str(tmp_path),
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert json.loads(output.read_text(encoding="utf-8"))["passed"] is False


@pytest.mark.parametrize(
    "fault",
    [
        "task",
        "provenance",
        "overlap",
        "dependency",
        "denied_write",
        "reservation",
        "duplicate",
        "digest",
        "signature",
        "provider",
        "restart",
        "escape",
        "attempt",
    ],
)
def test_incomplete_or_inconsistent_proof_fails(tmp_path, fault):
    data = copy.deepcopy(receipt(tmp_path))
    if fault == "task":
        data["tasks"].pop()
    elif fault == "provenance":
        data["checks"][1]["provenance"] = "agent_report"
    elif fault == "overlap":
        data["executions"][1]["start"] = 41
    elif fault == "dependency":
        data["executions"][2]["start"] = 30
    elif fault == "denied_write":
        data["writes"].append({"task_id": data["denial"]["task_id"]})
    elif fault == "reservation":
        data["reservations"][0]["state"] = "active"
    elif fault == "duplicate":
        data["writes"].append(data["writes"][0])
    elif fault == "digest":
        (tmp_path / "A/marker.txt").write_text("changed")
    elif fault == "signature":
        data["signatures"][0]["status"] = "NotSigned"
    elif fault == "provider":
        data["provider_probes"][1]["provider"] = "provider-1"
    elif fault == "restart":
        data["recovery"]["mutation_replayed"] = True
    elif fault == "escape":
        data["artifacts"][0]["path"] = "../outside"
    elif fault == "attempt":
        data["checks"][1]["attempt"] = 2
    assert evaluate(data, tmp_path)["passed"] is False
