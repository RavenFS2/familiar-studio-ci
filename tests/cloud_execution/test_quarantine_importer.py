from __future__ import annotations

import hashlib
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from omnigent.cloud_execution.models import CloudArtifact, CloudTaskState
from omnigent.cloud_execution.quarantine_importer import CloudPatchQuarantineImporter
from omnigent.cloud_execution.quarantine_models import (
    CloudPatchImport,
    LocalProjectRepository,
    QuarantineImportError,
    QuarantineImportErrorCode,
)


def _git(repo: Path, *args: str, input_text: str | None = None) -> str:
    completed = subprocess.run(
        ("git", *args),
        cwd=repo,
        input=input_text,
        text=True,
        check=True,
        capture_output=True,
    )
    return completed.stdout.strip()


@pytest.fixture
def project(tmp_path: Path) -> LocalProjectRepository:
    remote = tmp_path / "remote.git"
    remote.mkdir()
    _git(remote, "init", "--bare")
    repo = tmp_path / "project"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "hello.txt").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "hello.txt")
    link_blob = _git(repo, "hash-object", "-w", "--stdin", input_text="hello.txt\n")
    _git(repo, "update-index", "--add", "--cacheinfo", f"120000,{link_blob},link")
    _git(repo, "commit", "-m", "base")
    _git(repo, "remote", "add", "origin", str(remote))
    return LocalProjectRepository(
        path=repo,
        canonical_remote=str(remote),
        base_commit=_git(repo, "rev-parse", "HEAD"),
        quarantine_root=tmp_path / "quarantines",
    )


def _patch(*, replacement: str = "cloud") -> str:
    return (
        "diff --git a/hello.txt b/hello.txt\n"
        "--- a/hello.txt\n"
        "+++ b/hello.txt\n"
        "@@ -1 +1 @@\n"
        f"-hello\n+{replacement}\n"
    )


def _request(
    project: LocalProjectRepository,
    *,
    task_id: str = "task-123",
    patch: str | None = None,
    base_commit: str | None = None,
    checksum: str | None = None,
    state: CloudTaskState = CloudTaskState.COMPLETED,
) -> CloudPatchImport:
    content = _patch() if patch is None else patch
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return CloudPatchImport(
        task_id=task_id,
        state=state,
        artifact=CloudArtifact(
            kind="patch",
            media_type="text/x-diff",
            base_commit=base_commit or project.base_commit,
            patch=content,
            checksum=checksum or digest,
        ),
    )


def test_import_applies_only_in_quarantine_and_returns_machine_receipt(
    project: LocalProjectRepository,
) -> None:
    repo = project.path
    (repo / "untracked.txt").write_text("keep me\n", encoding="utf-8")
    (repo / "hello.txt").write_text("dirty source\n", encoding="utf-8")
    source_head = _git(repo, "rev-parse", "HEAD")
    source_branch = _git(repo, "branch", "--show-current")

    receipt = CloudPatchQuarantineImporter().import_patch(_request(project), project)

    assert receipt.task_id == "task-123"
    assert receipt.base_commit == project.base_commit
    assert receipt.result_commit != project.base_commit
    assert receipt.changed_paths == ("hello.txt",)
    assert receipt.patch_checksum == hashlib.sha256(_patch().encode("utf-8")).hexdigest()
    assert receipt.result_ref.startswith("refs/omnigent/cloud-imports/")
    assert _git(repo, "rev-parse", f"{receipt.result_commit}^") == project.base_commit
    assert Path(receipt.worktree_path).joinpath("hello.txt").read_text() == "cloud\n"
    assert json.loads(json.dumps(receipt.to_dict()))["result_commit"] == receipt.result_commit
    assert receipt.to_dict()["commands"] == [list(command) for command in receipt.commands]
    assert any("apply" in command and "--check" in command for command in receipt.commands)
    assert any("apply" in command and "--check" not in command for command in receipt.commands)
    assert all("core.hooksPath=/dev/null" in command for command in receipt.commands)
    assert not any({"fetch", "pull", "push"} & set(command) for command in receipt.commands)
    assert _git(repo, "rev-parse", "HEAD") == source_head
    assert _git(repo, "branch", "--show-current") == source_branch
    assert (repo / "hello.txt").read_text(encoding="utf-8") == "dirty source\n"
    assert (repo / "untracked.txt").read_text(encoding="utf-8") == "keep me\n"


@pytest.mark.parametrize(
    ("name", "patch"),
    [
        (
            "absolute",
            "diff --git a/hello.txt /tmp/owned\n"
            "--- a/hello.txt\n+++ /tmp/owned\n@@ -1 +1 @@\n-hello\n+bad\n",
        ),
        (
            "traversal",
            "diff --git a/hello.txt b/../owned\n"
            "--- a/hello.txt\n+++ b/../owned\n@@ -1 +1 @@\n-hello\n+bad\n",
        ),
        (
            "git metadata",
            "diff --git a/hello.txt b/.git/config\n"
            "--- a/hello.txt\n+++ b/.git/config\n@@ -1 +1 @@\n-hello\n+bad\n",
        ),
        (
            "gitmodules",
            "diff --git a/.gitmodules b/.gitmodules\nnew file mode 100644\n"
            "--- /dev/null\n+++ b/.gitmodules\n@@ -0,0 +1 @@\n+unsafe\n",
        ),
        (
            "control character",
            "diff --git a/hello.txt b/bad\x01name\n"
            "--- a/hello.txt\n+++ b/bad\x01name\n@@ -1 +1 @@\n-hello\n+bad\n",
        ),
        (
            "symlink",
            "diff --git a/link b/link\nnew file mode 120000\n"
            "--- /dev/null\n+++ b/link\n@@ -0,0 +1 @@\n+hello.txt\n",
        ),
        (
            "submodule",
            "diff --git a/vendor b/vendor\nnew file mode 160000\n"
            "--- /dev/null\n+++ b/vendor\n@@ -0,0 +1 @@\n"
            "+Subproject commit 0000000000000000000000000000000000000000\n",
        ),
        (
            "binary",
            "diff --git a/image.png b/image.png\nnew file mode 100644\n"
            "index 0000000..1111111\nGIT binary patch\nliteral 1\nAc${\n",
        ),
        (
            "rename",
            "diff --git a/hello.txt b/moved.txt\nsimilarity index 100%\n"
            "rename from hello.txt\nrename to moved.txt\n",
        ),
        (
            "malformed",
            "diff --git a/hello.txt b/hello.txt\n@@ this is not a hunk @@\n",
        ),
    ],
)
def test_malicious_patch_corpus_fails_closed(
    project: LocalProjectRepository, name: str, patch: str
) -> None:
    with pytest.raises(QuarantineImportError) as raised:
        CloudPatchQuarantineImporter().import_patch(_request(project, patch=patch), project)

    assert raised.value.code in {
        QuarantineImportErrorCode.UNSAFE_PATCH,
        QuarantineImportErrorCode.MALFORMED_PATCH,
    }, name
    assert _git(project.path, "rev-parse", "HEAD") == project.base_commit


def test_rejects_non_completed_task(project: LocalProjectRepository) -> None:
    with pytest.raises(QuarantineImportError) as raised:
        CloudPatchQuarantineImporter().import_patch(
            _request(project, state=CloudTaskState.RUNNING), project
        )

    assert raised.value.code is QuarantineImportErrorCode.TASK_NOT_COMPLETED


def test_rejects_checksum_mismatch(project: LocalProjectRepository) -> None:
    with pytest.raises(QuarantineImportError) as raised:
        CloudPatchQuarantineImporter().import_patch(_request(project, checksum="0" * 64), project)

    assert raised.value.code is QuarantineImportErrorCode.CHECKSUM_MISMATCH


def test_rejects_patch_larger_than_byte_limit(project: LocalProjectRepository) -> None:
    patch = _patch(replacement="é" * 40_000)
    with pytest.raises(QuarantineImportError) as raised:
        CloudPatchQuarantineImporter(max_patch_bytes=65_536).import_patch(
            _request(project, patch=patch), project
        )

    assert raised.value.code is QuarantineImportErrorCode.PATCH_TOO_LARGE


def test_rejects_stale_or_unavailable_base(project: LocalProjectRepository) -> None:
    stale = "f" * 40
    stale_project = LocalProjectRepository(
        path=project.path,
        canonical_remote=project.canonical_remote,
        base_commit=stale,
        quarantine_root=project.quarantine_root,
    )
    with pytest.raises(QuarantineImportError) as raised:
        CloudPatchQuarantineImporter().import_patch(
            _request(stale_project, base_commit=stale), stale_project
        )

    assert raised.value.code is QuarantineImportErrorCode.BASE_UNAVAILABLE


def test_rejects_artifact_base_that_does_not_match_project(
    project: LocalProjectRepository,
) -> None:
    old_base = project.base_commit
    (project.path / "later.txt").write_text("later\n", encoding="utf-8")
    _git(project.path, "add", "later.txt")
    _git(project.path, "commit", "-m", "advance local base")
    current_base = _git(project.path, "rev-parse", "HEAD")
    advanced_project = LocalProjectRepository(
        path=project.path,
        canonical_remote=project.canonical_remote,
        base_commit=current_base,
        quarantine_root=project.quarantine_root,
    )
    with pytest.raises(QuarantineImportError) as raised:
        CloudPatchQuarantineImporter().import_patch(
            _request(project, base_commit=old_base), advanced_project
        )

    assert raised.value.code is QuarantineImportErrorCode.BASE_MISMATCH


def test_rejects_canonical_remote_mismatch(project: LocalProjectRepository) -> None:
    mismatched = LocalProjectRepository(
        path=project.path,
        canonical_remote="https://example.com/other/repo.git",
        base_commit=project.base_commit,
        quarantine_root=project.quarantine_root,
    )
    with pytest.raises(QuarantineImportError) as raised:
        CloudPatchQuarantineImporter().import_patch(_request(project), mismatched)

    assert raised.value.code is QuarantineImportErrorCode.REMOTE_MISMATCH


def test_accepts_equivalent_scp_remote_and_canonical_identity(
    project: LocalProjectRepository,
) -> None:
    _git(project.path, "remote", "set-url", "origin", "git@github.com:acme/widgets.git")
    canonical_project = LocalProjectRepository(
        path=project.path,
        canonical_remote="github.com/acme/widgets",
        base_commit=project.base_commit,
        quarantine_root=project.quarantine_root,
    )

    receipt = CloudPatchQuarantineImporter().import_patch(_request(project), canonical_project)

    assert receipt.base_commit == project.base_commit


def test_rejects_quarantine_root_inside_users_worktree(
    project: LocalProjectRepository,
) -> None:
    unsafe_project = LocalProjectRepository(
        path=project.path,
        canonical_remote=project.canonical_remote,
        base_commit=project.base_commit,
        quarantine_root=project.path / "quarantines",
    )

    with pytest.raises(QuarantineImportError) as raised:
        CloudPatchQuarantineImporter().import_patch(_request(project), unsafe_project)

    assert raised.value.code is QuarantineImportErrorCode.REPOSITORY_INVALID
    assert not unsafe_project.quarantine_root.exists()


def test_cleanup_refuses_to_remove_a_worktree_nested_in_users_checkout(
    project: LocalProjectRepository,
) -> None:
    unsafe_root = project.path / "quarantines"
    task_id = "task-123"
    task_key = hashlib.sha256(task_id.encode("utf-8")).hexdigest()
    nested_worktree = unsafe_root / task_key / "worktree"
    nested_worktree.parent.mkdir(parents=True)
    _git(
        project.path,
        "worktree",
        "add",
        "--detach",
        str(nested_worktree),
        project.base_commit,
    )
    unsafe_project = LocalProjectRepository(
        path=project.path,
        canonical_remote=project.canonical_remote,
        base_commit=project.base_commit,
        quarantine_root=unsafe_root,
    )

    with pytest.raises(QuarantineImportError) as raised:
        CloudPatchQuarantineImporter().cleanup(unsafe_project, task_id)

    assert raised.value.code is QuarantineImportErrorCode.REPOSITORY_INVALID
    assert nested_worktree.exists()


def test_rejects_quarantine_root_inside_linked_worktrees_common_git_dir(
    project: LocalProjectRepository,
) -> None:
    linked = project.path.parent / "linked-project"
    _git(
        project.path,
        "worktree",
        "add",
        "--detach",
        str(linked),
        project.base_commit,
    )
    linked_project = LocalProjectRepository(
        path=linked,
        canonical_remote=project.canonical_remote,
        base_commit=project.base_commit,
        quarantine_root=project.path / ".git" / "quarantines",
    )

    with pytest.raises(QuarantineImportError) as raised:
        CloudPatchQuarantineImporter().import_patch(_request(project), linked_project)

    assert raised.value.code is QuarantineImportErrorCode.REPOSITORY_INVALID
    assert not linked_project.quarantine_root.exists()


def test_git_hooks_cannot_run_during_quarantine_import(
    project: LocalProjectRepository,
) -> None:
    marker = project.path.parent / "hook-ran"
    hook = project.path / ".git" / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n", encoding="utf-8")
    hook.chmod(0o755)

    CloudPatchQuarantineImporter().import_patch(_request(project), project)

    assert not marker.exists()


def test_git_clean_filters_cannot_execute_artifact_content(
    project: LocalProjectRepository,
) -> None:
    attributes = project.path / ".gitattributes"
    attributes.write_text("hello.txt filter=pwn\n", encoding="utf-8")
    _git(project.path, "add", ".gitattributes")
    _git(project.path, "commit", "-m", "add attributes")
    filtered_project = LocalProjectRepository(
        path=project.path,
        canonical_remote=project.canonical_remote,
        base_commit=_git(project.path, "rev-parse", "HEAD"),
        quarantine_root=project.quarantine_root,
    )
    marker = project.path.parent / "filter-ran"
    _git(project.path, "config", "filter.pwn.clean", f"touch '{marker}'; cat")

    with pytest.raises(QuarantineImportError) as raised:
        CloudPatchQuarantineImporter().import_patch(_request(filtered_project), filtered_project)

    assert raised.value.code is QuarantineImportErrorCode.REPOSITORY_INVALID
    assert not marker.exists()


def test_import_supports_text_file_addition_and_deletion(
    project: LocalProjectRepository,
) -> None:
    patch = (
        "diff --git a/hello.txt b/hello.txt\n"
        "deleted file mode 100644\n"
        "--- a/hello.txt\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        "-hello\n"
        "diff --git a/new.txt b/new.txt\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/new.txt\n"
        "@@ -0,0 +1 @@\n"
        "+new\n"
    )

    receipt = CloudPatchQuarantineImporter().import_patch(_request(project, patch=patch), project)

    assert receipt.changed_paths == ("hello.txt", "new.txt")
    assert not Path(receipt.worktree_path, "hello.txt").exists()
    assert Path(receipt.worktree_path, "new.txt").read_text(encoding="utf-8") == "new\n"


def test_apply_check_failure_preserves_recoverable_quarantine(
    project: LocalProjectRepository,
) -> None:
    bad_context = _patch().replace("-hello", "-not-present")
    importer = CloudPatchQuarantineImporter()
    with pytest.raises(QuarantineImportError) as raised:
        importer.import_patch(_request(project, patch=bad_context), project)

    assert raised.value.code is QuarantineImportErrorCode.APPLY_CHECK_FAILED
    assert raised.value.quarantine_path is not None
    assert Path(raised.value.quarantine_path).exists()
    cleanup = importer.cleanup(project, "task-123")
    assert cleanup.worktree_removed is True
    assert cleanup.ref_deleted is False
    deleted = importer.cleanup(project, "task-123", delete_ref=True)
    assert deleted.ref_deleted is True


def test_same_import_is_idempotent_but_conflicting_reuse_fails(
    project: LocalProjectRepository,
) -> None:
    importer = CloudPatchQuarantineImporter()
    request = _request(project)
    first = importer.import_patch(request, project)

    assert importer.import_patch(request, project) == first
    with pytest.raises(QuarantineImportError) as raised:
        importer.import_patch(_request(project, patch=_patch(replacement="different")), project)
    assert raised.value.code is QuarantineImportErrorCode.TASK_CONFLICT


def test_rejects_patch_to_symlink_already_present_at_base(
    project: LocalProjectRepository,
) -> None:
    hidden_symlink_patch = (
        "diff --git a/link b/link\n--- a/link\n+++ b/link\n@@ -1 +1 @@\n-hello.txt\n+owned\n"
    )

    with pytest.raises(QuarantineImportError) as raised:
        CloudPatchQuarantineImporter().import_patch(
            _request(project, patch=hidden_symlink_patch), project
        )

    assert raised.value.code is QuarantineImportErrorCode.UNSAFE_PATCH


def test_import_remains_idempotent_after_recoverable_cleanup(
    project: LocalProjectRepository,
) -> None:
    importer = CloudPatchQuarantineImporter()
    request = _request(project)
    first = importer.import_patch(request, project)
    importer.cleanup(project, request.task_id)

    assert importer.import_patch(request, project) == first


def test_idempotency_rejects_a_result_ref_moved_after_receipt(
    project: LocalProjectRepository,
) -> None:
    importer = CloudPatchQuarantineImporter()
    request = _request(project)
    first = importer.import_patch(request, project)
    _git(project.path, "update-ref", first.result_ref, project.base_commit)

    with pytest.raises(QuarantineImportError) as raised:
        importer.import_patch(request, project)

    assert raised.value.code is QuarantineImportErrorCode.TASK_CONFLICT


def test_concurrent_tasks_get_distinct_worktrees_and_refs(
    project: LocalProjectRepository,
) -> None:
    importer = CloudPatchQuarantineImporter()
    requests = (
        _request(project, task_id="task-a", patch=_patch(replacement="alpha")),
        _request(project, task_id="task-b", patch=_patch(replacement="beta")),
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        receipts = tuple(
            pool.map(lambda request: importer.import_patch(request, project), requests)
        )

    assert len({receipt.worktree_path for receipt in receipts}) == 2
    assert len({receipt.result_ref for receipt in receipts}) == 2
    assert {
        Path(receipt.worktree_path).joinpath("hello.txt").read_text(encoding="utf-8")
        for receipt in receipts
    } == {"alpha\n", "beta\n"}


def test_cleanup_retains_result_ref_until_explicit_deletion(
    project: LocalProjectRepository,
) -> None:
    importer = CloudPatchQuarantineImporter()
    receipt = importer.import_patch(_request(project), project)

    retained = importer.cleanup(project, receipt.task_id)
    assert retained.worktree_removed is True
    assert retained.ref_deleted is False
    assert _git(project.path, "rev-parse", receipt.result_ref) == receipt.result_commit

    deleted = importer.cleanup(project, receipt.task_id, delete_ref=True)
    assert deleted.worktree_removed is False
    assert deleted.ref_deleted is True
    result = subprocess.run(
        ("git", "rev-parse", "--verify", receipt.result_ref),
        cwd=project.path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0


def test_conflicting_preexisting_ref_is_never_deleted_by_cleanup(
    project: LocalProjectRepository,
) -> None:
    task_id = "task-123"
    task_key = hashlib.sha256(task_id.encode("utf-8")).hexdigest()
    result_ref = f"refs/omnigent/cloud-imports/{task_key}"
    _git(project.path, "update-ref", result_ref, project.base_commit)
    importer = CloudPatchQuarantineImporter()

    with pytest.raises(QuarantineImportError):
        importer.import_patch(_request(project, task_id=task_id), project)
    with pytest.raises(QuarantineImportError) as raised:
        importer.cleanup(project, task_id, delete_ref=True)

    assert raised.value.code is QuarantineImportErrorCode.TASK_CONFLICT
    assert _git(project.path, "rev-parse", result_ref) == project.base_commit


def test_cleanup_refuses_to_delete_an_owned_ref_moved_after_receipt(
    project: LocalProjectRepository,
) -> None:
    importer = CloudPatchQuarantineImporter()
    receipt = importer.import_patch(_request(project), project)
    _git(project.path, "update-ref", receipt.result_ref, project.base_commit)

    with pytest.raises(QuarantineImportError) as raised:
        importer.cleanup(project, receipt.task_id, delete_ref=True)

    assert raised.value.code is QuarantineImportErrorCode.TASK_CONFLICT
    assert _git(project.path, "rev-parse", receipt.result_ref) == project.base_commit
