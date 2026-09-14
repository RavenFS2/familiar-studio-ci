"""artifact_manifest tool (dogfood 2026-09-03 P3-1)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from omnigent.tools.base import ToolContext
from omnigent.tools.builtins import get_builtin_tool
from omnigent.tools.builtins.artifact_manifest import (
    ArtifactManifestTool,
    build_manifest,
    verify_manifest,
)


def _ctx(workspace: Path) -> ToolContext:
    return ToolContext(task_id="t", agent_id="a", workspace=workspace, conversation_id="c")


def test_manifest_freezes_and_voids_on_any_change(tmp_path: Path) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "a.txt").write_text("alpha", encoding="utf-8")
    (tmp_path / "out" / "b.txt").write_text("beta", encoding="utf-8")
    manifest = build_manifest(["out"], base=tmp_path)
    assert manifest["count"] == 2 and manifest["total_bytes"] == 9
    assert len(manifest["digest"]) == 64
    assert verify_manifest(manifest, base=tmp_path)["verdict"] == "INTACT"

    (tmp_path / "out" / "a.txt").write_text("ALPHA", encoding="utf-8")
    changed = verify_manifest(manifest, base=tmp_path)
    assert changed["verdict"] == "VOID" and changed["changed"] and not changed["missing"]

    (tmp_path / "out" / "a.txt").write_text("alpha", encoding="utf-8")
    (tmp_path / "out" / "c.txt").write_text("new", encoding="utf-8")
    added = verify_manifest(manifest, base=tmp_path)
    assert added["verdict"] == "VOID" and len(added["added"]) == 1

    (tmp_path / "out" / "c.txt").unlink()
    (tmp_path / "out" / "b.txt").unlink()
    missing = verify_manifest(manifest, base=tmp_path)
    assert missing["verdict"] == "VOID" and missing["missing"]


def test_tool_invoke_roundtrip_and_errors(tmp_path: Path) -> None:
    (tmp_path / "f.bin").write_bytes(b"\x00\x01")
    tool = ArtifactManifestTool()
    created = json.loads(
        tool.invoke(json.dumps({"mode": "create", "paths": ["f.bin"]}), _ctx(tmp_path))
    )
    assert created["count"] == 1
    verified = json.loads(
        tool.invoke(json.dumps({"mode": "verify", "manifest": created}), _ctx(tmp_path))
    )
    assert verified["verdict"] == "INTACT" and verified["digest"] == created["digest"]
    assert "error" in json.loads(
        tool.invoke(json.dumps({"mode": "create", "paths": []}), _ctx(tmp_path))
    )
    missing = json.loads(
        tool.invoke(json.dumps({"mode": "create", "paths": ["nope"]}), _ctx(tmp_path))
    )
    assert missing["error"] == "path_not_found"
    assert "error" in json.loads(tool.invoke(json.dumps({"mode": "verify"}), _ctx(tmp_path)))
    assert "error" in json.loads(tool.invoke("{bad json", _ctx(tmp_path)))


def test_explicit_file_set_does_not_claim_unlisted_siblings(tmp_path: Path) -> None:
    (tmp_path / "candidate.py").write_text("candidate", encoding="utf-8")
    (tmp_path / "unrelated.py").write_text("user file", encoding="utf-8")

    manifest = build_manifest(["candidate.py"], base=tmp_path)

    assert verify_manifest(manifest, base=tmp_path)["verdict"] == "INTACT"
    (tmp_path / "unrelated.py").write_text("user changed it", encoding="utf-8")
    assert verify_manifest(manifest, base=tmp_path)["verdict"] == "INTACT"


def test_directory_root_detects_files_added_in_new_subdirectories(tmp_path: Path) -> None:
    artifact_dir = tmp_path / "artifact"
    (artifact_dir / "existing").mkdir(parents=True)
    (artifact_dir / "existing" / "result.txt").write_text("result", encoding="utf-8")
    manifest = build_manifest(["artifact"], base=tmp_path)

    (artifact_dir / "new" / "nested").mkdir(parents=True)
    added = artifact_dir / "new" / "nested" / "extra.txt"
    added.write_text("extra", encoding="utf-8")

    verified = verify_manifest(manifest, base=tmp_path)
    assert verified["verdict"] == "VOID"
    assert str(added) in verified["added"]


def test_overlapping_roots_count_each_file_once(tmp_path: Path) -> None:
    artifact_dir = tmp_path / "artifact"
    artifact_dir.mkdir()
    result = artifact_dir / "result.txt"
    result.write_text("result", encoding="utf-8")

    manifest = build_manifest(["artifact", "artifact/result.txt"], base=tmp_path)

    assert manifest["count"] == 1
    assert manifest["total_bytes"] == len(b"result")


def test_empty_directory_roundtrip_is_intact_then_detects_first_file(tmp_path: Path) -> None:
    artifact_dir = tmp_path / "artifact"
    artifact_dir.mkdir()

    manifest = build_manifest(["artifact"], base=tmp_path)

    assert manifest["files"] == {}
    assert verify_manifest(manifest, base=tmp_path)["verdict"] == "INTACT"

    added = artifact_dir / "first.txt"
    added.write_text("first", encoding="utf-8")
    verified = verify_manifest(manifest, base=tmp_path)
    assert verified["verdict"] == "VOID"
    assert verified["added"] == [str(added)]


def test_empty_directory_manifest_is_void_when_root_disappears(tmp_path: Path) -> None:
    artifact_dir = tmp_path / "artifact"
    artifact_dir.mkdir()
    manifest = build_manifest(["artifact"], base=tmp_path)

    artifact_dir.rmdir()

    verified = verify_manifest(manifest, base=tmp_path)
    assert verified["verdict"] == "VOID"
    assert str(artifact_dir) in verified["missing"]


def test_directory_root_refuses_child_symlink_outside_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    covered = workspace / "covered"
    covered.mkdir(parents=True)
    secret = tmp_path / "secret.txt"
    secret.write_text("outside", encoding="utf-8")
    link = covered / "linked-secret.txt"
    try:
        os.symlink(secret, link)
    except OSError as exc:
        pytest.skip(f"file symlinks unavailable on this host: {exc}")

    with pytest.raises(ValueError, match="outside workspace"):
        build_manifest(["covered"], base=workspace)


def test_manifest_refuses_direct_file_symlink_root(tmp_path: Path) -> None:
    """A root link cannot erase its identity by resolving to a regular file."""
    target = tmp_path / "target.txt"
    target.write_text("target", encoding="utf-8")
    link = tmp_path / "review-me.txt"
    try:
        os.symlink(target, link)
    except OSError as exc:
        pytest.skip(f"file symlinks unavailable on this host: {exc}")

    with pytest.raises(ValueError, match="symlink/reparse"):
        build_manifest(["review-me.txt"], base=tmp_path)


def test_manifest_refuses_direct_directory_symlink_root(tmp_path: Path) -> None:
    """Directory symlink/junction roots are unsupported just like child links."""
    target = tmp_path / "target-dir"
    target.mkdir()
    (target / "result.txt").write_text("result", encoding="utf-8")
    link = tmp_path / "review-dir"
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable on this host: {exc}")

    with pytest.raises(ValueError, match="symlink/reparse"):
        build_manifest(["review-dir"], base=tmp_path)


def test_tool_refuses_paths_outside_its_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("outside", encoding="utf-8")
    tool = ArtifactManifestTool()

    relative_escape = json.loads(
        tool.invoke(json.dumps({"mode": "create", "paths": ["../secret.txt"]}), _ctx(workspace))
    )
    absolute_escape = json.loads(
        tool.invoke(json.dumps({"mode": "create", "paths": [str(secret)]}), _ctx(workspace))
    )

    assert "outside workspace" in relative_escape["error"]
    assert "outside workspace" in absolute_escape["error"]


def test_tool_requires_an_explicit_workspace() -> None:
    tool = ArtifactManifestTool()
    ctx = ToolContext(task_id="t", agent_id="a", workspace=None, conversation_id="c")

    result = json.loads(tool.invoke(json.dumps({"mode": "create", "paths": ["result.txt"]}), ctx))

    assert result == {"error": "workspace_required"}


def test_builtin_registry_exposes_artifact_manifest() -> None:
    tool = get_builtin_tool("artifact_manifest", {})
    assert tool is not None and tool.name() == "artifact_manifest"
