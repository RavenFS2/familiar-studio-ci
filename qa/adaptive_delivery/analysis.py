"""Matched experimental comparisons; this module never changes a scheduling default."""

import math
import random
from statistics import median

from omnigent.orchestration.adaptive_delivery import require


def compare_matched_runs(pairs: list[dict], *, scalar_margin: float = 0.0) -> dict:
    require(
        type(scalar_margin) in {int, float} and 0 <= scalar_margin <= 0.02,
        "Non-inferiority margin must be declared by the contract and at most 0.02",
    )
    matched = []
    identities = set()
    for pair in pairs:
        left, right = pair["control"], pair["adaptive"]
        for field in (
            "contract_digest",
            "starting_revision",
            "environment",
            "resource_limits",
            "acceptance_harness",
        ):
            require(left[field] == right[field], f"Unmatched {field}")
        require(
            left.get("quality_rubric") == right.get("quality_rubric"), "Unmatched quality rubric"
        )
        require(
            left["workspace"] != right["workspace"], "Controls require isolated mutable workspaces"
        )
        require(
            left["policy"] == "single_writer_control" and right["policy"] == "adaptive",
            "Explicit control policies required",
        )
        for run in (left, right):
            require(run["id"] not in identities, "Duplicate benchmark observation")
            identities.add(run["id"])
            require(
                run["terminal"] is True and run["blind_evaluation"] is True,
                "Terminal blind evaluation required",
            )
            require(
                type(run["quality_floor_pass"]) is bool and type(run["accepted"]) is bool,
                "Observed quality required",
            )
            for field in ("wall_time_s", "writer_execution_s", "quality_score"):
                value = run[field]
                require(
                    type(value) in {int, float} and math.isfinite(value) and value >= 0,
                    "Invalid measured value",
                )
            require(0 <= run["quality_score"] <= 1, "Quality score outside [0, 1]")
            require(
                run["wall_time_s"] > 0 and run["writer_execution_s"] > 0,
                "Positive exposure required",
            )
            require(
                not run["accepted"] or run["quality_floor_pass"],
                "Acceptance cannot mask a quality failure",
            )
        matched.append((left, right))
    result: dict = {
        "pairs": len(matched),
        "observations": 2 * len(matched),
        "confidence": None,
        "status": "insufficient evidence",
        "promotion_eligible": False,
        "baseline": "measured",
        "hard_quality_failures": sum(
            not r["quality_floor_pass"] for pair in matched for r in pair
        ),
    }
    if not matched:
        return result
    result.update(
        median_control_tar_s=median(control["wall_time_s"] for control, _ in matched),
        median_adaptive_tar_s=median(r["wall_time_s"] for _, r in matched),
        speedup=median(control["wall_time_s"] / r["wall_time_s"] for control, r in matched),
        parallel_efficiency=median(
            control["writer_execution_s"] / r["writer_execution_s"] for control, r in matched
        ),
        effective_writers=median(r["writer_execution_s"] / r["wall_time_s"] for _, r in matched),
        resources=[
            {
                policy: {
                    k: run.get(k)
                    for k in ("cost_usd", "tokens", "user_corrections", "user_wait_s")
                }
                for policy, run in zip(("control", "adaptive"), pair, strict=True)
            }
            for pair in matched
        ],
    )
    if not all(run["accepted"] for pair in matched for run in pair):
        # Failed terminal exposure is not time to an accepted result.
        result.update(
            median_control_tar_s=None,
            median_adaptive_tar_s=None,
            speedup=None,
            parallel_efficiency=None,
        )
        return result
    if len(matched) < 10:
        return result
    rng = random.Random(20260914)
    quality, gain = [], []
    for _ in range(5000):
        sample = rng.choices(matched, k=len(matched))
        quality.append(
            sum(r["quality_score"] - control["quality_score"] for control, r in sample)
            / len(sample)
        )
        gain.append(
            median(control["wall_time_s"] for control, _ in sample)
            - median(r["wall_time_s"] for _, r in sample)
        )
    quality.sort()
    gain.sort()
    result.update(
        confidence=0.95,
        method="paired percentile bootstrap, 5000 resamples, fixed seed",
        quality_difference_ci95=[quality[125], quality[4874]],
        median_tar_gain_ci95=[gain[125], gain[4874]],
        status="experimental comparison",
    )
    # A degenerate all-pass floor alone is not a calibrated scalar quality metric.
    # Keep zero-tolerance hard failures separate from the rubric inference.
    calibrated = all(
        run.get("quality_rubric") and run.get("scalar_margin_authorized") == scalar_margin
        for pair in matched
        for run in pair
    )
    result["promotion_eligible"] = bool(
        calibrated
        and not result["hard_quality_failures"]
        and all(
            r["accepted"] and r.get("evidence_scope") == "platform_observed"
            for pair in matched
            for r in pair
        )
        and quality[125] >= -scalar_margin
        and gain[125] > 0
    )
    return result
