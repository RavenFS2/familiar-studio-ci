"""Deterministic accepted-path forecasting; global admission still grants all leases."""

from __future__ import annotations

from omnigent.orchestration.adaptive_delivery import contains
from omnigent.orchestration.capability_ledger import route_statistics, route_stratum

LIVE = frozenset({"claimed", "launching", "bound", "running", "executing", "uncertain"})


def propose_routes(graph: dict, observations: list[dict], members: list[dict]) -> dict[str, str]:
    """Only calibrated, already admitted roster identities may replace a future assignment."""
    changes = {}
    constraints = graph["contract"]["provider_constraints"]
    for key, node in graph["nodes"].items():
        if node["state"] != "queued":
            continue
        delivery = node["delivery"]
        judges = set(delivery["reviewers"]) | {
            delivery["qa_member"],
            delivery.get("synthesizer"),
            delivery.get("adversary"),
        }
        eligible = []
        for member in members:
            if member["id"] in judges or member.get("role") != "worker" or not member.get("scope"):
                continue
            if not all(contains(member["scope"], p) for p in delivery["write_scope"]):
                continue
            if any(
                allowed and member.get(field) not in allowed
                for field, allowed in (
                    ("provider_family", {c[7:] for c in constraints if c.startswith("family:")}),
                    ("route", {c[6:] for c in constraints if c.startswith("route:")}),
                )
            ):
                continue
            stats = route_statistics(
                observations,
                member_id=member["id"],
                capability=delivery["capability"],
                risk=delivery["risk"],
                environment=graph["contract"]["environment"],
                stratum=route_stratum(
                    member.get("model"), member.get("harness"), graph["contract"]["environment"]
                ),
            )
            if stats["status"] != "observed" or stats["accepted"] != stats["exposure"]:
                continue
            eligible.append(
                (
                    -stats["quality_lower_bound"],
                    stats["tail_s"] or float("inf"),
                    stats["median_cost_usd"]
                    if stats["median_cost_usd"] is not None
                    else float("inf"),
                    member["id"],
                )
            )
        if eligible:
            chosen = min(eligible)[3]
            if chosen != node["member_id"]:
                changes[key] = chosen
    return changes


def accepted(node: dict) -> bool:
    return bool(
        node.get("state") == "accepted"
        and node.get("accepted_digest")
        and node.get("attempt") == node.get("accepted_attempt")
        and type(node.get("attempt")) is int
        and node["attempt"] > 0
    )


def _duration(node: dict, bound: int) -> float:
    if accepted(node):
        return 0.0
    estimate = node["delivery"]["estimate"]
    return sum(
        estimate[field][bound]
        for field in ("execution_s", "review_s", "integration_s", "rework_s")
    )


def forecast(graph: dict) -> dict:
    nodes = graph["nodes"]
    paths = {}

    def visit(key: str):
        if key in paths:
            return paths[key]
        node = nodes[key]
        dependencies = [visit(dep) for dep in node["depends_on"]]
        prior = max(dependencies, key=lambda p: p[1], default=(0, 0, []))
        paths[key] = (
            prior[0] + _duration(node, 0),
            prior[1] + _duration(node, 1),
            prior[2] + ([] if accepted(node) else [key]),
        )
        return paths[key]

    for key in nodes:
        visit(key)
    longest = max(paths.values(), key=lambda p: p[1], default=(0, 0, []))
    # A single integration owner serializes queued candidates, including work
    # on branches which are not on the execution-only dependency path.
    merge_wait = sum(
        nodes[item["node_id"]]["delivery"]["estimate"]["integration_s"][1]
        for item in graph.get("integration_queue", [])
        if item.get("state") == "queued"
    )
    return {
        "range_s": [longest[0], longest[1] + merge_wait],
        "critical_path": longest[2],
        "integration_wait_s": merge_wait,
        "confidence": min(
            (n["delivery"]["estimate"]["confidence"] for n in nodes.values() if not accepted(n)),
            default=1.0,
        ),
        "basis": "predicted",
        "assumptions": [
            "declared duration bounds",
            "single integration consumer",
            "quality predicates remain mandatory",
        ],
    }


def _overlap(node: dict, other: dict) -> bool:
    return any(
        contains(left, right) or contains(right, left)
        for left in node["delivery"]["write_scope"]
        for right in other["delivery"]["write_scope"]
    )


def schedule(
    graph: dict,
    observations: list[dict],
    members: list[dict],
    *,
    occupied_members: set[str] | None = None,
) -> dict:
    """Return a conservative proposal, not a provider/host/scope admission grant."""
    prediction = forecast(graph)
    result = {
        "ready": [],
        "canary": [],
        "reasons": {},
        "marginal_gain_s": {},
        "forecast": prediction,
        "comparison": "insufficient evidence",
    }
    if graph["paused"]:
        return result
    roster = {m["id"]: m for m in members}
    occupied = set(occupied_members or ())
    live = [n for n in graph["nodes"].values() if n["state"] in LIVE]
    occupied.update(n["member_id"] for n in live)
    maximum = graph["contract"]["budget"]["max_writers"]
    candidates = []
    for key, node in graph["nodes"].items():
        if node["state"] != "queued" or node["member_id"] in occupied:
            continue
        if not all(accepted(graph["nodes"][dep]) for dep in node["depends_on"]):
            result["reasons"][key] = "predecessor_not_accepted"
            continue
        member = roster.get(node["member_id"])
        if member is None:
            result["reasons"][key] = "member_unavailable"
            continue
        delivery = node["delivery"]
        stats = route_statistics(
            observations,
            member_id=node["member_id"],
            capability=delivery["capability"],
            risk=delivery["risk"],
            environment=graph["contract"]["environment"],
            stratum=(
                route_stratum(
                    member.get("model"), member.get("harness"), graph["contract"]["environment"]
                )
                if any(o.get("execution_recorded") for o in observations)
                else member.get("technical_generation", "current")
            ),
        )
        candidates.append((-stats["quality_lower_bound"], _duration(node, 1), key, node, stats))
    chosen = list(live)
    for _, _, key, node, stats in sorted(
        candidates,
        key=lambda c: (
            c[0],
            c[3]["delivery"]["milestone"] != graph["contract"]["first_milestone"],
            c[2] not in prediction["critical_path"],
            c[1],
            c[2],
        ),
    ):
        if len(chosen) >= maximum:
            result["reasons"][key] = "writer_budget"
            continue
        if any(_overlap(node, other) for other in chosen):
            result["reasons"][key] = "live_or_uncertain_scope_overlap"
            continue
        delivery = node["delivery"]
        if stats["status"] == "insufficient evidence":
            pending_canary = any(
                old.get("canary")
                and old["member_id"] == node["member_id"]
                and old["state"] not in {"accepted", "failed", "blocked", "rejected", "cancelled"}
                for old in graph["nodes"].values()
            )
            if chosen or delivery["risk"] != "low" or stats["accepted"] < stats["exposure"]:
                result["reasons"][key] = "bounded_canary_or_route_replan_required"
                continue
            if pending_canary:
                result["reasons"][key] = "previous_canary_not_accepted"
                continue
            result["canary"].append(key)
        if chosen:
            # Worst-case extra overhead must fit inside the best-case time
            # saved by concurrent execution. Neither a cheap route nor a large
            # optimistic estimate can erase review/integration/rework time.
            estimate = delivery["estimate"]
            overlap_s = min(
                estimate["execution_s"][0],
                max(other["delivery"]["estimate"]["execution_s"][0] for other in chosen),
            )
            extra_overhead = (
                estimate["review_s"][1] + estimate["integration_s"][1] + estimate["rework_s"][1]
            )
            extra_overhead = max(
                extra_overhead,
                max(
                    sum(
                        other["delivery"]["estimate"][field][1]
                        for field in ("review_s", "integration_s", "rework_s")
                    )
                    for other in chosen
                ),
            )
            gain = overlap_s - extra_overhead
            result["marginal_gain_s"][key] = gain
            if gain <= 0:
                result["reasons"][key] = "integration_rework_overhead_erases_gain"
                continue
        judges = set(delivery["reviewers"]) | {delivery["qa_member"]}
        judges.update(m for m in (delivery.get("adversary"), delivery.get("synthesizer")) if m)
        if judges & occupied:
            result["reasons"][key] = "review_capacity_unavailable"
            continue
        result["ready"].append(key)
        chosen.append(node)
        occupied.add(node["member_id"])
        occupied.update(judges)
    return result
