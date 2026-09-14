"""Tests for intent-conflict detection (omnigent/runtime/intent_registry.py).

The load-bearing part is path-overlap detection; the rest is a file-backed
registry that blocks a conflicting declaration and clears on release.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from omnigent.runtime import intent_registry as ir
from omnigent.runtime.intent_registry import new_intent, paths_overlap


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    return tmp_path


class TestPathsOverlap:
    def test_equal_paths(self) -> None:
        assert paths_overlap("omnigent/spec/parser.py", "omnigent/spec/parser.py") is True

    def test_normalisation_equal(self) -> None:
        assert paths_overlap("./omnigent/spec/", "omnigent/spec") is True
        assert paths_overlap("omnigent\\spec\\parser.py", "omnigent/spec/parser.py") is True

    def test_parent_child_containment(self) -> None:
        assert paths_overlap("omnigent/spec", "omnigent/spec/parser.py") is True
        assert paths_overlap("omnigent/spec/parser.py", "omnigent/spec") is True

    def test_disjoint_paths(self) -> None:
        assert paths_overlap("omnigent/spec/parser.py", "omnigent/runner/app.py") is False
        assert paths_overlap("omnigent/spec", "omnigent/runner") is False

    def test_sibling_prefix_not_overlap(self) -> None:
        # "omnigent/spec" must not be treated as a prefix of "omnigent/spectrum".
        assert paths_overlap("omnigent/spec", "omnigent/spectrum/x.py") is False

    def test_glob_matches_concrete(self) -> None:
        assert paths_overlap("omnigent/spec/*.py", "omnigent/spec/parser.py") is True
        assert paths_overlap("omnigent/spec/parser.py", "omnigent/spec/*.py") is True

    def test_glob_disjoint(self) -> None:
        assert paths_overlap("omnigent/spec/*.py", "omnigent/runner/app.py") is False

    def test_double_star_root_contains(self) -> None:
        assert paths_overlap("tests/spec/**", "tests/spec/test_parser.py") is True
        assert paths_overlap("tests/spec/**", "tests/runner/test_app.py") is False

    def test_concrete_prefix_glob_overlap(self) -> None:
        # Two globs under the same subtree can reach shared files.
        assert paths_overlap("omnigent/spec/*.py", "omnigent/spec/sub/*.py") is True

    def test_empty_is_no_overlap(self) -> None:
        assert paths_overlap("", "omnigent/spec") is False

    def test_root_overlaps_everything(self) -> None:
        # A whole-tree intent ("." or "./") collides with any path — the exact
        # case of a concurrent agent operating on the shared checkout root.
        assert paths_overlap(".", "examples/fs-memory-lab/**") is True
        assert paths_overlap("./", "omnigent/spec/parser.py") is True
        assert paths_overlap("omnigent/runner/app.py", ".") is True


class TestDetectConflicts:
    def test_no_active_no_conflict(self) -> None:
        cand = new_intent(owner="A", goal="edit parser", paths=["omnigent/spec/parser.py"])
        assert ir.detect_conflicts(cand, []) == []

    def test_overlap_flags_conflict(self) -> None:
        a = new_intent(owner="A", goal="parser", paths=["omnigent/spec/parser.py"])
        b = new_intent(owner="B", goal="spec dir", paths=["omnigent/spec"])
        conflicts = ir.detect_conflicts(b, [a])
        assert len(conflicts) == 1
        assert conflicts[0].other_owner == "A"
        assert conflicts[0].overlaps

    def test_disjoint_no_conflict(self) -> None:
        a = new_intent(owner="A", goal="parser", paths=["omnigent/spec/parser.py"])
        b = new_intent(owner="B", goal="app", paths=["omnigent/runner/app.py"])
        assert ir.detect_conflicts(b, [a]) == []

    def test_same_owner_still_conflicts(self) -> None:
        a = new_intent(owner="A", goal="x", paths=["omnigent/spec"])
        b = new_intent(owner="A", goal="y", paths=["omnigent/spec/parser.py"])
        assert len(ir.detect_conflicts(b, [a])) == 1

    def test_released_intent_ignored(self) -> None:
        from omnigent.runtime.intent_registry import Intent, IntentStatus

        released = Intent(
            id="x",
            owner="A",
            goal="x",
            paths=("omnigent/spec",),
            created_at=0,
            status=IntentStatus.RELEASED,
        )
        b = new_intent(owner="B", goal="y", paths=["omnigent/spec/parser.py"])
        assert ir.detect_conflicts(b, [released]) == []

    def test_self_not_conflict(self) -> None:
        a = new_intent(owner="A", goal="x", paths=["omnigent/spec"])
        assert ir.detect_conflicts(a, [a]) == []


class TestRegistry:
    def test_register_then_conflict_blocks(self, home: Path) -> None:
        a = new_intent(owner="laneA", goal="parser", paths=["omnigent/spec/parser.py"])
        ok, conflicts = ir.register_intent(a)
        assert ok is True and conflicts == []

        b = new_intent(owner="laneB", goal="spec dir", paths=["omnigent/spec"])
        ok2, conflicts2 = ir.register_intent(b)
        assert ok2 is False
        assert conflicts2[0].other_owner == "laneA"
        # The blocked intent was not recorded.
        assert [i.owner for i in ir.active_intents()] == ["laneA"]

    def test_release_clears_the_way(self, home: Path) -> None:
        a = new_intent(owner="laneA", goal="parser", paths=["omnigent/spec/parser.py"])
        ir.register_intent(a)
        b = new_intent(owner="laneB", goal="spec dir", paths=["omnigent/spec"])
        assert ir.register_intent(b)[0] is False  # blocked

        assert ir.release_intent(a.id) is True
        ok, conflicts = ir.register_intent(b)
        assert ok is True and conflicts == []
        assert sorted(i.owner for i in ir.active_intents()) == ["laneB"]

    def test_check_does_not_record(self, home: Path) -> None:
        a = new_intent(owner="laneA", goal="x", paths=["omnigent/spec/parser.py"])
        ir.register_intent(a)
        b = new_intent(owner="laneB", goal="y", paths=["omnigent/runner/app.py"])
        assert ir.check_intent(b) == []
        # check_intent must not have added b.
        assert [i.owner for i in ir.active_intents()] == ["laneA"]

    def test_release_unknown_is_false(self, home: Path) -> None:
        assert ir.release_intent("nope") is False

    def test_concurrent_overlapping_registrations_are_atomic(
        self,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Only one contender may pass the read/check/append transaction."""
        barrier = Barrier(2)
        original_active_intents = ir.active_intents

        def synchronized_snapshot(registry_path: Path | None = None):  # type: ignore[no-untyped-def]
            snapshot = original_active_intents(registry_path)
            barrier.wait(timeout=5)
            return snapshot

        monkeypatch.setattr(ir, "active_intents", synchronized_snapshot)
        intents = [
            new_intent(owner="laneA", goal="edit parser", paths=["omnigent/spec"]),
            new_intent(
                owner="laneB",
                goal="edit parser child",
                paths=["omnigent/spec/parser.py"],
            ),
        ]

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(ir.register_intent, intents))

        assert sorted(registered for registered, _conflicts in results) == [False, True]
        assert len(original_active_intents()) == 1
