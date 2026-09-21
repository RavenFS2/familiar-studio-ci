"""Turn observed provider limits into durable lane state and a moved assignment.

The pure decision lives in :mod:`omnigent.orchestration.quota_failover`; this
module only gathers facts (what failed, on which lane, which seats exist),
persists the lane state so every other chooser sees it, and applies the plan
through the queue store's checked reassignment.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

from omnigent.orchestration.project_work_queue import QueueError
from omnigent.orchestration.provider_cooldown import parse_limit_signal
from omnigent.orchestration.quota_failover import FailoverPlan, plan_failover
from omnigent.stores.provider_quota import ProviderQuotaStore

_logger = logging.getLogger(__name__)

#: Node states whose failure text may carry a provider limit refusal.
_TERMINAL_STATES = frozenset({"failed", "blocked", "uncertain", "cancelled"})

#: Characters of child evidence inspected per node. A limit refusal states
#: itself early; this is a classifier input, never a transcript read.
_EVIDENCE_CHARS = 2000


def _utc(now: datetime | float | None) -> datetime:
    if isinstance(now, datetime):
        return now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    if now is None:
        return datetime.now(timezone.utc)
    return datetime.fromtimestamp(float(now), tz=timezone.utc)


def _failure_text(conversations: Any, node: dict[str, Any]) -> str:
    """Collect the bounded text a failed dispatch left behind."""
    parts = [str(node.get("reason") or "")]
    session_id = node.get("session_id")
    if conversations is not None and isinstance(session_id, str) and session_id:
        try:
            items = conversations.list_items(session_id, limit=3, order="desc", type="error")
        except Exception:
            _logger.debug("Could not read failure evidence for %s", session_id, exc_info=True)
            return " ".join(parts)[:_EVIDENCE_CHARS]
        for item in getattr(items, "data", []) or []:
            data = getattr(item, "data", None)
            dump = getattr(data, "model_dump", None)
            try:
                parts.append(str(dump(mode="json") if callable(dump) else data))
            except Exception:  # noqa: BLE001 - see above
                continue
    return " ".join(parts)[:_EVIDENCE_CHARS]


def _reviewer_family(node: dict[str, Any], roster: dict[str, dict[str, Any]]) -> str | None:
    """The provider family of the review that judges this node, when it has one."""
    delivery = node.get("delivery")
    if not isinstance(delivery, dict):
        return None
    for reviewer in delivery.get("reviewers") or []:
        family = roster.get(reviewer, {}).get("provider_family")
        if isinstance(family, str) and family:
            return family
    return None


async def apply_quota_failover(
    runtime: Any, session_id: str, *, now: datetime | float | None = None
) -> dict[str, Any]:
    """Record this project's provider limit refusals, then move what they blocked.

    :param runtime: Adapter exposing ``governance`` and ``conversations``.
    :param session_id: The project root session.
    :param now: Injected clock.
    :returns: ``recorded`` lanes, ``rebound`` node ids and per-node
        ``refusals`` — the reason codes for a node that could not move.
    """
    from omnigent.stores.project_work_queue import ProjectWorkQueueStore

    reference = _utc(now)
    result: dict[str, Any] = {"recorded": [], "rebound": [], "refusals": {}}
    state = await asyncio.to_thread(runtime.governance.get_for_session, session_id)
    graph = state.get("work_queue") if isinstance(state, dict) else None
    if not isinstance(graph, dict):
        return result
    roster = {
        member["id"]: member
        for member in state.get("members", [])
        if isinstance(member, dict) and isinstance(member.get("id"), str)
    }
    quota = ProviderQuotaStore(runtime.governance.storage_location)
    conversations = getattr(runtime, "conversations", None)

    for node in graph["nodes"].values():
        if node.get("state") not in _TERMINAL_STATES:
            continue
        member = roster.get(node.get("member_id"))
        if member is None:
            continue
        family, account = member.get("provider_family"), member.get("account_key")
        if not isinstance(family, str) or not isinstance(account, str):
            continue
        signal = parse_limit_signal(_failure_text(conversations, node), now=reference)
        if signal is None:
            continue
        row = await asyncio.to_thread(quota.record_signal, family, account, signal, now=reference)
        if row is not None:
            result["recorded"].append(
                {"provider_family": family, "account_key": account, "state": row["state"]}
            )

    cooldown = await asyncio.to_thread(quota.cooldown_map, now=reference)
    if not cooldown:
        return result
    members = list(roster.values())
    queue = ProjectWorkQueueStore(runtime.governance.storage_location)
    for node_id, node in list(graph["nodes"].items()):
        if node.get("state") != "queued":
            continue
        plan = plan_failover(
            node, members, cooldown, reviewer_family=_reviewer_family(node, roster)
        )
        if not isinstance(plan, FailoverPlan):
            # MEMBER_NOT_COOLED is the ordinary case — the node's own lane is
            # fine — and is not worth reporting as a refusal.
            codes = [code for code in plan.reason_codes if code != "MEMBER_NOT_COOLED"]
            if codes:
                result["refusals"][node_id] = codes
            continue
        try:
            await asyncio.to_thread(
                queue.rebind_member,
                session_id,
                node_id,
                member_id=plan.to_member_id,
                expected_task_id=plan.task_id,
                reason=plan.reason,
            )
        except QueueError as exc:
            # A node that moved on under us keeps its own seat; the next
            # observation re-reads the state rather than forcing this plan.
            result["refusals"][node_id] = [str(exc)[:200]]
            continue
        result["rebound"].append(node_id)
    return result
