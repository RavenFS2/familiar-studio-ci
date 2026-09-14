"""The runner prepares a receipt's artifact set from the workspace (FS-OMNI-13).

Both live receipts failed on ``MALFORMED_ARTIFACT_PATH`` and
``CANDIDATE_DIGEST_MISMATCH``: absolute paths and a digest the orchestrator
could not compute. These tests pin the preparation that removes the clerical
failures without touching the reviewer's statement.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from omnigent.orchestration.artifact_bound_delivery_gate import (
    ArtifactRef,
    compute_artifact_set_digest,
)
from omnigent.runner.delivery_receipt_prep import (
    ReceiptPreparationError,
    canonical_artifact_path,
    prepare_artifacts,
    prepare_receipt_args,
)


def test_artifact_link_cannot_escape_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    (outside / "private.txt").write_bytes(b"outside")
    link = workspace / "linked"
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside)], check=True, capture_output=True
        )
    else:
        link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ReceiptPreparationError, match="outside"):
        prepare_artifacts([{"path": "linked/private.txt"}], workspace=workspace)


def _write(root: Path, relative: str, data: bytes) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class TestCanonicalArtifactPath:
    def test_absolute_path_inside_the_workspace_becomes_relative_posix(
        self, tmp_path: Path
    ) -> None:
        target = _write(tmp_path, "docs/ARCH.md", b"x")
        canonical, resolved = canonical_artifact_path(str(target), workspace=tmp_path)
        assert canonical == "docs/ARCH.md"
        assert resolved == target

    def test_backslashes_are_normalised(self, tmp_path: Path) -> None:
        _write(tmp_path, "src/app.py", b"x")
        canonical, _ = canonical_artifact_path("src\\app.py", workspace=tmp_path)
        assert canonical == "src/app.py"

    def test_a_path_outside_the_workspace_is_refused(self, tmp_path: Path) -> None:
        outside = tmp_path.parent / "elsewhere.txt"
        with pytest.raises(ReceiptPreparationError, match="outside the session workspace"):
            canonical_artifact_path(str(outside), workspace=tmp_path)

    def test_dot_segments_are_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ReceiptPreparationError, match="segments"):
            canonical_artifact_path("../secret", workspace=tmp_path)

    def test_absolute_without_a_workspace_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ReceiptPreparationError, match="no workspace"):
            canonical_artifact_path(str(tmp_path / "a"), workspace=None)


class TestPrepareArtifacts:
    def test_digest_and_size_are_read_from_the_file(self, tmp_path: Path) -> None:
        _write(tmp_path, "src/app.py", b"hello")
        prepared = prepare_artifacts([{"path": "src/app.py"}], workspace=tmp_path)
        assert prepared == [
            {"path": "src/app.py", "sha256": hashlib.sha256(b"hello").hexdigest(), "size_bytes": 5}
        ]

    def test_a_missing_file_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ReceiptPreparationError, match="does not exist"):
            prepare_artifacts([{"path": "gone.py"}], workspace=tmp_path)

    def test_a_disagreeing_caller_digest_is_refused_not_overwritten(self, tmp_path: Path) -> None:
        _write(tmp_path, "a.py", b"real")
        with pytest.raises(ReceiptPreparationError, match="disagrees with the file"):
            prepare_artifacts([{"path": "a.py", "sha256": "0" * 64}], workspace=tmp_path)

    def test_a_disagreeing_caller_size_is_refused(self, tmp_path: Path) -> None:
        _write(tmp_path, "a.py", b"real")
        with pytest.raises(ReceiptPreparationError, match="size 99 disagrees"):
            prepare_artifacts([{"path": "a.py", "size_bytes": 99}], workspace=tmp_path)


class TestPrepareReceiptArgs:
    def test_the_candidate_digest_is_computed_when_omitted(self, tmp_path: Path) -> None:
        _write(tmp_path, "b.py", b"bb")
        _write(tmp_path, "a.py", b"a")
        args = {"artifacts": [{"path": str(tmp_path / "b.py")}, {"path": "a.py"}]}
        prepare_receipt_args(args, workspace=tmp_path)
        expected = compute_artifact_set_digest(
            [
                ArtifactRef(path="a.py", sha256=hashlib.sha256(b"a").hexdigest(), size_bytes=1),
                ArtifactRef(path="b.py", sha256=hashlib.sha256(b"bb").hexdigest(), size_bytes=2),
            ]
        )
        assert args["candidate_digest"] == expected
        assert [item["path"] for item in args["artifacts"]] == ["b.py", "a.py"]

    def test_a_matching_caller_digest_is_kept(self, tmp_path: Path) -> None:
        _write(tmp_path, "a.py", b"a")
        digest = compute_artifact_set_digest(
            [ArtifactRef(path="a.py", sha256=hashlib.sha256(b"a").hexdigest(), size_bytes=1)]
        )
        args = {"artifacts": [{"path": "a.py"}], "candidate_digest": digest}
        prepare_receipt_args(args, workspace=tmp_path)
        assert args["candidate_digest"] == digest

    def test_a_disagreeing_caller_digest_is_refused_with_the_computed_value(
        self, tmp_path: Path
    ) -> None:
        """No NOT_READY receipt is burned on a clerical mistake; the fix is in the message."""
        _write(tmp_path, "a.py", b"a")
        expected = compute_artifact_set_digest(
            [ArtifactRef(path="a.py", sha256=hashlib.sha256(b"a").hexdigest(), size_bytes=1)]
        )
        args = {"artifacts": [{"path": "a.py"}], "candidate_digest": "9" * 64}
        with pytest.raises(ReceiptPreparationError) as excinfo:
            prepare_receipt_args(args, workspace=tmp_path)
        assert expected in str(excinfo.value)
        assert "reviewed_candidate_digest" in str(excinfo.value)

    def test_the_review_block_is_never_touched(self, tmp_path: Path) -> None:
        _write(tmp_path, "a.py", b"a")
        review = {"reviewed_candidate_digest": "5" * 64, "verdict": "APPROVE"}
        args = {"artifacts": [{"path": "a.py"}], "review": dict(review)}
        prepare_receipt_args(args, workspace=tmp_path)
        assert args["review"] == review

    def test_an_empty_artifact_set_is_left_for_the_gate(self, tmp_path: Path) -> None:
        args: dict[str, object] = {"artifacts": []}
        prepare_receipt_args(args, workspace=tmp_path)
        assert args == {"artifacts": []}
