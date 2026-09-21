"""One-shot local experiment lifecycle, independent of runtime authority."""

import math
import time
from pathlib import Path

from qa.productivity.cases import CASES, seed
from qa.productivity.checks import evaluate
from qa.productivity.integrity import harness_digest, read_record, tree_digest, write_record

METRICS = ("cost_usd", "tokens", "human_seconds", "rework_cycles")


def prepare(root: Path, *, repetitions: int, environment: str, budget_s: float) -> dict:
    if type(repetitions) is not int or not 1 <= repetitions <= 100:
        raise ValueError("Repetitions must be an integer in [1,100]")
    if not environment.strip() or type(budget_s) not in (int, float) or not 0 < budget_s <= 86400:
        raise ValueError("Explicit environment and finite budget (0,86400] required")
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=False)
    (root / "runs").mkdir()
    slots = []
    for case in CASES:
        for repetition in range(1, repetitions + 1):
            arms = ("control", "candidate") if repetition % 2 else ("candidate", "control")
            for arm in arms:
                slot_id = f"{case}-r{repetition}-{arm}"
                workspace = Path("workspaces") / slot_id
                (root / workspace).mkdir(parents=True)
                seed(case, root / workspace)
                slots.append(
                    {
                        "id": slot_id,
                        "case": case,
                        "arm": arm,
                        "repetition": repetition,
                        "workspace": workspace.as_posix(),
                        "base_digest": tree_digest(root / workspace),
                    }
                )
    return write_record(
        root / "experiment.json",
        {
            "schema": 1,
            "environment": environment,
            "budget_s": budget_s,
            "harness_digest": harness_digest(),
            "slots": slots,
            "evidence_scope": "local_functional_diagnostic",
            "blind_evaluation": False,
        },
    )


def load(root: Path) -> dict:
    manifest = read_record(root / "experiment.json")
    if manifest["harness_digest"] != harness_digest():
        raise ValueError("Experiment harness changed; use its original source checkout")
    return manifest


def _slot(root: Path, slot_id: str) -> tuple[dict, dict, Path, Path]:
    root = root.resolve()
    manifest = load(root)
    slot = next((s for s in manifest["slots"] if s["id"] == slot_id), None)
    if slot is None:
        raise ValueError("Unknown experiment slot")
    workspace = root / slot["workspace"]
    run = root / "runs" / slot_id
    for path in (workspace, run):
        if not path.resolve().is_relative_to(root) or path.is_symlink() or path.is_junction():
            raise ValueError("Experiment path escapes its workspace")
    return manifest, slot, workspace, run


def begin(root: Path, slot_id: str) -> dict:
    manifest, slot, workspace, run = _slot(root, slot_id)
    if tree_digest(workspace) != slot["base_digest"]:
        raise ValueError("Candidate differs from its frozen starting base")
    run.mkdir(exist_ok=False)
    return write_record(
        run / "start.json",
        {
            "slot_id": slot_id,
            "experiment_digest": manifest["digest"],
            "started_at": time.time(),
            "base_digest": slot["base_digest"],
        },
    )


def finish(root: Path, slot_id: str, outcome: str, metrics: dict | None = None) -> dict:
    manifest, slot, workspace, run = _slot(root, slot_id)
    if outcome not in {"completed", "failed", "cancelled", "timeout"}:
        raise ValueError("Unknown outcome")
    metrics = metrics or {}
    for key, value in metrics.items():
        if key not in METRICS or (
            value is not None
            and (
                type(value) not in (int, float)
                or not math.isfinite(value)
                or value < 0
                or (key in {"tokens", "rework_cycles"} and int(value) != value)
            )
        ):
            raise ValueError("Invalid operator metric")
    start = read_record(run / "start.json")
    if start["experiment_digest"] != manifest["digest"] or start["slot_id"] != slot_id:
        raise ValueError("Start record does not belong to this experiment slot")
    elapsed = time.time() - start["started_at"]
    if elapsed < 0:
        raise ValueError("Local clock moved backwards")
    # Persist before candidate execution. A partial attempt requires inspection,
    # never an implicit second evaluation or replacement of the original result.
    write_record(run / "finish-intent.json", {"outcome": outcome, "start_digest": start["digest"]})
    before = tree_digest(workspace)
    checks = {"passed": False, "checks": [], "failure": "not_evaluated"}
    evaluation_start = time.perf_counter()
    if elapsed >= manifest["budget_s"]:
        outcome = "timeout"
    elif outcome == "completed":
        checks = evaluate(
            slot["case"], workspace, run / "evaluation", manifest["budget_s"] - elapsed
        )
    after = tree_digest(workspace)
    wall_time = time.time() - start["started_at"]
    if wall_time < elapsed:
        outcome = "clock_invalid"
        wall_time = None
    elif before != after:
        outcome = "artifact_changed"
    elif wall_time >= manifest["budget_s"] or checks.get("failure") == "timeout":
        outcome = "timeout"
    elif outcome == "completed" and not checks["passed"]:
        outcome = "acceptance_failed"
    return write_record(
        run / "receipt.json",
        {
            "slot_id": slot_id,
            "experiment_digest": manifest["digest"],
            "start_digest": start["digest"],
            "harness_digest": manifest["harness_digest"],
            "artifact_digest": before,
            "artifact_digest_after": after,
            "outcome": outcome,
            "accepted": outcome == "completed" and checks["passed"],
            "wall_time_s": wall_time,
            "evaluation_s": time.perf_counter() - evaluation_start,
            "checks": checks,
            "operator_metrics": {key: metrics.get(key) for key in METRICS},
            "evidence_scope": "local_functional_diagnostic",
            "blind_evaluation": False,
            "timing_scope": "local_wall_clock_including_acceptance",
        },
    )
