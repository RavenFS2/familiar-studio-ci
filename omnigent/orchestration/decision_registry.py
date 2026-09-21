"""
FS-DECISION-REGISTRY-01 — the pure external-question kernel.

The measured failure
--------------------

Three kinds of question decide whether a project can finish and none of
them is work the team can do: a price the owner has to approve, a
remark from QA that needs a human judgement, and the publication method
for the result. All three lived as free text — a line in a task
assignment, a sentence in a report — with two consequences.

They were invisible: nothing in the state said a question was open, who
owed the answer, or how long it had been waiting, so a project could
sit for hours on an unasked question that a one-line message would have
resolved. And they were total: the only mechanism that *did* halt for a
human was the mission ``AttentionItem``, which halts the whole mission.
A question about checkout stopped the docs branch too, although nothing
about the docs needed the answer.

What this kernel decides
------------------------

A question is a first-class item with an owner, a status and — the
load-bearing field — the list of **node ids it blocks**. Everything
else keeps running. A question that blocks nothing is still worth
recording: asking early is cheap, and the registry is what makes the
asking visible.

An item is opened, then answered or withdrawn, and never resolved
twice: a second answer to a question the team already acted on is a
silent contradiction, so it is refused and the caller must open a new
question. Resolved items keep their ``blocks`` list, because the record
of which work was held up is the point of keeping the item at all.

Deliberate non-goals
--------------------

- **Delivering the question.** Drafting a message is in scope
  (``draft_message``); sending it belongs to the wake path, which is
  fail-soft: a question that failed to reach a person is still
  recorded, and a recorded question can be asked again.
- **Deciding whether the answer is good.** The registry stores what was
  answered, not whether it was right.
- **Knowing the time.** ``opened_at`` and ``resolved_at`` are supplied
  from the server clock, as everywhere else in the governance state.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

#: Waiting for its answer, and blocking whatever it names.
OPEN = "open"
#: Answered; ``answer`` holds what was decided.
ANSWERED = "answered"
#: Retired without an answer — it stopped mattering, or was asked wrong.
WITHDRAWN = "withdrawn"

STATUSES = frozenset({OPEN, ANSWERED, WITHDRAWN})

#: Fields of one decision item, in record order.
DECISION_FIELDS = (
    "id",
    "question",
    "responsible",
    "status",
    "answer",
    "blocks",
    "draft_message",
    "opened_at",
    "resolved_at",
)

TEXT_LIMIT = 4000
MAX_BLOCKED_NODES = 100


class DecisionError(ValueError):
    """A decision operation violates the registry contract."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise DecisionError(message)


def _text(value: Any, field: str, limit: int = TEXT_LIMIT) -> str:
    _require(
        isinstance(value, str) and bool(value.strip()) and len(value) <= limit,
        f"invalid decision {field}",
    )
    return value


def _moment(value: Any, field: str) -> float:
    _require(
        isinstance(value, (int, float)) and not isinstance(value, bool),
        f"invalid decision {field}",
    )
    return float(value)


def _blocks(value: Any) -> list[str]:
    if value is None:
        return []
    _require(
        isinstance(value, Sequence)
        and not isinstance(value, (str, bytes))
        and len(value) <= MAX_BLOCKED_NODES,
        "invalid decision blocks",
    )
    items = list(value)
    _require(
        all(isinstance(item, str) and item.strip() for item in items),
        "invalid decision blocks",
    )
    _require(len(set(items)) == len(items), "duplicate blocked node")
    return items


def open_decision(
    decisions: Mapping[str, Any],
    *,
    question: str,
    responsible: str,
    opened_at: float,
    blocks: Sequence[str] | None = (),
    draft_message: str | None = None,
    decision_id: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """
    Record one open question.

    :param decisions: The existing registry, for id allocation and
        uniqueness.
    :param question: What has to be decided, in the asker's words.
    :param responsible: Who owes the answer — the user, a team, a
        service owner. Free text on purpose: the platform cannot
        enumerate everyone a project may need to ask.
    :param opened_at: Server time.
    :param blocks: Queue node ids that cannot proceed without the
        answer. May be empty: asking early is cheap.
    :param draft_message: The message to send to *responsible*, if one
        was drafted.
    :param decision_id: Explicit id, so a retried open is idempotent
        rather than duplicated. Defaults to the next free ordinal.
    :returns: ``(decision_id, item)``.
    """
    _require(isinstance(decisions, Mapping), "invalid decision registry")
    if decision_id is None:
        decision_id = f"decision-{len(decisions) + 1}"
    else:
        _text(decision_id, "id", 100)
    _require(decision_id not in decisions, f"decision {decision_id} already exists")
    if draft_message is not None:
        _text(draft_message, "draft message")
    return decision_id, {
        "id": decision_id,
        "question": _text(question, "question"),
        "responsible": _text(responsible, "responsible", 200),
        "status": OPEN,
        "answer": None,
        "blocks": _blocks(blocks),
        "draft_message": draft_message,
        "opened_at": _moment(opened_at, "opened_at"),
        "resolved_at": None,
    }


def _resolvable(decisions: Mapping[str, Any], decision_id: Any) -> dict[str, Any]:
    _require(isinstance(decisions, Mapping), "invalid decision registry")
    item = decisions.get(decision_id) if isinstance(decision_id, str) else None
    _require(isinstance(item, Mapping), f"unknown decision {decision_id!r}")
    assert isinstance(item, Mapping)
    _require(item.get("status") == OPEN, f"decision {decision_id} is already resolved")
    return dict(item)


def answer_decision(
    decisions: Mapping[str, Any], decision_id: str, answer: Any, *, resolved_at: float
) -> dict[str, Any]:
    """Record the answer and release whatever the question was holding."""
    item = _resolvable(decisions, decision_id)
    item.update(
        status=ANSWERED,
        answer=_text(answer, "answer"),
        resolved_at=_moment(resolved_at, "resolved_at"),
    )
    return item


def withdraw_decision(
    decisions: Mapping[str, Any], decision_id: str, *, resolved_at: float
) -> dict[str, Any]:
    """Retire a question without inventing an answer for it."""
    item = _resolvable(decisions, decision_id)
    item.update(status=WITHDRAWN, resolved_at=_moment(resolved_at, "resolved_at"))
    return item


def blocking_decisions(decisions: Any) -> dict[str, str]:
    """
    Map each blocked node id to the open decision that blocks it.

    Total and forgiving of shapes it cannot read: an entry that is not
    a well-formed open item names no node, and a thing that names no
    node can hold no node up. Failing closed here would stop a project
    over a malformed record — the exact total halt this registry exists
    to replace.

    :param decisions: ``state["decisions"]``, or anything at all.
    :returns: ``{node_id: decision_id}``; the first open decision wins
        when two name the same node.
    """
    blocked: dict[str, str] = {}
    if not isinstance(decisions, Mapping):
        return blocked
    for decision_id, item in decisions.items():
        if not isinstance(decision_id, str) or not isinstance(item, Mapping):
            continue
        if item.get("status") != OPEN:
            continue
        nodes = item.get("blocks")
        if not isinstance(nodes, Sequence) or isinstance(nodes, (str, bytes)):
            continue
        for node in nodes:
            if isinstance(node, str) and node and node not in blocked:
                blocked[node] = decision_id
    return blocked


__all__ = [
    "ANSWERED",
    "DECISION_FIELDS",
    "MAX_BLOCKED_NODES",
    "OPEN",
    "STATUSES",
    "TEXT_LIMIT",
    "WITHDRAWN",
    "DecisionError",
    "answer_decision",
    "blocking_decisions",
    "open_decision",
    "withdraw_decision",
]
