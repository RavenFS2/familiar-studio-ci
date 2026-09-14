"""Packaged system-design shelf is queryable without dumping the book."""

from __future__ import annotations

from omnigent.knowledge.catalog import get_card, list_groups, load_catalog, lookup


def test_system_design_group_has_twelve_cards() -> None:
    groups = {g.id: g for g in list_groups()}
    assert "system-design" in groups
    assert len(groups["system-design"].card_ids) == 12
    cat = load_catalog()
    assert cat.source_sha.startswith("9d838872")
    assert "liquidslr/system-design-notes" in cat.source_repo


def test_lookup_rate_limit_hits_limiter_card() -> None:
    hits = lookup("rate limit 429 redis", group="system-design")
    assert hits
    assert hits[0].id == "system-design/rate-limiter"
    assert "Token" in hits[0].summary or "token" in hits[0].summary.lower()


def test_get_unknown_id() -> None:
    assert get_card("system-design/does-not-exist") is None


def test_diagrams_card_points_at_skill_not_mermaid() -> None:
    groups = {g.id: g for g in list_groups()}
    assert "diagrams" in groups
    card = get_card("diagrams/editorial-svg")
    assert card is not None
    assert "load_skill diagram-design" in card.summary
    assert "Mermaid" in card.summary
    hits = lookup("architecture svg mermaid", group="diagrams")
    assert hits[0].id == "diagrams/editorial-svg"


def test_agentic_engineering_card_forbids_ecc_universal() -> None:
    groups = {g.id: g for g in list_groups()}
    assert "agentic-engineering" in groups
    cat = load_catalog()
    card = get_card("agentic-engineering/15-min-eval")
    assert card is not None
    assert card.source_sha.startswith("c9148d0b")
    assert "affaan-m/ECC" in card.source_repo
    assert "ecc-universal" in card.summary
    hits = lookup("eval first 15-min cost routing", group="agentic-engineering")
    assert hits[0].id == "agentic-engineering/15-min-eval"
