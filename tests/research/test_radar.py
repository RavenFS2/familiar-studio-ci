"""Tests for the deterministic radar pipeline: scan, dedupe, seen-log.

The daily research run used to carry these rules in its prompt — read
reports/seen.json, skip what you have already scored, re-score something
whose stars more than doubled, write the journal back. A model doing
that by hand every morning is the least reliable part of the pipeline,
so the rules move into code and the prompt just calls the CLI.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnigent.research.github_trending import RepoFinding, TrendingScan
from omnigent.research.radar import (
    RESURFACED,
    SEEN_FILE_NAME,
    SKIPPED_SEEN,
    SelectionResult,
    load_seen,
    main,
    save_seen,
    select_findings,
    update_seen,
)


def _finding(name: str, stars: int = 500) -> RepoFinding:
    return RepoFinding(
        full_name=name,
        url=f"https://github.com/{name}",
        description="x",
        stars=stars,
        language="Python",
        license_id="MIT",
        created_at="2026-08-20T00:00:00Z",
        pushed_at="2026-08-30T00:00:00Z",
    )


# ── selection ────────────────────────────────────────────────────────────────


def test_everything_is_new_on_an_empty_journal() -> None:
    result = select_findings([_finding("a/a"), _finding("b/b")], {})
    assert [f.full_name for f in result.new] == ["a/a", "b/b"]
    assert result.resurfaced == ()
    assert result.skipped == ()


def test_seen_repo_is_skipped() -> None:
    seen = {"a/a": {"first_seen": "2026-08-20", "stars": 500}}
    result = select_findings([_finding("a/a", 520), _finding("b/b")], seen)
    assert [f.full_name for f in result.new] == ["b/b"]
    assert [f.full_name for f in result.skipped] == ["a/a"]
    assert result.reasons["a/a"] == SKIPPED_SEEN


def test_doubled_stars_resurface_for_a_second_look() -> None:
    seen = {"a/a": {"first_seen": "2026-08-20", "stars": 500}}
    result = select_findings([_finding("a/a", 1100)], seen)
    assert [f.full_name for f in result.resurfaced] == ["a/a"]
    assert result.new == ()
    assert result.reasons["a/a"] == RESURFACED


def test_growth_exactly_at_the_factor_resurfaces() -> None:
    seen = {"a/a": {"first_seen": "2026-08-20", "stars": 500}}
    assert select_findings([_finding("a/a", 1000)], seen).resurfaced
    assert not select_findings([_finding("a/a", 999)], seen).resurfaced


def test_growth_factor_is_configurable() -> None:
    seen = {"a/a": {"first_seen": "2026-08-20", "stars": 500}}
    result = select_findings([_finding("a/a", 760)], seen, growth_factor=1.5)
    assert [f.full_name for f in result.resurfaced] == ["a/a"]


def test_legacy_string_journal_entry_is_read_but_never_resurfaces() -> None:
    # The old format stored only a date, so growth cannot be computed:
    # the honest outcome is "already scored", not a guess.
    seen = {"a/a": "2026-08-20"}
    result = select_findings([_finding("a/a", 10_000)], seen)
    assert [f.full_name for f in result.skipped] == ["a/a"]
    assert result.reasons["a/a"] == SKIPPED_SEEN


def test_malformed_journal_entry_is_treated_as_unseen() -> None:
    # Fail toward re-scoring: a corrupt line must not silently hide a repo
    # from the radar forever.
    for broken in (None, 42, {"stars": "many"}, {}):
        result = select_findings([_finding("a/a")], {"a/a": broken})
        assert [f.full_name for f in result.new] == ["a/a"], broken


def test_selection_preserves_scan_order() -> None:
    findings = [_finding("c/c", 900), _finding("a/a", 800), _finding("b/b", 700)]
    assert [f.full_name for f in select_findings(findings, {}).new] == ["c/c", "a/a", "b/b"]


def test_selection_is_deterministic() -> None:
    findings = [_finding("a/a")]
    assert select_findings(findings, {}) == select_findings(findings, {})


def test_result_is_json_serializable() -> None:
    payload = select_findings([_finding("a/a")], {}).to_dict()
    assert json.loads(json.dumps(payload))["counts"]["new"] == 1


# ── journal update and IO ────────────────────────────────────────────────────


def test_update_seen_records_stars_and_first_seen() -> None:
    seen = update_seen({}, [_finding("a/a", 500)], today="2026-09-01")
    assert seen["a/a"] == {"first_seen": "2026-09-01", "stars": 500}


def test_update_seen_keeps_first_seen_and_refreshes_stars() -> None:
    before = {"a/a": {"first_seen": "2026-08-20", "stars": 500}}
    after = update_seen(before, [_finding("a/a", 1200)], today="2026-09-01")
    assert after["a/a"] == {"first_seen": "2026-08-20", "stars": 1200}


def test_update_seen_upgrades_a_legacy_entry_in_place() -> None:
    after = update_seen({"a/a": "2026-08-20"}, [_finding("a/a", 700)], today="2026-09-01")
    assert after["a/a"] == {"first_seen": "2026-08-20", "stars": 700}


def test_update_seen_does_not_mutate_the_input() -> None:
    before = {"a/a": {"first_seen": "2026-08-20", "stars": 500}}
    update_seen(before, [_finding("a/a", 900)], today="2026-09-01")
    assert before["a/a"]["stars"] == 500


def test_update_seen_preserves_unknown_fields() -> None:
    # A seeded entry carries a verdict and a note; the daily run must not
    # throw away the judgement it was seeded with.
    before = {
        "a/a": {
            "first_seen": "2026-08-31",
            "stars": 500,
            "verdict": "WATCH",
            "note": "gateway, revisit with S10",
        }
    }
    after = update_seen(before, [_finding("a/a", 900)], today="2026-09-01")
    assert after["a/a"]["stars"] == 900
    assert after["a/a"]["verdict"] == "WATCH"
    assert after["a/a"]["note"] == "gateway, revisit with S10"


def test_journal_round_trips_through_disk(tmp_path: Path) -> None:
    home = tmp_path / "research"
    save_seen(home, {"a/a": {"first_seen": "2026-09-01", "stars": 500}})
    assert (home / SEEN_FILE_NAME).exists()
    assert load_seen(home)["a/a"]["stars"] == 500


def test_missing_journal_reads_as_empty(tmp_path: Path) -> None:
    assert load_seen(tmp_path / "nope") == {}


def test_corrupt_journal_reads_as_empty_not_fatal(tmp_path: Path) -> None:
    home = tmp_path / "research"
    home.mkdir()
    (home / SEEN_FILE_NAME).write_text("{not json", encoding="utf-8")
    assert load_seen(home) == {}


def test_non_object_journal_reads_as_empty(tmp_path: Path) -> None:
    home = tmp_path / "research"
    home.mkdir()
    (home / SEEN_FILE_NAME).write_text("[1, 2]", encoding="utf-8")
    assert load_seen(home) == {}


# ── CLI ──────────────────────────────────────────────────────────────────────


@pytest.fixture()
def fake_scan(monkeypatch: pytest.MonkeyPatch):
    """Replace the network scan with a fixed result."""
    calls: list[dict] = []

    def _fetch(**kwargs):
        calls.append(kwargs)
        return TrendingScan(findings=(_finding("a/a", 500), _finding("b/b", 300)), warnings=())

    monkeypatch.setattr("omnigent.research.radar.fetch_trending", _fetch)
    return calls


def test_cli_scans_dedupes_and_writes_the_journal(
    tmp_path: Path, capsys, fake_scan: list[dict]
) -> None:
    home = tmp_path / "research"
    assert main(["--home", str(home)]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["counts"]["new"] == 2
    assert load_seen(home)

    # Second run over the same scan: everything is already scored.
    assert main(["--home", str(home)]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["counts"]["new"] == 0
    assert second["counts"]["skipped"] == 2


def test_cli_dry_run_leaves_the_journal_untouched(
    tmp_path: Path, capsys, fake_scan: list[dict]
) -> None:
    home = tmp_path / "research"
    assert main(["--home", str(home), "--dry-run"]) == 0
    capsys.readouterr()
    assert load_seen(home) == {}


def test_cli_passes_scan_parameters_through(tmp_path: Path, capsys, fake_scan: list[dict]) -> None:
    assert (
        main(
            [
                "--home",
                str(tmp_path / "r"),
                "--days",
                "30",
                "--min-stars",
                "250",
                "--keywords",
                "mcp security,agent sandbox",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert fake_scan[0]["days"] == 30
    assert fake_scan[0]["min_stars"] == 250
    assert fake_scan[0]["keywords"] == ["mcp security", "agent sandbox"]


def test_cli_reports_scan_warnings(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fetch(**kwargs):
        return TrendingScan(findings=(_finding("a/a"),), warnings=("keyword x failed",))

    monkeypatch.setattr("omnigent.research.radar.fetch_trending", _fetch)
    assert main(["--home", str(tmp_path / "r")]) == 0
    assert json.loads(capsys.readouterr().out)["warnings"] == ["keyword x failed"]


def test_cli_surfaces_a_total_scan_failure(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.research.github_trending import GithubSearchError

    def _fetch(**kwargs):
        raise GithubSearchError("every keyword failed")

    monkeypatch.setattr("omnigent.research.radar.fetch_trending", _fetch)
    # 1 = failure, per the small-CLI contract; the report says why.
    assert main(["--home", str(tmp_path / "r")]) == 1
    assert "error" in json.loads(capsys.readouterr().out)


def test_cli_usage_errors(tmp_path: Path, capsys) -> None:
    assert main(["--days", "not-a-number", "--home", str(tmp_path)]) == 2
    capsys.readouterr()
    assert main(["--unknown-flag"]) == 2
    capsys.readouterr()


def test_selection_result_shape() -> None:
    result = SelectionResult(new=(_finding("a/a"),), resurfaced=(), skipped=(), reasons={})
    assert result.to_dict()["counts"] == {"new": 1, "resurfaced": 0, "skipped": 0}
