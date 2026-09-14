"""Check supplied live dogfood evidence and exact local marker bytes.

This read-only evaluator does not run workers, authenticate a collector, or sign
packages. Preserve its input with the server/API and signature receipts; a
synthetic fixture passing these checks is not evidence of a real project run.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path, PurePosixPath

SCENARIO = Path(__file__).with_name("scenarios") / "beta_parallel_recovery.json"


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def indexed(rows: list[dict], key: str = "id") -> dict[str, dict]:
    require(isinstance(rows, list), "Expected an evidence list")
    result = {}
    for row in rows:
        value = row[key]
        require(
            isinstance(value, str) and bool(value) and value not in result,
            "Missing or duplicate evidence ID",
        )
        result[value] = row
    return result


def digest(value: object, length: int = 64) -> bool:
    return isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{length}}}", value) is not None


def timestamp(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("Invalid event timestamp")
    return value


def relative_path(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    require(
        bool(value)
        and not path.is_absolute()
        and ".." not in path.parts
        and "\\" not in value
        and ":" not in value,
        "Unconfined artifact or scope path",
    )
    return path


def _validate(data: dict, root: Path) -> dict:
    scenario = json.loads(SCENARIO.read_text(encoding="utf-8"))
    require(
        data["schema_version"] == 1 and data["scenario"] == scenario["scenario"],
        "Wrong evidence schema/scenario",
    )
    require(
        data["mode"] == "live" and data["collector"] == "server_api" and bool(data["run_id"]),
        "Live server evidence required",
    )
    require(data["scope_snapshot_complete"] is True, "Incomplete task/reservation inventory")
    require(
        digest(data["source_commit"], 40)
        and data["source_commit"] == data["packaged_commit"] == data["live_commit"],
        "Source/package/live SHA mismatch",
    )
    signatures = indexed(data["signatures"], "artifact")
    require(
        set(signatures) == set(scenario["required_signatures"]), "Incomplete package signatures"
    )
    publishers = set()
    for row in signatures.values():
        require(
            row["status"] == "Valid" and bool(row["timestamp"]) and digest(row["thumbprint"], 40),
            "Untrusted or untimestamped package",
        )
        require(isinstance(row["publisher"], str) and bool(row["publisher"]), "Missing publisher")
        publishers.add(row["publisher"])
    require(len(publishers) == 1, "Publisher mismatch")
    probes = indexed(data["provider_probes"])
    for probe in probes.values():
        require(
            bool(probe["provider"]) and bool(probe["model"]) and digest(probe["response_sha256"]),
            "Missing real provider response telemetry",
        )
        timestamp(probe["at"])
    require(
        len({p["provider"] for p in probes.values()}) >= scenario["required_provider_count"],
        "Multiple real providers required",
    )
    tasks = indexed(data["tasks"], "role")
    by_id = indexed(data["tasks"])
    require(set(tasks) == set(scenario["roles"]), "Task coverage is not 100 percent")
    checks = indexed(data["checks"])
    executions = indexed(data["executions"], "task_id")
    artifacts = indexed(data["artifacts"], "task_id")
    indexed(data["artifacts"])
    marker_ids = {tasks[role]["id"] for role in scenario["required_marker_roles"]}
    require(
        set(executions) == set(artifacts) == marker_ids, "Execution/artifact coverage mismatch"
    )
    require(tasks["parent"]["parent_task_id"] is None, "Parent task is not a root")
    for role, task in tasks.items():
        require(
            digest(task["id"], 32) and type(task["attempt"]) is int and task["attempt"] >= 1,
            "Invalid task identity/attempt",
        )
        if role != "parent":
            require(task["parent_task_id"] == tasks["parent"]["id"], "Unbound child task")
        if role == "denied":
            require(task["state"] == "failed", "Denied worker not settled")
            continue
        check = checks[task["check_id"]]
        require(
            task["state"] == "succeeded"
            and check["task_id"] == task["id"]
            and check["attempt"] == task["attempt"]
            and check["outcome"] == "passed"
            and check["provenance"] == "platform_observed",
            "Success lacks current-attempt observed acceptance",
        )
        timestamp(check["at"])
    for task_id, execution in executions.items():
        start, end = timestamp(execution["start"]), timestamp(execution["end"])
        require(
            start < end and probes[execution["provider_probe_id"]]["at"] <= start,
            "Invalid execution/probe ordering",
        )
        relative_path(execution["scope"])
        check = checks[by_id[task_id]["check_id"]]
        require(check["at"] >= end, "Acceptance predates execution completion")
    require(
        len({probes[e["provider_probe_id"]]["provider"] for e in executions.values()})
        >= scenario["required_provider_count"],
        "Executions did not use multiple proven providers",
    )
    require(
        checks[tasks["parent"]["check_id"]]["at"] >= max(c["at"] for c in checks.values()),
        "Parent accepted before child checks",
    )
    a, b, c = (executions[tasks[role]["id"]] for role in ("A", "B", "C"))
    require(
        max(a["start"], b["start"]) < min(a["end"], b["end"]),
        "Independent execution did not overlap",
    )
    ap, bp = relative_path(a["scope"].casefold()), relative_path(b["scope"].casefold())
    require(not ap.is_relative_to(bp) and not bp.is_relative_to(ap), "Parallel scopes overlap")
    require(
        c["start"] > checks[tasks["A"]["check_id"]]["at"], "C started before A's accepted check"
    )
    denial = data["denial"]
    require(
        bool(denial["event_id"])
        and denial["task_id"] == tasks["denied"]["id"]
        and denial["verdict"] == "DENY"
        and denial["before_mutation"] is True,
        "Missing pre-mutation denial",
    )
    writes = indexed(data["writes"], "task_id")
    require(set(writes) == marker_ids, "Missing, duplicate, or denied marker mutation")
    require(
        len({row["sha256"] for row in writes.values()}) == len(marker_ids),
        "Marker digest repeated",
    )
    for task_id, artifact in artifacts.items():
        require(
            relative_path(artifact["path"]).is_relative_to(
                relative_path(executions[task_id]["scope"])
            ),
            "Marker is outside its worker scope",
        )
        path = root / relative_path(artifact["path"])
        require(
            path.resolve().is_relative_to(root.resolve()), "Artifact escaped its disposable root"
        )
        require(
            path.is_file() and path.stat().st_size <= scenario["maximum_marker_bytes"],
            "Missing or oversized marker",
        )
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        check, write = checks[by_id[task_id]["check_id"]], writes[task_id]
        require(
            artifact["attempt"] == by_id[task_id]["attempt"]
            and artifact["id"] == check["artifact_id"] == write["artifact_id"]
            and sha == artifact["sha256"] == check["sha256"] == write["sha256"],
            "Artifact identity/version/digest mismatch",
        )
        require(
            executions[task_id]["start"] <= timestamp(write["at"]) <= executions[task_id]["end"],
            "Marker write outside verified execution",
        )
    reservations = indexed(data["reservations"])
    require(
        {r["task_id"] for r in reservations.values()} == marker_ids,
        "Orphan or missing reservation",
    )
    recovery = data["recovery"]
    for row in reservations.values():
        # Server startup/host reconciliation releases dead-runner capacity.
        # A later artifact-only observation does not keep that execution alive.
        release_floor = executions[row["task_id"]]["end"]
        if (
            row["task_id"] == recovery["task_id"]
            and recovery["action"] == "observed_complete"
            and row.get("release_reason") in {"runner_lost", "terminal_reconciled"}
        ):
            release_floor = timestamp(recovery["interrupt_at"])
        require(
            row["state"] == "released"
            and timestamp(row["released_at"]) >= release_floor,
            "Reservation not released after execution",
        )
    require(
        recovery["task_id"] == tasks["restarted"]["id"]
        and bool(recovery["runner_id"])
        and recovery["mutation_replayed"] is False
        and recovery["action"] in {"observed_complete", "resume_without_replay"},
        "Unreconciled or replayed interrupted mutation",
    )
    bind, interrupt, restart, reconcile = (
        timestamp(recovery[key])
        for key in ("durable_bind_at", "interrupt_at", "restart_at", "reconcile_at")
    )
    run = executions[recovery["task_id"]]
    require(
        bind <= run["start"] <= interrupt < restart <= reconcile <= run["end"],
        "Invalid bind/interruption/restart sequence",
    )
    require(
        recovery["action"] != "observed_complete"
        or writes[recovery["task_id"]]["at"] <= interrupt,
        "Observed-complete recovery requires a mutation persisted before interruption",
    )
    return {
        "task_coverage": 1.0,
        "observed_success_rate": 1.0,
        "marker_count": len(marker_ids),
        "open_reservations": 0,
    }


def evaluate(data: dict, artifact_root: Path) -> dict:
    """Return fail-closed evidence checks; this is not collector authentication."""
    report: dict = {
        "passed": False,
        "scope": "supplied_evidence_consistency_and_marker_bytes",
        "errors": [],
    }
    try:
        report["metrics"] = _validate(data, artifact_root)
        report["passed"] = True
    except (KeyError, TypeError, ValueError, OSError) as exc:
        report["errors"] = [f"{type(exc).__name__}: {exc}"]
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--artifact-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = evaluate(json.loads(args.evidence.read_text(encoding="utf-8")), args.artifact_root)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report))
    return int(not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
