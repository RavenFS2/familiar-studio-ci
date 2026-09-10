"""The radar's dedup journal must live in a durable home, not the checkout.

Why this exists
---------------

``examples/fs-research`` runs with ``os_env.cwd: .`` and its prompt told the
agent to keep the dedup journal at ``reports/seen.json`` — inside the product
checkout, and tracked in git. Two consequences, both silent:

- any ``git checkout`` / reset / fresh worktree restores the journal to
  whatever the commit pinned, so the radar re-proposes repositories it has
  already evaluated and the operator cannot tell;
- every run dirties the product tree.

The fix is a journal home outside any checkout, reachable through the
platform's own grant machinery rather than by widening confinement.

These tests pin three things: the location is durable and overridable, a
missing journal is distinguishable from an unreadable one, and the shipped
bundle actually declares the grant that makes the location writable.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from omnigent.research.github_trending import (
    JOURNAL_HOME_ENV_VAR,
    journal_home,
    journal_path,
    load_seen,
    record_seen,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BUNDLE = _REPO_ROOT / "examples" / "fs-research" / "config.yaml"


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """
    Point the OS's home-directory lookup at *tmp_path*.

    Both variables are set because ``os.path.expanduser`` consults
    ``USERPROFILE`` on Windows and ``HOME`` on POSIX — and both are in
    ``omnigent.inner.os_env``'s passthrough list, so this mirrors what a
    sandboxed helper actually sees.

    :param tmp_path: Pytest temp directory.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: The directory now treated as home.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv(JOURNAL_HOME_ENV_VAR, raising=False)
    return tmp_path


# ── the location ────────────────────────────────────────────────────────────


def test_the_journal_home_is_under_the_user_home(fake_home: Path) -> None:
    """Durable state belongs beside the rest of the platform's state."""
    home = journal_home()

    assert home.is_absolute()
    assert home == (fake_home / ".omnigent" / "research").resolve(strict=False)


def test_the_journal_is_not_inside_the_repository(fake_home: Path) -> None:
    """The defect restated as an assertion.

    A journal inside the checkout is reverted by any branch switch, which
    is exactly how dedup regressed without anyone noticing.
    """
    assert _REPO_ROOT not in journal_path().parents


def test_the_home_can_be_overridden_for_a_test_or_a_second_instance(
    fake_home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two server instances on one machine must not share one journal."""
    monkeypatch.setenv(JOURNAL_HOME_ENV_VAR, str(tmp_path / "elsewhere"))

    assert journal_home() == (tmp_path / "elsewhere").resolve(strict=False)


def test_a_tilde_in_the_override_is_expanded(
    fake_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``~`` is the form an operator writes; a literal ``~`` directory is not."""
    monkeypatch.setenv(JOURNAL_HOME_ENV_VAR, "~/radar-journal")

    assert journal_home() == (fake_home / "radar-journal").resolve(strict=False)


def test_a_blank_override_falls_back_to_the_default(
    fake_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty variable is an unset variable, not a journal at the root."""
    monkeypatch.setenv(JOURNAL_HOME_ENV_VAR, "   ")

    assert journal_home() == (fake_home / ".omnigent" / "research").resolve(strict=False)


def test_the_journal_file_sits_in_the_home(fake_home: Path) -> None:
    """One well-known name, so an operator can find and inspect it."""
    assert journal_path() == journal_home() / "seen.json"


# ── reading and writing ─────────────────────────────────────────────────────


def test_a_missing_journal_reads_as_empty(fake_home: Path) -> None:
    """First run on a new machine: nothing seen yet, and that is not an error."""
    assert load_seen() == {}


def test_an_unreadable_journal_is_an_error_not_an_empty_one(fake_home: Path) -> None:
    """Corruption must not read as "nothing has been evaluated".

    Returning ``{}`` here would make the radar re-propose every repository
    it ever scored while reporting success — the same failure shape as a
    verification gate that passes because it is not wired.
    """
    target = journal_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("{not json", encoding="utf-8")

    with pytest.raises(ValueError, match=r"seen\.json"):
        load_seen()


def test_a_journal_that_is_not_an_object_is_also_an_error(fake_home: Path) -> None:
    """A list parses as JSON and is still not a journal."""
    target = journal_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('["a/b"]', encoding="utf-8")

    with pytest.raises(ValueError, match=r"seen\.json"):
        load_seen()


def test_recording_creates_the_home_and_round_trips(fake_home: Path) -> None:
    """The agent should not have to mkdir its own state directory."""
    written = record_seen({"owner/name": "2026-09-02"})

    assert written == journal_path()
    assert written.is_file()
    assert load_seen() == {"owner/name": "2026-09-02"}


def test_recording_merges_rather_than_replaces(fake_home: Path) -> None:
    """A day's scan adds to the journal; it does not become the journal."""
    record_seen({"a/one": "2026-09-01"})
    record_seen({"b/two": "2026-09-02"})

    assert load_seen() == {"a/one": "2026-09-01", "b/two": "2026-09-02"}


def test_a_repeat_entry_keeps_the_first_evaluation_date(fake_home: Path) -> None:
    """The journal records when a repo was FIRST scored — that is its purpose.

    Overwriting with today's date would make every repeat look new and
    quietly defeat the "stars doubled since first evaluation" rule the
    bundle's rubric depends on.
    """
    record_seen({"a/one": "2026-08-01"})
    record_seen({"a/one": "2026-09-02"})

    assert load_seen() == {"a/one": "2026-08-01"}


def test_the_written_journal_is_readable_json(fake_home: Path) -> None:
    """An operator inspects this file by hand; keep it plain."""
    record_seen({"a/one": "2026-09-02"})

    assert json.loads(journal_path().read_text(encoding="utf-8")) == {"a/one": "2026-09-02"}


def test_an_explicit_path_overrides_the_home(tmp_path: Path) -> None:
    """Callers with their own location (tests, a migration) can pass one."""
    target = tmp_path / "nested" / "journal.json"

    record_seen({"a/one": "2026-09-02"}, path=target)

    assert load_seen(path=target) == {"a/one": "2026-09-02"}


# ── the shipped bundle ──────────────────────────────────────────────────────


def _bundle() -> dict[str, object]:
    """
    Parse the shipped ``fs-research`` bundle.

    :returns: The parsed YAML mapping.
    """
    return yaml.safe_load(_BUNDLE.read_text(encoding="utf-8"))


def test_the_bundle_grants_write_access_to_the_journal_home() -> None:
    """Declaring the location is not enough; it has to be reachable.

    ``_assert_within_reach`` confines the file tools to ``cwd`` plus the
    declared grants, and this bundle's ``cwd`` is the bundle directory. So
    without this grant the agent simply cannot write its journal, and the
    fix would be decorative.
    """
    sandbox = _bundle()["os_env"]["sandbox"]  # type: ignore[index]

    assert sandbox["type"] == "none"
    assert "~/.omnigent/research" in sandbox["write_paths"]


def test_the_bundle_no_longer_points_the_journal_into_the_checkout() -> None:
    """The prompt is what the agent obeys, so the path lives there too."""
    prompt = _bundle()["prompt"]
    assert isinstance(prompt, str)

    assert "reports/seen.json" not in prompt
    assert "~/.omnigent/research/seen.json" in prompt


def test_the_journal_is_no_longer_a_tracked_file() -> None:
    """A tracked journal is restored by every branch switch.

    Checked as a filesystem fact rather than by shelling out to git: the
    bundle must not ship a ``reports/seen.json`` at all.
    """
    assert not (_BUNDLE.parent / "reports" / "seen.json").exists()
