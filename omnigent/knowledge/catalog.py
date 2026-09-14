"""Load and query the packaged knowledge catalog."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

_CATALOG_PATH = Path(__file__).resolve().parent / "catalog.json"

__all__ = ["Card", "Group", "get_card", "list_groups", "load_catalog", "lookup"]


@dataclass(frozen=True)
class Card:
    """One library card. summary is what agents should read first."""

    id: str
    group: str
    title: str
    tags: tuple[str, ...]
    summary: str
    path: str
    source_repo: str
    source_sha: str


@dataclass(frozen=True)
class Group:
    id: str
    title: str
    card_ids: tuple[str, ...]


@dataclass(frozen=True)
class Catalog:
    groups: tuple[Group, ...]
    cards: tuple[Card, ...]
    source_repo: str
    source_sha: str


@lru_cache(maxsize=1)
def load_catalog(path: Path | None = None) -> Catalog:
    """Load catalog.json from the package (or a test override path)."""
    data = json.loads((path or _CATALOG_PATH).read_text(encoding="utf-8"))
    source = data.get("source") or {}
    repo = str(source.get("repo") or "")
    sha = str(source.get("sha") or "")
    cards: list[Card] = []
    groups: list[Group] = []
    for raw_group in data.get("groups") or []:
        gid = str(raw_group["id"])
        group_source = raw_group.get("source") or {}
        group_repo = str(group_source.get("repo") or repo)
        group_sha = str(group_source.get("sha") or sha)
        ids: list[str] = []
        for raw in raw_group.get("cards") or []:
            cid = str(raw["id"])
            cards.append(
                Card(
                    id=cid,
                    group=gid,
                    title=str(raw["title"]),
                    tags=tuple(str(t) for t in (raw.get("tags") or ())),
                    summary=str(raw["summary"]).strip(),
                    path=str(raw.get("path") or ""),
                    source_repo=group_repo,
                    source_sha=group_sha,
                )
            )
            ids.append(cid)
        groups.append(Group(id=gid, title=str(raw_group.get("title") or gid), card_ids=tuple(ids)))
    return Catalog(groups=tuple(groups), cards=tuple(cards), source_repo=repo, source_sha=sha)


def list_groups(catalog: Catalog | None = None) -> list[Group]:
    """Return group metadata."""
    return list((catalog or load_catalog()).groups)


def get_card(card_id: str, catalog: Catalog | None = None) -> Card | None:
    """Return one card by id."""
    for card in (catalog or load_catalog()).cards:
        if card.id == card_id:
            return card
    return None


def lookup(
    query: str,
    *,
    group: str | None = None,
    limit: int = 5,
    catalog: Catalog | None = None,
) -> list[Card]:
    """Rank cards by tag/title/summary overlap. Empty query lists the group."""
    cat = catalog or load_catalog()
    pool = [c for c in cat.cards if group in (None, "", c.group)]
    if limit < 1:
        limit = 5
    if limit > 20:
        limit = 20
    q = (query or "").strip().lower()
    if not q:
        return pool[:limit]
    tokens = [t for t in q.replace(",", " ").replace("/", " ").split() if t]

    def score(card: Card) -> int:
        blob = " ".join((card.id, card.title, card.summary, *card.tags)).lower()
        hits = sum(1 for t in tokens if t in blob)
        tag_hits = sum(2 for t in tokens if t in {x.lower() for x in card.tags})
        title_hits = sum(3 for t in tokens if t in card.title.lower())
        return hits + tag_hits + title_hits

    ranked = sorted(pool, key=score, reverse=True)
    return [c for c in ranked if score(c) > 0][:limit]
