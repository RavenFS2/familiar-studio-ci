"""
FS-SCOPE-PARALLEL-01 — the pure scope-exclusion and capacity kernel.

The measured failure
--------------------

Work that could have run in parallel ran one node at a time.
``ready_nodes`` occupied a **member** per pass and nothing else, so the
only thing that could make two nodes mutually exclusive was naming the
same member. Nodes carried no ``scope`` at all, which had two
consequences pulling in opposite directions:

- Two nodes addressed to different members could be admitted together
  while writing the same directory. Nothing in the queue said they
  could not; the governance layer's scope-overlap rule applies to
  ``reserve`` and a queue-dispatched member never goes through it.
- Because that was unsafe, plans were written narrow — the width knob
  was the hand-set ``max_active``, a number the planner guessed rather
  than a property of the plan — and no API reported which members were
  busy and which were free, so a coordinator with slots left could not
  see that it had them.

What this kernel decides
------------------------

Two questions, both answered from the plan alone:

1. **Can these nodes run at the same time without colliding?**
   :func:`disjoint_scope_verdict` reports every pair that is
   concurrently runnable — no dependency path either way — addressed
   to different members, and holding overlapping scopes. Naming the
   pair matters: "your plan is unsafe" is not actionable, "``api`` and
   ``ui`` both write ``src``" is.
2. **How much of the plan can start right now?** :func:`capacity`
   reports busy members, free members, the declared ceiling, the
   plan's structural width and the slots left.

Scope overlap follows the contract in
:mod:`omnigent.orchestration.wave_admission`: canonical scopes overlap
when equal or when one nests inside the other, compared segment by
segment so ``src`` never matches ``srcfoo``. Two deliberate additions,
both from the governance layer these scopes actually come from: the
empty scope means a read-only seat and overlaps nothing, ``"."`` means
the whole project and overlaps every writer, and comparison is
case-folded. The last one departs from ``wave_admission``, which
leaves case normalisation to its caller; here the scopes are
workspace paths on a host that may be Windows, where ``SRC/Backend``
and ``src/backend`` are one directory, and treating them as two is
precisely the double-writer this kernel exists to prevent.

Deliberate non-goals
--------------------

- **Repairing the plan.** A refusal names the colliding pair; choosing
  which node moves is the planner's decision.
- **Provider and account ceilings.** ``wave_admission`` and the
  governance reservation rules own those.
- **Deciding what a member should do with a free slot.**
  :func:`capacity` reports; the scheduler chooses.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

#: A pair of nodes that can run at the same time, belong to different
#: members and write overlapping scopes.
SCOPES_OVERLAP_IN_PARALLEL = "SCOPES_OVERLAP_IN_PARALLEL"
#: The plan was not of the declared shape. Reported alone: a plan
#: nobody can read says nothing about scopes.
MALFORMED_SCOPE_INPUT = "MALFORMED_SCOPE_INPUT"

#: The scope every project-wide seat declares.
PROJECT_WIDE_SCOPE = "."


class ScopePlanError(ValueError):
    """The plan cannot be judged without guessing at its structure."""


def scopes_overlap(left: str, right: str) -> bool:
    """Return whether two workspace scopes cannot be written at once.

    Equal or nested scopes overlap, compared by path segment. An empty
    scope is read-only and overlaps nothing, including another empty
    one; ``"."`` is the whole project and overlaps every non-empty
    scope. Comparison is case-folded, because these are directories on
    a host that may be case-insensitive.
    """
    if not left or not right:
        return False
    if left == PROJECT_WIDE_SCOPE or right == PROJECT_WIDE_SCOPE:
        return True
    left_segments = left.casefold().split("/")
    right_segments = right.casefold().split("/")
    shorter = min(len(left_segments), len(right_segments))
    return left_segments[:shorter] == right_segments[:shorter]


def _normalise(nodes: object) -> dict[str, tuple[str, tuple[str, ...], str]]:
    """Project compiled nodes onto ``(member, depends_on, scope)``."""
    if isinstance(nodes, Mapping):
        items: list[tuple[Any, Any]] = list(nodes.items())
    elif isinstance(nodes, Sequence) and not isinstance(nodes, (str, bytes)):
        items = []
        for raw in nodes:
            if not isinstance(raw, Mapping) or not isinstance(raw.get("id"), str):
                raise ScopePlanError("Each node must be a mapping with a string id")
            items.append((raw["id"], raw))
    else:
        raise ScopePlanError("Plan must be a mapping of node id to node, or a list of nodes")

    result: dict[str, tuple[str, tuple[str, ...], str]] = {}
    for key, raw in items:
        if not isinstance(key, str) or not key or key in result:
            raise ScopePlanError("Node ids must be unique non-empty strings")
        if not isinstance(raw, Mapping):
            raise ScopePlanError(f"Node {key!r} must be a mapping")
        member = raw.get("member_id")
        if not isinstance(member, str) or not member:
            raise ScopePlanError(f"Node {key!r} has no member_id")
        dependencies = raw.get("depends_on", [])
        if isinstance(dependencies, (str, bytes)) or not isinstance(dependencies, Sequence):
            raise ScopePlanError(f"Node {key!r} has a non-list depends_on")
        if any(not isinstance(dep, str) or not dep for dep in dependencies):
            raise ScopePlanError(f"Node {key!r} depends on a non-string id")
        scope = raw.get("scope", "")
        if not isinstance(scope, str):
            raise ScopePlanError(f"Node {key!r} has a non-string scope")
        result[key] = (member, tuple(dependencies), scope)

    for key, (_member, dependencies, _scope) in result.items():
        for dep in dependencies:
            if dep not in result:
                raise ScopePlanError(f"Node {key!r} depends on absent node {dep!r}")
    return result


def _ancestors(plan: Mapping[str, tuple[str, tuple[str, ...], str]]) -> dict[str, set[str]]:
    """Every node reachable backwards through dependencies, per node."""
    found: dict[str, set[str]] = {}
    visiting: set[str] = set()

    def walk(key: str) -> set[str]:
        cached = found.get(key)
        if cached is not None:
            return cached
        if key in visiting:
            raise ScopePlanError("Dependency cycle")
        visiting.add(key)
        reachable: set[str] = set()
        for dep in plan[key][1]:
            reachable.add(dep)
            reachable |= walk(dep)
        visiting.discard(key)
        found[key] = reachable
        return reachable

    for key in plan:
        walk(key)
    return found


def disjoint_scope_verdict(
    nodes: object,
) -> tuple[bool, tuple[tuple[str, str], ...], tuple[str, ...]]:
    """
    Decide whether a plan's concurrently runnable nodes stay out of
    each other's directories.

    Pure and total: never raises. A malformed plan fails closed to
    ``(False, (), (MALFORMED_SCOPE_INPUT,))`` — a plan whose shape is
    unknown is not admitted by default.

    Two nodes are judged only when nothing orders them: a dependency
    path in either direction means the scheduler runs them in turn, and
    sharing a directory in turn is ordinary work. Two nodes of the same
    member are never concurrent either — the scheduler admits one node
    per member per pass — so their scopes cannot collide.

    :param nodes: Compiled graph nodes (mapping) or proposed nodes
        (list of mappings carrying ``id``).
    :returns: ``(ok, blocking_pairs, reason_codes)`` where each pair is
        ``(left, right)`` sorted, and the pairs themselves are sorted.
    """
    try:
        plan = _normalise(nodes)
        reachable = _ancestors(plan)
    except ScopePlanError:
        return False, (), (MALFORMED_SCOPE_INPUT,)

    pairs: list[tuple[str, str]] = []
    keys = sorted(plan)
    for index, left in enumerate(keys):
        for right in keys[index + 1 :]:
            if plan[left][0] == plan[right][0]:
                continue
            if left in reachable[right] or right in reachable[left]:
                continue
            if scopes_overlap(plan[left][2], plan[right][2]):
                pairs.append((left, right))
    if not pairs:
        return True, (), ()
    return False, tuple(sorted(pairs)), (SCOPES_OVERLAP_IN_PARALLEL,)


def capacity(state: Mapping[str, Any], graph: Mapping[str, Any] | None) -> dict[str, Any]:
    """
    Report which members are working and how many may still start.

    A coordinator that cannot see its own free slots does not use
    them: the platform measured plans running one writer at a time
    against rosters of dozens. This is the answer to "what may I start
    now", in the roster's own order so two reads of one state produce
    the same list.

    A member is busy when it holds a reservation that has not been
    released, or when it owns a queue node the platform is currently
    executing. Both are needed: manual delegation writes only the
    former and the work queue drives the latter.

    :param state: The governance state.
    :param graph: The published work graph, or ``None``.
    :returns: ``busy``/``free`` member ids, the declared ``limit``, the
        plan's ``plan_width`` when it was measured, and ``remaining``
        slots (never negative).
    """
    from omnigent.orchestration.project_work_queue import ACTIVE_STATES

    members = state.get("members")
    roster = (
        [m["id"] for m in members if isinstance(m, Mapping) and isinstance(m.get("id"), str)]
        if isinstance(members, Sequence) and not isinstance(members, (str, bytes))
        else []
    )
    occupied = {
        reservation["member_id"]
        for reservation in (state.get("reservations") or {}).values()
        if isinstance(reservation, Mapping) and reservation.get("status") != "released"
    }
    if isinstance(graph, Mapping):
        occupied |= {
            node["member_id"]
            for node in (graph.get("nodes") or {}).values()
            if isinstance(node, Mapping) and node.get("state") in ACTIVE_STATES
        }
    limit = (
        state.get("limits", {}).get("max_active")
        if isinstance(state.get("limits"), Mapping)
        else None
    )
    busy = [member for member in roster if member in occupied]
    shape = graph.get("plan_shape") if isinstance(graph, Mapping) else None
    return {
        "busy": busy,
        "free": [member for member in roster if member not in occupied],
        "limit": limit,
        "plan_width": shape.get("structural_width") if isinstance(shape, Mapping) else None,
        "remaining": max(0, limit - len(busy)) if isinstance(limit, int) else 0,
    }


__all__ = [
    "MALFORMED_SCOPE_INPUT",
    "PROJECT_WIDE_SCOPE",
    "SCOPES_OVERLAP_IN_PARALLEL",
    "ScopePlanError",
    "capacity",
    "disjoint_scope_verdict",
    "scopes_overlap",
]
