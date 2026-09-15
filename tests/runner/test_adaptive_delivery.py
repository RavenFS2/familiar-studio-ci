"""Real disposable Git repositories prove isolation, exact snapshots and canonical CAS."""

import subprocess

import pytest

from omnigent.runner.adaptive_delivery import prepare_workspace, promote, snapshot


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def repository(tmp_path):
    root = tmp_path / "canonical"
    root.mkdir()
    git(root, "init")
    git(root, "config", "user.email", "fixture@example.invalid")
    git(root, "config", "user.name", "Fixture")
    (root / "src").mkdir()
    (root / "src" / "file.py").write_text("print(1)\n")
    git(root, "add", "src/file.py")
    git(root, "commit", "-m", "baseline")
    return root


def packet(root):
    return {
        "task_id": "a" * 32,
        "graph_id": "b" * 32,
        "canonical_workspace": str(root),
        "canonical_base": git(root, "rev-parse", "HEAD"),
        "role": "implementer",
        "scope": "src",
        "artifact_scope": ["src/file.py"],
        "write_scope": ["src"],
        "digest": "packet",
    }


def test_writer_gets_isolated_snapshot_and_cannot_replay_preparation(repository):
    p = packet(repository)
    working = prepare_workspace(p)
    assert working != repository
    (working / "src" / "file.py").write_text("print(2)\n")
    assert (repository / "src" / "file.py").read_text() == "print(1)\n"
    with pytest.raises(ValueError, match="reconcile"):
        prepare_workspace(p)


def test_platform_snapshot_commits_only_owned_changes(repository):
    p = packet(repository)
    working = prepare_workspace(p)
    (working / "src" / "file.py").write_text("print(2)\n")
    observed = snapshot(p)
    assert observed["clean"] is True
    assert observed["revision"] != p["canonical_base"]
    assert observed["artifacts"][0]["path"] == "src/file.py"
    assert git(repository, "rev-parse", "HEAD") == p["canonical_base"]


def test_snapshot_refuses_scope_escape(repository):
    p = packet(repository)
    working = prepare_workspace(p)
    (working / "outside.txt").write_text("not owned")
    with pytest.raises(ValueError, match="scope"):
        snapshot(p)


def test_promotion_compare_and_swap_preserves_changed_canonical(repository):
    p = packet(repository)
    working = prepare_workspace(p)
    (working / "src" / "file.py").write_text("print(2)\n")
    candidate = snapshot(p)
    (repository / "src" / "file.py").write_text("owner change")
    with pytest.raises(ValueError):
        promote(p, candidate["revision"])
    assert (repository / "src" / "file.py").read_text() == "owner change"


def test_promotion_advances_exact_reviewed_revision(repository):
    p = packet(repository)
    working = prepare_workspace(p)
    (working / "src" / "file.py").write_text("print(2)\n")
    candidate = snapshot(p)
    assert promote(p, candidate["revision"]) == candidate["revision"]
    assert (repository / "src" / "file.py").read_text() == "print(2)\n"


def test_reconciliation_inspects_canonical_without_replaying_or_claiming_artifacts(repository):
    p = {**packet(repository), "role": "reconciler", "scope": ""}
    assert prepare_workspace(p) == repository
    observed = snapshot(p)
    assert observed["reconciliation"] is True
    assert "artifacts" not in observed
    assert observed["revision"] == p["canonical_base"]
    (repository / "src/file.py").write_text("uncertain owner change")
    with pytest.raises(ValueError, match="dirty"):
        snapshot(p)


def test_integration_repair_preserves_conflict_and_seals_a_new_reviewable_revision(repository):
    p = packet(repository)
    first = prepare_workspace(p)
    (first / "src/file.py").write_text("print(2)\n")
    candidate = snapshot(p)["revision"]
    second_packet = {**p, "task_id": "c" * 32}
    second = prepare_workspace(second_packet)
    (second / "src/file.py").write_text("print(3)\n")
    staging = snapshot(second_packet)["revision"]
    repair = {
        **p,
        "task_id": "d" * 32,
        "role": "integration_repair",
        "candidate_revision": candidate,
        "integration_base": staging,
    }
    working = prepare_workspace(repair)
    assert "<<<<<<<" in (working / "src/file.py").read_text()
    (working / "src/file.py").write_text("print(4)\n")
    merged = snapshot(repair)
    assert merged["revision"] not in {candidate, staging}
    assert git(repository, "rev-parse", "HEAD") == p["canonical_base"]
    assert len(git(working, "show", "-s", "--format=%P", "HEAD").split()) == 2
