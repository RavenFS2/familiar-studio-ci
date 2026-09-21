"""Bounded immutable delivery contracts; proposals never carry execution authority."""

from __future__ import annotations

import hashlib
import json
import math
import re
from copy import deepcopy

from omnigent.orchestration.project_work_queue import NODE_FIELDS, QueueError, compile_graph
from omnigent.orchestration.task_acceptance import validate_acceptance

CONTRACT_FIELDS = frozenset(
    {
        "version",
        "outcome",
        "scope_in",
        "scope_out",
        "artifacts",
        "risk",
        "authority_profile",
        "quality_floor",
        "environment",
        "canonical_workspace",
        "canonical_base",
        "budget",
        "provider_constraints",
        "priorities",
        "stop_conditions",
        "integration_owner",
        "first_milestone",
        "milestones",
    }
)
DELIVERY_FIELDS = frozenset(
    {
        "capability",
        "risk",
        "milestone",
        "read_scope",
        "write_scope",
        "artifact_scope",
        "reviewers",
        "qa_member",
        "synthesizer",
        "adversary",
        "estimate",
    }
)
RISK = {"low": 0, "medium": 1, "high": 2, "critical": 3}


def delivery_schema() -> dict:
    """The lead reads this before proposing JSON; authority still comes from the compiler."""
    return {
        "version": 2,
        "status": "experimental; productivity evidence not yet established",
        "contract_fields": sorted(CONTRACT_FIELDS),
        "node_fields": sorted(NODE_FIELDS | {"delivery"}),
        "delivery_fields": sorted(DELIVERY_FIELDS),
        "contract_shapes": {
            "version": "positive integer",
            "risk": list(RISK),
            "canonical_workspace": "absolute repository root using /",
            "canonical_base": "exact current 40/64-character Git SHA",
            "scope_in": ["relative directory"],
            "scope_out": ["excluded relative directory"],
            "artifacts": ["relative file path"],
            "budget": {"max_writers": 2, "max_turns": 20, "deadline_seconds": 3600},
            "quality_floor": [
                {
                    "id": "product",
                    "criterion": "user-visible outcome works",
                    "minimum": 1,
                    "check": {
                        "kind": "command",
                        "spec": {"command": "replace with real acceptance command"},
                    },
                }
            ],
            "milestones": [
                {
                    "id": "first",
                    "outcome": "runnable first vertical result",
                    "nodes": ["node-id"],
                    "checks": ["product"],
                }
            ],
            "provider_constraints": [],
            "priorities": ["quality", "time"],
            "stop_conditions": ["ambiguous mutation"],
            "integration_owner": "accepted writer member id",
            "first_milestone": "first",
        },
        "delivery_shapes": {
            "capability": "task class",
            "risk": "low",
            "milestone": "first",
            "read_scope": ["src"],
            "write_scope": ["src"],
            "artifact_scope": ["src/result.py"],
            "reviewers": ["independent-readonly-member"],
            "qa_member": "independent-readonly-member",
            "synthesizer": "required for medium+",
            "adversary": "required for high+",
            "estimate": {
                "execution_s": [10, 60],
                "review_s": [10, 30],
                "integration_s": [5, 30],
                "rework_s": [0, 60],
                "confidence": 0.5,
            },
        },
        "rules": [
            "All acceptance commands run from the isolated repository root.",
            "Each node belongs to one milestone. Accepted dependencies cross milestones.",
            "Every milestone retains the full quality floor. "
            "Numeric thresholds belong inside command assertions.",
            "Unknown capability history permits one low-risk writer canary; "
            "higher risk requires observed compatible history.",
            "Policy checks and global admission may further restrict every dispatch.",
        ],
    }


def require(condition: bool, message: str) -> None:
    if not condition:
        raise QueueError(message)


def bounded_json(value, limit: int = 131072) -> bytes:
    try:
        encoded = json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
    except (ValueError, TypeError, RecursionError) as exc:
        raise QueueError("Delivery requires bounded JSON") from exc
    require(len(encoded) <= limit, "Delivery exceeds JSON size limit")
    return encoded


def content_digest(value) -> str:
    return hashlib.sha256(bounded_json(value)).hexdigest()


def text(value, name: str, limit: int = 4000) -> str:
    require(
        isinstance(value, str) and bool(value.strip()) and len(value) <= limit, f"Invalid {name}"
    )
    return value


def strings(value, name: str, *, empty: bool = False) -> list[str]:
    require(
        isinstance(value, list) and (empty or bool(value)) and len(value) <= 100, f"Invalid {name}"
    )
    for item in value:
        text(item, name)
    require(len(set(value)) == len(value), f"Duplicate {name}")
    return value


def scope(value: str) -> str:
    text(value, "scope", 1000)
    require(
        value == "."
        or (
            not any(c in value for c in "\\:\x00")
            and all(p and p not in {".", ".."} for p in value.split("/"))
        ),
        "Scope must be an unambiguous workspace-relative path",
    )
    return value


def contains(parent: str, child: str) -> bool:
    parent, child = parent.casefold(), child.casefold()
    return parent == "." or parent == child or child.startswith(parent + "/")


def validate_estimate(value: dict) -> None:
    fields = {"execution_s", "review_s", "integration_s", "rework_s", "confidence"}
    require(isinstance(value, dict) and set(value) == fields, "Invalid duration estimate")
    for field in fields - {"confidence"}:
        bounds = value[field]
        require(
            isinstance(bounds, list) and len(bounds) == 2, "Duration requires lower/upper bounds"
        )
        require(
            all(type(n) in {int, float} and math.isfinite(n) for n in bounds), "Nonfinite duration"
        )
        require(0 <= bounds[0] <= bounds[1] <= 86400, "Invalid duration bounds")
    confidence = value["confidence"]
    require(
        type(confidence) in {int, float} and 0 < confidence <= 1, "Estimate confidence required"
    )


def validate_review(delivery: dict, writer: str, members: dict, risk: str) -> None:
    reviewers = strings(delivery.get("reviewers"), "review quorum")
    required_count = 1 if risk == "low" else 2 if risk == "medium" else 3
    require(len(reviewers) >= required_count, "Insufficient review quorum")
    judges = set(reviewers) | {text(delivery.get("qa_member"), "QA member")}
    if risk != "low":
        synth = text(delivery.get("synthesizer"), "quorum synthesizer")
        require(synth not in judges, "Quorum requires separate synthesizer")
        judges.add(synth)
    if risk in {"high", "critical"}:
        adversary = text(delivery.get("adversary"), "quorum adversary")
        require(adversary not in judges, "Quorum requires separate adversary")
        judges.add(adversary)
    for member_id in judges:
        member = members.get(member_id)
        require(member is not None and member_id != writer, "Independent review identity required")
        assert member is not None
        require(member.get("scope", "") == "", "Review/QA authority must be read-only")
    families = {
        members[member_id].get("provider_family", "unknown").lower() for member_id in reviewers
    }
    require(not families & {"unknown", "unspecified", "auto", ""}, "Unknown review family")
    require(len(families) >= required_count, "Independent family quorum required")
    if risk in {"high", "critical"}:
        require({"openai", "anthropic", "google"} <= families, "High risk family quorum required")
    if risk == "critical":
        require(
            {"product", "technical", "delivery"} <= {m.get("role") for m in members.values()},
            "Critical risk requires council",
        )


def compile_delivery(contract: dict, nodes: list, roster: list) -> dict:
    """Compile a v2 proposal without granting Tasks, leases, or evidence provenance."""
    bounded_json({"contract": contract, "nodes": nodes})
    require(
        isinstance(contract, dict) and set(contract) == CONTRACT_FIELDS,
        "Missing or unknown Outcome Contract fields",
    )
    require(
        type(contract["version"]) is int and contract["version"] >= 1, "Invalid contract version"
    )
    for field in (
        "outcome",
        "authority_profile",
        "environment",
        "integration_owner",
        "first_milestone",
    ):
        text(contract[field], field)
    require(isinstance(contract["risk"], str) and contract["risk"] in RISK, "Invalid risk")
    workspace = text(contract["canonical_workspace"], "canonical workspace", 1000)
    require(
        bool(re.fullmatch(r"(?:[a-zA-Z]:/|/)[^\x00\\]+", workspace)),
        "Canonical workspace must be absolute",
    )
    require(
        all(
            part not in {"", ".", ".."}
            for part in workspace.replace(":/", "/").strip("/").split("/")
        ),
        "Ambiguous canonical workspace",
    )
    require(
        isinstance(contract["canonical_base"], str)
        and bool(re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", contract["canonical_base"])),
        "Exact canonical digest required",
    )
    for field in (
        "scope_in",
        "scope_out",
        "artifacts",
        "provider_constraints",
        "priorities",
        "stop_conditions",
    ):
        strings(contract[field], field, empty=field in {"scope_out", "provider_constraints"})
    for field in ("scope_in", "scope_out", "artifacts"):
        for path in contract[field]:
            scope(path)
    budget = contract["budget"]
    require(
        isinstance(budget, dict)
        and set(budget) == {"max_writers", "max_turns", "deadline_seconds"},
        "Explicit delivery budget required",
    )
    for field, ceiling in (("max_writers", 100), ("max_turns", 1000), ("deadline_seconds", 86400)):
        require(
            type(budget[field]) is int and 1 <= budget[field] <= ceiling, "Invalid delivery budget"
        )
    floor = contract["quality_floor"]
    require(isinstance(floor, list) and 1 <= len(floor) <= 32, "Mandatory quality floor required")
    predicates = set()
    for predicate in floor:
        require(
            isinstance(predicate, dict)
            and set(predicate) == {"id", "criterion", "minimum", "check"},
            "Invalid quality predicate",
        )
        key = text(predicate["id"], "predicate id", 100)
        require(key not in predicates, "Duplicate quality predicate")
        predicates.add(key)
        text(predicate["criterion"], "criterion")
        require(
            type(predicate["minimum"]) in {int, float} and predicate["minimum"] == 1,
            "Boolean acceptance requires minimum 1; encode numeric thresholds in the check",
        )
        check = predicate["check"]
        require(
            isinstance(check, dict) and set(check) == {"kind", "spec"},
            "Predicate acceptance required",
        )
        verdict = validate_acceptance(check["kind"], check["spec"])
        require(
            verdict.valid and verdict.machine_checkable,
            "Machine-checkable quality predicate required",
        )
    members = {m["id"]: m for m in roster}
    constraints = contract["provider_constraints"]
    require(
        all(c.startswith(("family:", "route:")) and c.split(":", 1)[1] for c in constraints),
        "Provider constraints require family:<id> or route:<id> allowlists",
    )
    require(len(members) >= 2, "At least two independent identities required")
    integration_owner = members.get(contract["integration_owner"])
    require(
        integration_owner is not None
        and integration_owner.get("role") == "worker"
        and bool(integration_owner.get("scope")),
        "Integration Owner must have writer authority",
    )
    require(
        isinstance(nodes, list)
        and all(isinstance(n, dict) and set(n) <= NODE_FIELDS | {"delivery"} for n in nodes),
        "Unknown Work Node fields",
    )
    graph = compile_graph(
        [{k: v for k, v in n.items() if k != "delivery"} for n in nodes],
        {m["id"] for m in roster if m.get("role") == "worker"},
        member_scopes={m["id"]: m.get("scope", "") for m in roster},
    )
    milestones = contract["milestones"]
    require(
        isinstance(milestones, list) and 1 <= len(milestones) <= 32, "Vertical milestones required"
    )
    milestone_ids = set()
    for milestone in milestones:
        require(
            isinstance(milestone, dict) and set(milestone) == {"id", "outcome", "nodes", "checks"},
            "Invalid milestone",
        )
        key = text(milestone["id"], "milestone id", 100)
        require(key not in milestone_ids, "Duplicate milestone")
        milestone_ids.add(key)
        text(milestone["outcome"], "user-visible milestone outcome")
        require(
            set(strings(milestone["nodes"], "milestone nodes")) <= graph["nodes"].keys(),
            "Missing milestone node",
        )
        require(
            set(strings(milestone["checks"], "milestone checks")) == predicates,
            "Every accepted milestone must satisfy the full quality floor",
        )
    require(contract["first_milestone"] in milestone_ids, "First useful milestone required")
    for raw in nodes:
        delivery = raw.get("delivery")
        require(
            isinstance(delivery, dict) and not set(delivery) - DELIVERY_FIELDS,
            "Invalid delivery node",
        )
        require(
            DELIVERY_FIELDS - {"synthesizer", "adversary"} <= delivery.keys(),
            "Missing delivery node fields",
        )
        text(delivery["capability"], "capability", 100)
        require(
            isinstance(delivery["risk"], str)
            and delivery["risk"] in RISK
            and RISK[delivery["risk"]] >= RISK[contract["risk"]],
            "Node cannot lower contract risk",
        )
        text(delivery["milestone"], "milestone")
        require(delivery["milestone"] in milestone_ids, "Unknown vertical milestone")
        cuts = [m["id"] for m in milestones if raw["id"] in m["nodes"]]
        require(cuts == [delivery["milestone"]], "Each node must belong to its unique milestone")
        require(
            raw["acceptance"]["kind"] == "command", "Delivery snapshot requires command acceptance"
        )
        member = members[raw["member_id"]]
        require(bool(member.get("scope")), "Work Node requires scoped writer")
        for field in ("read_scope", "write_scope", "artifact_scope"):
            for path in strings(delivery[field], field):
                scope(path)
                if field != "read_scope":
                    require(
                        contains(member["scope"], path)
                        and any(contains(p, path) for p in contract["scope_in"]),
                        "Node scope exceeds authority",
                    )
                    require(
                        not any(
                            contains(p, path) or contains(path, p) for p in contract["scope_out"]
                        ),
                        "Node scope overlaps contract exclusions",
                    )
        validate_review(delivery, raw["member_id"], members, delivery["risk"])
        assigned = set(delivery["reviewers"]) | {
            raw["member_id"],
            delivery["qa_member"],
            contract["integration_owner"],
        }
        assigned.update(m for m in (delivery.get("synthesizer"), delivery.get("adversary")) if m)
        for prefix, field in (("family:", "provider_family"), ("route:", "route")):
            allowed = {c[len(prefix) :] for c in constraints if c.startswith(prefix)}
            require(
                not allowed or all(members[m].get(field) in allowed for m in assigned),
                "Assigned route violates provider constraints",
            )
        validate_estimate(delivery["estimate"])
        graph["nodes"][raw["id"]]["delivery"] = deepcopy(delivery)
        graph["nodes"][raw["id"]]["authority_scope"] = member["scope"]
    require(
        all(
            any(contains(p, path) for n in nodes for p in n["delivery"]["artifact_scope"])
            for path in contract["artifacts"]
        ),
        "Outcome artifacts must be covered by delivery nodes",
    )
    for node in graph["nodes"].values():
        require(
            not any(
                graph["nodes"][dep]["delivery"]["milestone"] == node["delivery"]["milestone"]
                for dep in node["depends_on"]
            ),
            "Accepted dependencies must cross milestone boundaries",
        )
    graph.update(
        version=2,
        graph_version=1,
        contract={**deepcopy(contract), "digest": content_digest(contract)},
        integration_queue=[],
        accepted_milestones=[],
        observations=[],
        events=[],
        repair_lineages={},
    )
    return graph


def make_packet(graph: dict, node: dict) -> dict:
    """Freeze the assignment only after the store has bound its real durable Tasks."""
    require(
        bool(graph.get("parent_task_id")) and bool(node.get("task_id")),
        "Durable parent and child Task required",
    )
    contract = graph["contract"]
    delivery = node["delivery"]
    packet = deepcopy(
        {
            "task_id": node["task_id"],
            "parent_task_id": graph["parent_task_id"],
            "graph_id": graph["id"],
            "graph_version": graph["graph_version"],
            "contract_version": contract["version"],
            "contract_digest": contract["digest"],
            "outcome": node["input"],
            "role": "implementer",
            "scope": node["authority_scope"],
            "assigned_member_id": node["member_id"],
            "capability": delivery["capability"],
            "canonical_base": graph.get("canonical_revision", contract["canonical_base"]),
            "canonical_workspace": contract["canonical_workspace"],
            "read_scope": delivery["read_scope"],
            "write_scope": delivery["write_scope"],
            "artifact_scope": delivery["artifact_scope"],
            "exclusions": contract["scope_out"],
            "dependencies": node["depends_on"],
            "acceptance": node["acceptance"],
            "budget": contract["budget"],
            "stop_conditions": contract["stop_conditions"],
            "integration_owner": contract["integration_owner"],
            "handoff": {
                "artifact_digest": "required",
                "task_check_id": "required",
                "claims_are_observations": False,
            },
        }
    )
    packet["digest"] = content_digest(packet)
    bounded_json(packet, 14000)
    return packet


def packet_paths(packet: dict) -> dict[str, str]:
    """Canonical host-independent paths; physical preparation remains on the runner."""
    from pathlib import PurePosixPath, PureWindowsPath

    for key in ("task_id", "graph_id"):
        require(
            isinstance(packet.get(key), str) and bool(re.fullmatch(r"[a-f0-9]{32}", packet[key])),
            "Invalid packet identity",
        )
    raw = packet["canonical_workspace"]
    flavor = PureWindowsPath if PureWindowsPath(raw).is_absolute() else PurePosixPath
    canonical = flavor(raw)
    isolated = (
        canonical.parent
        / (canonical.name + ".familiar-delivery")
        / packet["graph_id"]
        / packet["task_id"]
    )
    if packet["role"] in {"promoter", "reconciler"}:
        isolated = canonical
    return {
        "root": str(isolated),
        "workspace": str(isolated / (packet.get("scope") or ".")),
        "canonical_scope": str(canonical / (packet.get("scope") or ".")),
    }
