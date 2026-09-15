"""
FS-PLAN-WIDTH-01 — the pure plan-parallelism kernel.

A project plan is the only artifact that decides whether this platform
behaves like a team or like one agent taking turns with itself. Every
other control in the orchestration package guards a plan that already
exists: :mod:`omnigent.orchestration.wave_admission` refuses seats whose
scopes overlap, :mod:`omnigent.orchestration.task_acceptance` refuses
work whose "done" is not checkable, and
:func:`omnigent.orchestration.project_work_queue.compile_graph` refuses
cycles, unknown members and unbounded JSON. None of them asks the one
question that decides throughput: **can this plan run in parallel at
all?**

The hole, stated from measurement
---------------------------------

``compile_graph`` accepts 1..100 nodes and validates every node in
isolation. A plan of ten nodes that all name the same ``member_id`` and
depend on each other in a line is, to that compiler, exactly as good as
ten independent nodes spread over ten members. The scheduler then
settles the matter: ``ready_nodes`` admits **one node per member per
pass** — ``occupied.add(node["member_id"])`` — so a plan's real width is
bounded by the number of distinct members among its currently ready
nodes, not by the size of the roster.

On the maintained machine this was not theoretical. Over the whole
store, 533 of 549 durable Tasks had no parent task, mean simultaneously
active sessions while anything ran at all was 2.72, and a third of that
time exactly one session was live — against a roster of 64 workers.
A plan that cannot run wide is the shape those numbers have.

What this kernel decides
------------------------

One question, answered totally and deterministically from the plan
alone: **how many sequential stages does this plan force, and how many
of them are forced by dependencies rather than by collapsing
independent work onto one member?** The second number is the actionable
one. A chain of ten genuinely dependent steps is an honest chain and
this kernel says so. Ten independent steps addressed to one member is
not a plan, it is a queue, and the fix is named precisely: give them
distinct members.

The stage simulation mirrors ``ready_nodes`` exactly — dependencies must
have succeeded, one node per member per stage, higher ``priority``
first — so ``scheduled_stages`` is not a metaphor for what the scheduler
will do, it is what the scheduler will do when nothing blocks and every
node succeeds on its first attempt.

Deliberate non-goals
--------------------

- **Time and cost.** Stages here are structural, not temporal: the
  kernel assumes nothing about node duration and must not be read as a
  wall-clock forecast. Duration-weighted forecasting needs runtime
  accounting that pure kernels in this package do not carry;
  :mod:`omnigent.orchestration.delivery_scheduler` composes that on top.
- **Whether the decomposition is *correct*.** A wide plan of wrong
  nodes is wide. Semantic quality belongs to acceptance criteria and
  review, not here.
- **Provider and quota ceilings.** ``wave_admission`` owns those. This
  kernel reports the width a plan *could* use; that kernel decides how
  much of it may start now.
- **Repairing a plan.** Nothing here rewrites assignments. A refusal
  names the nodes and the missing members; producing a better plan is
  the planner's job, and a kernel that silently reassigned work would
  hide exactly the defect it exists to surface.

Wiring
------

Measurement and enforcement sit at different points on purpose.
``compile_graph`` records :class:`PlanShape` onto every graph it
compiles, including queue v1, because measuring costs nothing and a
width nobody can see is a width nobody fixes. Refusal happens where the
cost of a narrow plan is actually paid: ``project_governance``'s
``reserve`` action will not seat a **worker** unless the project has a
published graph whose shape is not sequential by construction. That
keeps queue v1's publishing rules exactly as they were, and states the
rule the platform was missing in one sentence — a worker runs inside a
graph that can run wide, or it does not run.

The outcome vocabulary is two-valued (``ACCEPTED`` / ``REFUSED``) so a
caller maps it onto a severity ladder without special cases, and
``reason_codes`` are emitted in the canonical order below so two runs
over the same plan produce byte-identical diagnostics.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

# ── Outcomes ─────────────────────────────────────────────────────

#: The plan can run wide enough to be worth a team.
ACCEPTED = "ACCEPTED"
#: The plan is sequential by construction; ``reason_codes`` say why.
REFUSED = "REFUSED"

# ── Reason codes (canonical priority order) ──────────────────────

#: The plan was not of the declared shape (not a mapping of node id to
#: node, a node missing ``member_id``/``depends_on``, a dependency
#: naming an absent node, or a cycle). Reported alone: a malformed plan
#: says nothing about width.
MALFORMED_PLAN_INPUT = "MALFORMED_PLAN_INPUT"
#: Dependencies alone force one node per stage. The plan is an honest
#: chain; no assignment of members can widen it.
PLAN_IS_A_CHAIN = "PLAN_IS_A_CHAIN"
#: Nodes that could have run together are addressed to the same member,
#: so the scheduler serialises them. ``blocking_nodes`` names them.
INDEPENDENCE_COLLAPSED_ONTO_ONE_MEMBER = "INDEPENDENCE_COLLAPSED_ONTO_ONE_MEMBER"
#: The plan's structure allows more parallel work than the roster has
#: distinct members to carry.
ROSTER_TOO_NARROW_FOR_PLAN = "ROSTER_TOO_NARROW_FOR_PLAN"
#: The plan is neither a chain nor collapsed, but its effective width
#: still falls below the floor the caller declared.
EFFECTIVE_WIDTH_BELOW_FLOOR = "EFFECTIVE_WIDTH_BELOW_FLOOR"

_REASON_CODE_ORDER: tuple[str, ...] = (
    MALFORMED_PLAN_INPUT,
    PLAN_IS_A_CHAIN,
    INDEPENDENCE_COLLAPSED_ONTO_ONE_MEMBER,
    ROSTER_TOO_NARROW_FOR_PLAN,
    EFFECTIVE_WIDTH_BELOW_FLOOR,
)

#: Plans smaller than this are not judged: a two-node plan that runs in
#: two stages is not evidence of anything, and refusing it would make
#: small corrections impossible. Stated as a default the caller can
#: raise, never lowered silently.
DEFAULT_MIN_JUDGED_NODES = 4

#: Minimum mean nodes per stage before a plan counts as parallel. 2.0
#: is deliberately modest: it is the floor at which a team beats one
#: agent at all, not a target. The maintained machine measured 2.72
#: *sessions* — this is the plan-side twin of that number.
DEFAULT_WIDTH_FLOOR = 2.0


# ── Domain types (immutable) ───────────────────────────────────────


@dataclass(frozen=True, slots=True)
class PlanShape:
    """
    The measured structure of one compiled plan.

    :param node_count: Total nodes judged.
    :param member_count: Distinct ``member_id`` values the plan uses.
    :param critical_path_stages: Longest dependency chain, in nodes —
        the floor no assignment can go below.
    :param structural_width: The most nodes that share one dependency
        level; the width the plan would reach with unlimited members.
    :param scheduled_stages: Stages the real scheduler needs, simulating
        ``ready_nodes`` (one node per member per stage).
    :param effective_width: ``node_count / scheduled_stages`` — mean
        nodes in flight per stage.
    :param collapsed_stages: ``scheduled_stages - critical_path_stages``
        — stages added purely by putting independent nodes on one
        member. Zero means the plan wastes nothing structurally.
    """

    node_count: int
    member_count: int
    critical_path_stages: int
    structural_width: int
    scheduled_stages: int
    effective_width: float
    collapsed_stages: int


@dataclass(frozen=True, slots=True)
class PlanVerdict:
    """
    The decision, with everything needed to explain it.

    :param outcome: :data:`ACCEPTED` or :data:`REFUSED`.
    :param reason_codes: Canonically ordered; empty when accepted.
    :param shape: Always present unless the plan was malformed, so a
        caller can record width even for a plan it does not refuse.
    :param blocking_nodes: Node ids whose assignment causes the refusal,
        sorted. Empty when the refusal is not about specific nodes.
    :param detail: One human-readable sentence, stable for a given plan.
    """

    outcome: str
    reason_codes: tuple[str, ...] = ()
    shape: PlanShape | None = None
    blocking_nodes: tuple[str, ...] = ()
    detail: str = ""

    @property
    def accepted(self) -> bool:
        return self.outcome == ACCEPTED


class PlanShapeError(ValueError):
    """The plan cannot be measured without guessing at its structure."""


# ── Structure ──────────────────────────────────────────────────────


def _normalise(nodes: object) -> dict[str, tuple[str, tuple[str, ...], int]]:
    """Project a compiled graph's nodes onto (member, deps, priority).

    Accepts the mapping ``compile_graph`` returns and the list form a
    planner proposes, so the kernel can judge a plan before and after
    compilation without the caller reshaping it.
    """
    if isinstance(nodes, Mapping):
        items = list(nodes.items())
    elif isinstance(nodes, Sequence) and not isinstance(nodes, str | bytes):
        items = []
        for raw in nodes:
            if not isinstance(raw, Mapping) or not isinstance(raw.get("id"), str):
                raise PlanShapeError("Each node must be a mapping with a string id")
            items.append((raw["id"], raw))
    else:
        raise PlanShapeError("Plan must be a mapping of node id to node, or a list of nodes")

    result: dict[str, tuple[str, tuple[str, ...], int]] = {}
    for key, raw in items:
        if not isinstance(key, str) or not key:
            raise PlanShapeError("Node ids must be non-empty strings")
        if key in result:
            raise PlanShapeError(f"Duplicate node id {key!r}")
        if not isinstance(raw, Mapping):
            raise PlanShapeError(f"Node {key!r} must be a mapping")
        member = raw.get("member_id")
        if not isinstance(member, str) or not member:
            raise PlanShapeError(f"Node {key!r} has no member_id")
        dependencies = raw.get("depends_on", [])
        if isinstance(dependencies, str) or not isinstance(dependencies, Sequence):
            raise PlanShapeError(f"Node {key!r} has a non-list depends_on")
        deps: list[str] = []
        for dep in dependencies:
            if not isinstance(dep, str) or not dep:
                raise PlanShapeError(f"Node {key!r} depends on a non-string id")
            deps.append(dep)
        if len(set(deps)) != len(deps):
            raise PlanShapeError(f"Node {key!r} repeats a dependency")
        priority = raw.get("priority", 0)
        if type(priority) is not int:
            raise PlanShapeError(f"Node {key!r} has a non-integer priority")
        result[key] = (member, tuple(deps), priority)

    for key, (_member, resolved_deps, _priority) in result.items():
        for dep in resolved_deps:
            if dep not in result:
                raise PlanShapeError(f"Node {key!r} depends on absent node {dep!r}")
    return result


def _levels(plan: Mapping[str, tuple[str, tuple[str, ...], int]]) -> dict[str, int]:
    """Longest-path layering; raises on a cycle rather than guessing."""
    level: dict[str, int] = {}
    visiting: set[str] = set()

    def visit(key: str) -> int:
        cached = level.get(key)
        if cached is not None:
            return cached
        if key in visiting:
            raise PlanShapeError("Dependency cycle")
        visiting.add(key)
        deps = plan[key][1]
        value = 1 + max((visit(dep) for dep in deps), default=-1)
        visiting.discard(key)
        level[key] = value
        return value

    for key in plan:
        visit(key)
    return level


def _simulate_stages(
    plan: Mapping[str, tuple[str, tuple[str, ...], int]],
) -> tuple[int, tuple[tuple[str, ...], ...]]:
    """Replay ``ready_nodes`` to exhaustion: one node per member per stage.

    Returns the stage count and the nodes admitted in each stage. Ties
    break on priority then node id, matching the queue's
    ``sorted(..., key=lambda item: -item[1]["priority"])`` over a dict
    whose insertion order the compiler fixes; sorting on the id as the
    secondary key makes the replay independent of dict ordering, which
    a forecast the UI shows must be.
    """
    done: set[str] = set()
    stages: list[tuple[str, ...]] = []
    remaining = dict(plan)
    while remaining:
        occupied: set[str] = set()
        admitted: list[str] = []
        for key in sorted(remaining, key=lambda k: (-remaining[k][2], k)):
            member, deps, _priority = remaining[key]
            if member in occupied:
                continue
            if not all(dep in done for dep in deps):
                continue
            admitted.append(key)
            occupied.add(member)
        if not admitted:  # pragma: no cover - a cycle is refused earlier
            raise PlanShapeError("Plan cannot progress; dependency cycle")
        stages.append(tuple(admitted))
        for key in admitted:
            done.add(key)
            del remaining[key]
    return len(stages), tuple(stages)


def measure_plan(nodes: object) -> PlanShape:
    """Measure a plan's structure. Raises :class:`PlanShapeError` if unmeasurable."""
    plan = _normalise(nodes)
    if not plan:
        raise PlanShapeError("Plan has no nodes")
    level = _levels(plan)
    width_by_level: dict[int, int] = {}
    for key in plan:
        width_by_level[level[key]] = width_by_level.get(level[key], 0) + 1
    scheduled_stages, _stages = _simulate_stages(plan)
    critical_path_stages = max(level.values()) + 1
    return PlanShape(
        node_count=len(plan),
        member_count=len({member for member, _deps, _priority in plan.values()}),
        critical_path_stages=critical_path_stages,
        structural_width=max(width_by_level.values()),
        scheduled_stages=scheduled_stages,
        effective_width=len(plan) / scheduled_stages,
        collapsed_stages=scheduled_stages - critical_path_stages,
    )


def _collapsed_nodes(plan: Mapping[str, tuple[str, tuple[str, ...], int]]) -> tuple[str, ...]:
    """Nodes sharing a member with an independent peer, sorted.

    "Independent" means neither node is reachable from the other, so
    nothing but the assignment forces them apart.
    """
    reachable: dict[str, set[str]] = {}

    def ancestors(key: str) -> set[str]:
        cached = reachable.get(key)
        if cached is not None:
            return cached
        found: set[str] = set()
        for dep in plan[key][1]:
            found.add(dep)
            found |= ancestors(dep)
        reachable[key] = found
        return found

    for key in plan:
        ancestors(key)
    blocking: set[str] = set()
    keys = sorted(plan)
    for index, left in enumerate(keys):
        for right in keys[index + 1 :]:
            if plan[left][0] != plan[right][0]:
                continue
            if left in reachable[right] or right in reachable[left]:
                continue
            blocking.add(left)
            blocking.add(right)
    return tuple(sorted(blocking))


def assess_plan(
    nodes: object,
    *,
    member_ids: Sequence[str] | None = None,
    min_judged_nodes: int = DEFAULT_MIN_JUDGED_NODES,
    width_floor: float = DEFAULT_WIDTH_FLOOR,
) -> PlanVerdict:
    """
    Decide whether a plan can run as a team, and say precisely why not.

    :param nodes: Compiled graph nodes (mapping) or proposed nodes (list).
    :param member_ids: The roster the plan may address. When given, a
        plan whose structural width exceeds the roster is refused with
        :data:`ROSTER_TOO_NARROW_FOR_PLAN` — the planner cannot fix
        collapse by renaming members that do not exist.
    :param min_judged_nodes: Plans smaller than this are accepted
        unjudged, with their shape still reported.
    :param width_floor: Mean nodes per stage below which an otherwise
        well-formed plan is refused.

    Fail-closed direction is "do not admit a plan whose shape is
    unknown": an unmeasurable plan is :data:`REFUSED` with
    :data:`MALFORMED_PLAN_INPUT` alone, never accepted by default.
    """
    if width_floor < 1.0:
        raise ValueError("width_floor below 1.0 would accept a pure chain")
    if min_judged_nodes < 1:
        raise ValueError("min_judged_nodes must be positive")
    try:
        plan = _normalise(nodes)
        shape = measure_plan(nodes)
    except PlanShapeError as exc:
        return PlanVerdict(
            outcome=REFUSED,
            reason_codes=(MALFORMED_PLAN_INPUT,),
            detail=str(exc),
        )

    if shape.node_count < min_judged_nodes:
        return PlanVerdict(outcome=ACCEPTED, shape=shape)

    codes: list[str] = []
    blocking: tuple[str, ...] = ()

    if shape.critical_path_stages == shape.node_count:
        codes.append(PLAN_IS_A_CHAIN)
    elif shape.collapsed_stages > 0:
        codes.append(INDEPENDENCE_COLLAPSED_ONTO_ONE_MEMBER)
        blocking = _collapsed_nodes(plan)

    if member_ids is not None and shape.structural_width > len(set(member_ids)):
        codes.append(ROSTER_TOO_NARROW_FOR_PLAN)

    if not codes and shape.effective_width < width_floor:
        codes.append(EFFECTIVE_WIDTH_BELOW_FLOOR)

    if not codes:
        return PlanVerdict(
            outcome=ACCEPTED,
            shape=shape,
            detail=(
                f"{shape.node_count} nodes in {shape.scheduled_stages} stages "
                f"(width {shape.effective_width:.2f}, {shape.member_count} members)"
            ),
        )

    ordered = tuple(code for code in _REASON_CODE_ORDER if code in codes)
    if PLAN_IS_A_CHAIN in ordered:
        detail = (
            f"{shape.node_count} nodes form one dependency chain; "
            "no assignment can run two of them at once"
        )
    elif INDEPENDENCE_COLLAPSED_ONTO_ONE_MEMBER in ordered:
        detail = (
            f"{shape.node_count} nodes could run in {shape.critical_path_stages} stages "
            f"but are scheduled over {shape.scheduled_stages}; "
            f"{len(blocking)} independent nodes share a member"
        )
    elif ROSTER_TOO_NARROW_FOR_PLAN in ordered:
        detail = (
            f"plan reaches width {shape.structural_width} "
            f"but the roster has {len(set(member_ids or ()))} members"
        )
    else:
        detail = (
            f"effective width {shape.effective_width:.2f} is below the floor {width_floor:.2f}"
        )
    return PlanVerdict(
        outcome=REFUSED,
        reason_codes=ordered,
        shape=shape,
        blocking_nodes=blocking,
        detail=detail,
    )


__all__ = [
    "ACCEPTED",
    "DEFAULT_MIN_JUDGED_NODES",
    "DEFAULT_WIDTH_FLOOR",
    "EFFECTIVE_WIDTH_BELOW_FLOOR",
    "INDEPENDENCE_COLLAPSED_ONTO_ONE_MEMBER",
    "MALFORMED_PLAN_INPUT",
    "PLAN_IS_A_CHAIN",
    "REFUSED",
    "ROSTER_TOO_NARROW_FOR_PLAN",
    "PlanShape",
    "PlanShapeError",
    "PlanVerdict",
    "assess_plan",
    "measure_plan",
]
