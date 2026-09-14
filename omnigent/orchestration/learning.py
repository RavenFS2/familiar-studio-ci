"""TeamAI-as-idea: friction learnings the next chair recalls itself.

Not Tencent teamai-cli. A learning is a short tagged note. Recall is
substring/tag overlap. Persistence lives in the builtin JSONL file.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

LearningKind = Literal["friction", "win", "rule"]
_KINDS = frozenset({"friction", "win", "rule"})
_MAX_SUMMARY = 500
_MAX_TAG = 32
_MAX_TAGS = 8
_MAX_ID = 64

__all__ = ["Learning", "LearningKind", "parse_learning", "recall", "validate_record"]


@dataclass(frozen=True)
class Learning:
    """One team note. No LLM output to replay."""

    id: str
    kind: LearningKind
    summary: str
    tags: tuple[str, ...] = ()
    source: str = ""


def validate_record(
    *,
    kind: object,
    summary: object,
    tags: object = (),
    source: object = "",
    learning_id: object = "",
) -> str | None:
    """Return a refusal code or None if the record is acceptable."""
    if kind not in _KINDS:
        return "invalid_kind"
    if not isinstance(summary, str) or not summary.strip() or len(summary) > _MAX_SUMMARY:
        return "invalid_summary"
    if learning_id not in (None, "") and (
        not isinstance(learning_id, str) or not learning_id or len(learning_id) > _MAX_ID
    ):
        return "invalid_id"
    if tags is None:
        tags = ()
    if isinstance(tags, str):
        tags = (tags,)
    if not isinstance(tags, (list, tuple)):
        return "invalid_tags"
    if len(tags) > _MAX_TAGS:
        return "too_many_tags"
    for tag in tags:
        if not isinstance(tag, str) or not tag or len(tag) > _MAX_TAG or any(ch.isspace() for ch in tag):
            return "invalid_tag"
    if source is not None and not isinstance(source, str):
        return "invalid_source"
    if isinstance(source, str) and len(source) > _MAX_ID:
        return "invalid_source"
    return None


def parse_learning(raw: dict[str, object], fallback_id: str) -> Learning | None:
    """Parse one JSON object; skip corrupt rows."""
    kind = raw.get("kind")
    summary = raw.get("summary")
    tags = raw.get("tags") or ()
    source = raw.get("source") or ""
    lid = raw.get("id") or fallback_id
    if validate_record(kind=kind, summary=summary, tags=tags, source=source, learning_id=lid) is not None:
        return None
    tag_tuple = tuple(tags) if isinstance(tags, (list, tuple)) else ()
    return Learning(
        id=str(lid),
        kind=kind,  # type: ignore[arg-type]
        summary=str(summary).strip(),
        tags=tuple(str(t) for t in tag_tuple),
        source=str(source),
    )


def recall(items: tuple[Learning, ...] | list[Learning], query: str, *, limit: int = 5) -> list[Learning]:
    """Return the best matches. Empty query returns newest first."""
    if limit < 1:
        limit = 5
    if limit > 20:
        limit = 20
    seq = list(items)
    q = (query or "").strip().lower()
    if not q:
        return list(reversed(seq[-limit:]))
    tokens = [t for t in q.replace(",", " ").split() if t]

    def score(item: Learning) -> int:
        blob = " ".join((item.kind, item.summary.lower(), *item.tags)).lower()
        hits = sum(1 for t in tokens if t in blob)
        tag_hits = sum(2 for t in tokens if t in {x.lower() for x in item.tags})
        return hits + tag_hits

    ranked = sorted(seq, key=score, reverse=True)
    return [item for item in ranked if score(item) > 0][:limit]
