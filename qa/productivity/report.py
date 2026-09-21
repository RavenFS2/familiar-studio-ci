"""Summarize every predeclared slot; never infer success from missing evidence."""

from collections import Counter
from pathlib import Path
from statistics import median

from qa.productivity.experiment import METRICS, load
from qa.productivity.integrity import read_record, tree_digest


def report(root: Path) -> dict:
    manifest = load(root)
    rows = []
    for slot in manifest["slots"]:
        run = root / "runs" / slot["id"]
        receipt = None
        if (run / "receipt.json").exists():
            receipt = read_record(run / "receipt.json")
            start = read_record(run / "start.json")
            intent = read_record(run / "finish-intent.json")
            if (
                receipt["slot_id"] != slot["id"]
                or receipt["experiment_digest"] != manifest["digest"]
                or receipt["harness_digest"] != manifest["harness_digest"]
                or receipt["start_digest"] != start["digest"]
                or intent["start_digest"] != start["digest"]
            ):
                raise ValueError("Receipt provenance mismatch")
            if tree_digest(root / slot["workspace"]) != receipt["artifact_digest_after"]:
                raise ValueError("Current artifact no longer matches its receipt")
            state = receipt["outcome"]
        elif (run / "finish-intent.json").exists():
            state = "unresolved"
        elif (run / "start.json").exists():
            state = "running"
        else:
            state = "unresolved" if run.exists() else "missing"
        rows.append({**slot, "state": state, "receipt": receipt})
    counts = Counter(row["state"] for row in rows)
    arms = {}
    for arm in ("control", "candidate"):
        selected = [row for row in rows if row["arm"] == arm]
        receipts = [row["receipt"] for row in selected if row["receipt"]]
        passed = [r for r in receipts if r["accepted"]]
        summary = {
            "planned": len(selected),
            "finished": len(receipts),
            "passed": len(passed),
            "pass_rate_planned": len(passed) / len(selected),
            "accepted_wall_time_median_s": median(r["wall_time_s"] for r in passed)
            if passed
            else None,
            "terminal_exposure_s": sum(
                r["wall_time_s"] for r in receipts if r["wall_time_s"] is not None
            ),
            "terminal_exposure_unknown": sum(r["wall_time_s"] is None for r in receipts),
        }
        for key in METRICS:
            known = [
                r["operator_metrics"][key]
                for r in receipts
                if r["operator_metrics"][key] is not None
            ]
            summary[f"{key}_known_total"] = sum(known) if known else None
            summary[f"{key}_unknown"] = len(selected) - len(known)
        arms[arm] = summary
    grouped = {}
    for row in rows:
        grouped.setdefault((row["case"], row["repetition"]), {})[row["arm"]] = row["receipt"]
    ratios = []
    for pair in grouped.values():
        if all(r and r["accepted"] and r["wall_time_s"] > 0 for r in pair.values()):
            ratios.append(pair["control"]["wall_time_s"] / pair["candidate"]["wall_time_s"])
    return {
        "experiment_digest": manifest["digest"],
        "planned": len(rows),
        "missing": counts["missing"],
        "running": counts["running"],
        "unresolved": counts["unresolved"],
        "outcomes": dict(counts),
        "arms": arms,
        "accepted_pairs": len(ratios),
        "planned_pairs": len(grouped),
        "overall_speedup": median(ratios) if len(ratios) == len(grouped) else None,
        "status": "local functional diagnostic; no causal productivity claim",
        "promotion_eligible": False,
        "blind_evaluation": False,
        "metrics_provenance": "operator_reported; missing values are unknown",
        "slots": rows,
    }
