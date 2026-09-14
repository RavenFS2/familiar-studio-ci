"""Compile a worker's personal, domain-scoped library context at dispatch."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from typing import Any

from omnigent.knowledge.catalog import Catalog, load_catalog, lookup
from omnigent.orchestration.specializations import validate_snapshot

_GROUPS = {
    "design.ui": "ui-design",
    "frontend": "frontend",
    "backend": "backend",
    "architecture": "system-design",
    "quality": "quality",
    "general": "engineering-practice",
}
MAX_CARDS = 3
MAX_CARD_CHARS = 6000


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def build_worker_harness(
    project: str, member: dict, request: str, *, catalog: Catalog | None = None
) -> dict | None:
    """Only trusted specialization selects a domain; task text ranks within it.

    A personal identity is stable across assignments, while the content digest
    changes when scope, assignment, specialization or selected knowledge changes.
    The packet is advisory context, not permission or verification evidence.
    """
    if member.get("role") != "worker":
        return None
    pinned = (
        validate_snapshot(member["specialization"])
        if member.get("specialization") is not None
        else None
    )
    domain = pinned["id"] if pinned else "general"
    # A first dispatch is composed before the local member copy has a session id.
    # Logical member identity survives binding, continuation and session replacement.
    identity = {"project": project, "member": member["id"]}
    body = {
        "id": "worker-harness-" + _digest(identity),
        "version": 1,
        "owner": identity,
        "domain": domain,
        "scope": member.get("scope"),
        "specialization_digest": pinned["digest"] if pinned else None,
        "assignment_digest": _digest(request),
        "status": "knowledge_unavailable",
        "cards": [],
    }
    group = _GROUPS.get(domain)
    try:
        cat = catalog if catalog is not None else load_catalog()
        # Filtering happens before scoring: keywords can never select another shelf.
        ranked = lookup(request[:2000], group=group, limit=MAX_CARDS, catalog=cat) if group else []
        defaults = lookup("", group=group, limit=MAX_CARDS, catalog=cat) if group else []
        seen: set[str] = set()
        cards = []
        chars = 0
        for card in [*ranked, *defaults]:
            if card.id in seen:
                continue
            seen.add(card.id)
            item = asdict(card)
            item["digest"] = _digest(item)
            size = len(json.dumps(item, ensure_ascii=False))
            if chars + size > MAX_CARD_CHARS:
                continue
            cards.append(item)
            chars += size
            if len(cards) == MAX_CARDS:
                break
        body["cards"] = cards
        if cards:
            body["status"] = "ready"
    except (OSError, ValueError, KeyError, TypeError):
        # Do not substitute unrelated knowledge or leak host paths from loader errors.
        pass
    body["digest"] = _digest(body)
    return body
