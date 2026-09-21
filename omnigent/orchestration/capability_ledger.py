"""Conservative statistics over exact-attempt server observations, never agent claims."""

from __future__ import annotations

import math
from statistics import median


def route_stratum(model, harness, environment):
    from omnigent.orchestration.adaptive_delivery import content_digest

    return content_digest(
        {"model": model or "unknown", "harness": harness or "unknown", "environment": environment}
    )


def wilson_lower(passed: int, total: int) -> float:
    if not total:
        return 0.0
    z = 1.959963984540054
    rate = passed / total
    return (
        rate
        + z * z / (2 * total)
        - z * math.sqrt(rate * (1 - rate) / total + z * z / (4 * total * total))
    ) / (1 + z * z / total)


def route_statistics(
    observations: list[dict],
    *,
    member_id: str,
    capability: str,
    risk: str,
    environment: str,
    stratum: str = "current",
) -> dict:
    """Failures remain in exposure; missing identity never improves route confidence."""
    seen = set()
    compatible = []
    for event in observations:
        if any(
            event.get(key) != value
            for key, value in {
                "member_id": member_id,
                "capability": capability,
                "risk": risk,
                "environment": environment,
                "stratum": stratum,
                "source": "platform_observed",
            }.items()
        ):
            continue
        key = (event.get("task_id"), event.get("attempt"))
        if not key[0] or type(key[1]) is not int or key[1] < 1 or key in seen:
            continue
        # A terminal failure still counts without an artifact. A positive claim
        # without an exact observed artifact cannot be a quality success.
        if event.get("quality_pass") and not event.get("artifact_digest"):
            continue
        seen.add(key)
        compatible.append(event)
    exposure = len(compatible)
    identities_known = all(
        not e.get("execution_recorded") or bool(e.get("observed_model")) for e in compatible
    )
    successes = sum(
        event.get("quality_pass") is True and event.get("accepted") is True for event in compatible
    )
    durations = sorted(
        event["duration_s"]
        for event in compatible
        if type(event.get("duration_s")) in {int, float}
        and math.isfinite(event["duration_s"])
        and event["duration_s"] >= 0
    )
    costs = [
        event["cost_usd"]
        for event in compatible
        if type(event.get("cost_usd")) in {int, float}
        and math.isfinite(event["cost_usd"])
        and event["cost_usd"] >= 0
    ]
    return {
        "exposure": exposure,
        "accepted": successes,
        "quality_lower_bound": wilson_lower(successes, exposure),
        "median_s": median(durations) if durations else None,
        "tail_s": durations[max(0, math.ceil(len(durations) * 0.95) - 1)] if durations else None,
        "confidence": 0.95 if exposure >= 10 and identities_known else None,
        "status": "observed" if exposure >= 10 and identities_known else "insufficient evidence",
        "contribution_rate": successes / exposure if exposure else None,
        "median_cost_usd": median(costs) if len(costs) == exposure and costs else None,
    }
