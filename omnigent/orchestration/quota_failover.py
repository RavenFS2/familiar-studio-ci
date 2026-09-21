"""Choose the seat a cooled provider lane hands its work to, without losing the Task.

On 2026-09-14 Claude quota exhaustion risked stalling a whole project: the
only consumer of the cooldown kernel raised a non-retryable refusal inside
one harness process, so the task simply died — no other seat was considered,
and the durable Task identity went with it.

This kernel answers one question: given a queue node whose assigned member
sits on a cooled lane, which other member of the same roster may take it?
It performs no I/O, holds no clock, and never widens authority: the
replacement must carry the same specialization, the same write scope and
the same role, must not itself be cooling, and must not collapse the
independence of the review that judges this node. ``task_id`` and the frozen
packet are carried through untouched — a failover moves the seat, never the
work item.

Fail-closed direction is "do not move": malformed input, an unknown provider
family, or an ambiguous roster yields a :class:`Refusal` with reason codes,
never a guess.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

#: The assigned member's lane is not cooling; there is nothing to move.
MEMBER_NOT_COOLED = "MEMBER_NOT_COOLED"
#: No member of this roster can take the node without weakening it.
NO_COMPATIBLE_MEMBER = "NO_COMPATIBLE_MEMBER"
#: The only otherwise-eligible seats share the reviewer's provider family.
REVIEWER_INDEPENDENCE_LOST = "REVIEWER_INDEPENDENCE_LOST"
#: The node or roster could not be read as the contract requires.
MALFORMED_FAILOVER_INPUT = "MALFORMED_FAILOVER_INPUT"

#: Families that name no real provider and can never supply an independent seat.
_UNUSABLE_FAMILIES = frozenset({"", "unknown", "unspecified", "auto"})

#: Reason-code order, so a refusal reads the same on every process.
_REASON_ORDER = (
    MALFORMED_FAILOVER_INPUT,
    MEMBER_NOT_COOLED,
    REVIEWER_INDEPENDENCE_LOST,
    NO_COMPATIBLE_MEMBER,
)


@dataclass(frozen=True, slots=True)
class FailoverPlan:
    """One reassignment that preserves the node's durable identity.

    :param node_id: The queue node being reassigned.
    :param task_id: The Task the node already owns; unchanged by the move.
    :param from_member_id: The member whose lane is cooling.
    :param to_member_id: The member that takes the assignment.
    :param model: The replacement's pinned model, so the selection recorded
        for the next dispatch matches what will actually answer.
    :param reason: The cooled lane's state (``rate_limited`` / ``exhausted``).
    """

    node_id: str
    task_id: str
    from_member_id: str
    to_member_id: str
    model: str | None
    reason: str


@dataclass(frozen=True, slots=True)
class Refusal:
    """Why no reassignment was planned.

    :param reason_codes: Ordered codes; see the module constants.
    """

    reason_codes: tuple[str, ...]


def _refuse(*codes: str) -> Refusal:
    found = set(codes)
    return Refusal(tuple(code for code in _REASON_ORDER if code in found))


def _lane(member: Mapping[str, Any]) -> tuple[str, str] | None:
    """Return the ``(provider_family, account_key)`` a member draws on."""
    family = member.get("provider_family")
    account = member.get("account_key")
    if not isinstance(family, str) or not isinstance(account, str):
        return None
    if family.strip().lower() in _UNUSABLE_FAMILIES or not account.strip():
        return None
    return (family, account)


def _specialization_id(member: Mapping[str, Any]) -> str | None:
    snapshot = member.get("specialization")
    return snapshot.get("id") if isinstance(snapshot, Mapping) else None


def plan_failover(
    node: Any,
    members: Any,
    cooldown_map: Mapping[tuple[str, str], Mapping[str, Any]],
    *,
    reviewer_family: str | None,
) -> FailoverPlan | Refusal:
    """
    Plan the seat a cooled node's assignment moves to.

    :param node: The queue node; needs ``id``, ``member_id`` and ``task_id``.
    :param members: The project roster.
    :param cooldown_map: ``(provider_family, account_key) -> lane state``, as
        :meth:`omnigent.stores.provider_quota.ProviderQuotaStore.cooldown_map`
        returns it. Absence means "not cooling", never "unknown".
    :param reviewer_family: Provider family of the independent review that
        judges this node, or ``None`` when the node has no bound reviewer.
        A replacement never shares it.
    :returns: The :class:`FailoverPlan`, or a :class:`Refusal` naming why not.
    """
    if (
        not isinstance(node, Mapping)
        or not isinstance(members, Sequence)
        or isinstance(members, (str, bytes))
    ):
        return _refuse(MALFORMED_FAILOVER_INPUT)
    node_id, member_id, task_id = node.get("id"), node.get("member_id"), node.get("task_id")
    if not all(isinstance(value, str) and value for value in (node_id, member_id, task_id)):
        return _refuse(MALFORMED_FAILOVER_INPUT)
    roster = [member for member in members if isinstance(member, Mapping)]
    current = next((member for member in roster if member.get("id") == member_id), None)
    if current is None:
        return _refuse(MALFORMED_FAILOVER_INPUT)
    lane = _lane(current)
    if lane is None:
        return _refuse(MALFORMED_FAILOVER_INPUT)
    cooled = cooldown_map.get(lane) if isinstance(cooldown_map, Mapping) else None
    if not cooled:
        return _refuse(MEMBER_NOT_COOLED)

    kind = _specialization_id(current)
    independence_lost = False
    candidates: list[tuple[str, Mapping[str, Any]]] = []
    for member in roster:
        identity = member.get("id")
        if not isinstance(identity, str) or identity == member_id:
            continue
        if member.get("role") != current.get("role"):
            continue
        if member.get("scope") != current.get("scope"):
            continue
        if _specialization_id(member) != kind:
            continue
        candidate_lane = _lane(member)
        if candidate_lane is None or cooldown_map.get(candidate_lane):
            continue
        if reviewer_family and candidate_lane[0].lower() == reviewer_family.lower():
            # Taking this seat would leave the writer and its judge on one
            # provider: a quota failure must not buy itself a friendly review.
            independence_lost = True
            continue
        candidates.append((identity, member))
    if not candidates:
        return (
            _refuse(REVIEWER_INDEPENDENCE_LOST, NO_COMPATIBLE_MEMBER)
            if independence_lost
            else _refuse(NO_COMPATIBLE_MEMBER)
        )
    chosen_id, chosen = min(candidates, key=lambda item: item[0])
    model = chosen.get("model")
    state = cooled.get("state") if isinstance(cooled, Mapping) else None
    return FailoverPlan(
        node_id=node_id,
        task_id=task_id,
        from_member_id=member_id,
        to_member_id=chosen_id,
        model=model if isinstance(model, str) and model else None,
        reason=state if isinstance(state, str) and state else "cooling",
    )
