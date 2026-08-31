"""Fail-closed local quarantine for completed cloud patch artifacts."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shlex
import subprocess
from pathlib import Path, PurePosixPath
from typing import Final, Never
from urllib.parse import unquote, urlsplit

from omnigent.cloud_execution.models import CloudTaskState
from omnigent.cloud_execution.quarantine_models import (
    CloudPatchImport,
    LocalProjectRepository,
    QuarantineCleanupReceipt,
    QuarantineImportError,
    QuarantineImportErrorCode,
    QuarantineImportReceipt,
)

DEFAULT_MAX_PATCH_BYTES: Final = 65_536
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")
_HUNK_RE = re.compile(r"@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@(?: .*)?\Z")
_UNSAFE_METADATA = (
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
    "similarity index ",
    "dissimilarity index ",
    "GIT binary patch",
    "Binary files ",
)


class CloudPatchQuarantineImporter:
    """Validate and commit a patch without touching the user's checkout."""

    def __init__(self, *, max_patch_bytes: int = DEFAULT_MAX_PATCH_BYTES) -> None:
        if max_patch_bytes < 1:
            raise ValueError("max_patch_bytes must be positive")
        self._max_patch_bytes = max_patch_bytes

    def import_patch(
        self, request: CloudPatchImport, project: LocalProjectRepository
    ) -> QuarantineImportReceipt:
        patch, checksum = self._validate_artifact(request, project)
        commands: list[tuple[str, ...]] = []
        repo = project.path.resolve(strict=True)
        self._verify_repository(repo, project, commands)
        quarantine_root = self._quarantine_root(repo, project, commands)
        changed_paths = self._validate_patch(repo, project.base_commit, patch, commands)
        task_key = _task_key(request.task_id)
        task_root = quarantine_root / task_key
        worktree = task_root / "worktree"
        receipt_path = task_root / "receipt.json"
        ownership_path = task_root / "ownership.json"
        result_ref = f"refs/omnigent/cloud-imports/{task_key}"

        if task_root.exists():
            receipt = self._load_receipt(receipt_path)
            if (
                receipt is not None
                and self._matches(
                    receipt, request, project, checksum, changed_paths, worktree, result_ref
                )
                and self._receipt_state_is_valid(repo, receipt, worktree, commands)
            ):
                return receipt
            raise QuarantineImportError(
                QuarantineImportErrorCode.TASK_CONFLICT,
                "task quarantine already exists with different or incomplete state",
                quarantine_path=str(worktree),
                result_ref=result_ref,
            )
        if self._ref_exists(repo, result_ref, commands):
            raise QuarantineImportError(
                QuarantineImportErrorCode.TASK_CONFLICT,
                "task result ref already exists without owned quarantine state",
                quarantine_path=str(worktree),
                result_ref=result_ref,
            )

        try:
            task_root.mkdir(parents=True)
        except FileExistsError as exc:
            raise QuarantineImportError(
                QuarantineImportErrorCode.TASK_CONFLICT,
                "task quarantine was created concurrently",
                quarantine_path=str(worktree),
                result_ref=result_ref,
            ) from exc

        try:
            self._write_ownership(
                ownership_path,
                request.task_id,
                project.base_commit,
                checksum,
                result_ref,
                owned=False,
            )
            ref_created = self._run_git(
                repo,
                ("update-ref", result_ref, project.base_commit, "0" * 40),
                commands,
            )
            if ref_created.returncode != 0:
                raise QuarantineImportError(
                    QuarantineImportErrorCode.TASK_CONFLICT,
                    "task result ref was created concurrently",
                    quarantine_path=str(worktree),
                    result_ref=result_ref,
                )
            self._write_ownership(
                ownership_path,
                request.task_id,
                project.base_commit,
                checksum,
                result_ref,
                owned=True,
            )
            self._require_success(
                repo,
                ("worktree", "add", "--detach", str(worktree), project.base_commit),
                commands,
            )
            checked = self._run_git(
                worktree,
                ("apply", "--check", "--whitespace=nowarn", "-"),
                commands,
                input_bytes=patch,
            )
            if checked.returncode != 0:
                raise QuarantineImportError(
                    QuarantineImportErrorCode.APPLY_CHECK_FAILED,
                    "patch does not apply cleanly to the exact base",
                    quarantine_path=str(worktree),
                    result_ref=result_ref,
                )
            applied = self._run_git(
                worktree,
                ("apply", "--index", "--whitespace=nowarn", "-"),
                commands,
                input_bytes=patch,
            )
            if applied.returncode != 0:
                raise QuarantineImportError(
                    QuarantineImportErrorCode.APPLY_FAILED,
                    "patch application failed after a successful check",
                    quarantine_path=str(worktree),
                    result_ref=result_ref,
                )
            actual_paths = self._changed_paths(worktree, commands)
            if actual_paths != changed_paths:
                raise QuarantineImportError(
                    QuarantineImportErrorCode.UNSAFE_PATCH,
                    "applied paths differ from validated patch paths",
                    quarantine_path=str(worktree),
                    result_ref=result_ref,
                )
            commit_env = {
                "GIT_AUTHOR_NAME": "Omnigent Cloud Importer",
                "GIT_AUTHOR_EMAIL": "noreply@omnigent.ai",
                "GIT_COMMITTER_NAME": "Omnigent Cloud Importer",
                "GIT_COMMITTER_EMAIL": "noreply@omnigent.ai",
            }
            self._require_success(
                worktree,
                (
                    "commit",
                    "--no-verify",
                    "--no-gpg-sign",
                    "-m",
                    f"Import cloud task {request.task_id}",
                ),
                commands,
                extra_env=commit_env,
            )
            result_commit = (
                self._output(worktree, ("rev-parse", "HEAD"), commands).decode("ascii").strip()
            )
            self._require_success(
                repo,
                ("update-ref", result_ref, result_commit, project.base_commit),
                commands,
            )
            receipt = QuarantineImportReceipt(
                task_id=request.task_id,
                base_commit=project.base_commit,
                result_commit=result_commit,
                changed_paths=changed_paths,
                patch_checksum=checksum,
                commands=tuple(commands),
                worktree_path=str(worktree),
                result_ref=result_ref,
            )
            self._write_receipt(receipt_path, receipt)
            return receipt
        except QuarantineImportError:
            raise
        except (OSError, ValueError) as exc:
            raise QuarantineImportError(
                QuarantineImportErrorCode.QUARANTINE_FAILED,
                "quarantine creation failed",
                quarantine_path=str(worktree),
                result_ref=result_ref,
            ) from exc

    def cleanup(
        self,
        project: LocalProjectRepository,
        task_id: str,
        *,
        delete_ref: bool = False,
    ) -> QuarantineCleanupReceipt:
        repo = project.path.resolve(strict=True)
        commands: list[tuple[str, ...]] = []
        quarantine_root = self._quarantine_root(repo, project, commands)
        task_key = _task_key(task_id)
        task_root = quarantine_root / task_key
        worktree = task_root / "worktree"
        ownership_path = task_root / "ownership.json"
        result_ref = f"refs/omnigent/cloud-imports/{task_key}"
        expected_ref_commit: str | None = None
        if delete_ref and not self._owns_ref(
            ownership_path, task_id, project.base_commit, result_ref
        ):
            raise QuarantineImportError(
                QuarantineImportErrorCode.TASK_CONFLICT,
                "ref deletion requires matching quarantine ownership",
                quarantine_path=str(worktree),
                result_ref=result_ref,
            )
        if delete_ref and self._ref_exists(repo, result_ref, commands):
            receipt = self._load_receipt(task_root / "receipt.json")
            if receipt is None:
                expected_ref_commit = project.base_commit
            elif (
                receipt.task_id == task_id
                and receipt.base_commit == project.base_commit
                and receipt.result_ref == result_ref
                and _COMMIT_RE.fullmatch(receipt.result_commit) is not None
            ):
                expected_ref_commit = receipt.result_commit
            else:
                raise QuarantineImportError(
                    QuarantineImportErrorCode.TASK_CONFLICT,
                    "receipt does not prove ownership of the task result ref",
                    quarantine_path=str(worktree),
                    result_ref=result_ref,
                )
            actual_ref_commit = (
                self._output(repo, ("rev-parse", "--verify", result_ref), commands)
                .decode("ascii")
                .strip()
            )
            if actual_ref_commit != expected_ref_commit:
                raise QuarantineImportError(
                    QuarantineImportErrorCode.TASK_CONFLICT,
                    "task result ref moved after quarantine creation",
                    quarantine_path=str(worktree),
                    result_ref=result_ref,
                )
        removed = False
        if worktree.exists():
            self._require_success(repo, ("worktree", "remove", "--force", str(worktree)), commands)
            removed = True
        deleted = False
        if expected_ref_commit is not None:
            deletion = self._run_git(
                repo,
                ("update-ref", "-d", result_ref, expected_ref_commit),
                commands,
            )
            if deletion.returncode != 0:
                raise QuarantineImportError(
                    QuarantineImportErrorCode.TASK_CONFLICT,
                    "task result ref changed during cleanup",
                    quarantine_path=str(worktree),
                    result_ref=result_ref,
                )
            deleted = True
        return QuarantineCleanupReceipt(task_id, removed, deleted, result_ref)

    def _quarantine_root(
        self,
        repo: Path,
        project: LocalProjectRepository,
        commands: list[tuple[str, ...]],
    ) -> Path:
        quarantine_root = project.quarantine_root.resolve()
        if quarantine_root == repo or quarantine_root.is_relative_to(repo):
            raise QuarantineImportError(
                QuarantineImportErrorCode.REPOSITORY_INVALID,
                "quarantine root must be outside the user's worktree",
            )
        common_git_dir_raw = (
            self._output(repo, ("rev-parse", "--git-common-dir"), commands).decode("utf-8").strip()
        )
        common_git_dir = Path(common_git_dir_raw)
        if not common_git_dir.is_absolute():
            common_git_dir = repo / common_git_dir
        common_git_dir = common_git_dir.resolve(strict=True)
        if quarantine_root == common_git_dir or quarantine_root.is_relative_to(common_git_dir):
            raise QuarantineImportError(
                QuarantineImportErrorCode.REPOSITORY_INVALID,
                "quarantine root must be outside Git metadata",
            )
        return quarantine_root

    def _validate_artifact(
        self, request: CloudPatchImport, project: LocalProjectRepository
    ) -> tuple[bytes, str]:
        if request.state is not CloudTaskState.COMPLETED:
            raise QuarantineImportError(
                QuarantineImportErrorCode.TASK_NOT_COMPLETED,
                "cloud task is not completed",
            )
        artifact = request.artifact
        if (
            artifact.kind != "patch"
            or artifact.media_type not in {"text/x-diff", "text/x-patch"}
            or artifact.patch is None
            or artifact.text is not None
        ):
            raise QuarantineImportError(
                QuarantineImportErrorCode.INVALID_ARTIFACT,
                "artifact is not a supported text patch",
            )
        patch = artifact.patch.encode("utf-8")
        if not patch or len(patch) > self._max_patch_bytes:
            raise QuarantineImportError(
                QuarantineImportErrorCode.PATCH_TOO_LARGE,
                "patch exceeds the configured byte limit",
            )
        checksum_match = _SHA256_RE.fullmatch(artifact.checksum or "")
        if checksum_match is None:
            raise QuarantineImportError(
                QuarantineImportErrorCode.INVALID_ARTIFACT,
                "artifact requires a canonical sha256 checksum",
            )
        checksum = hashlib.sha256(patch).hexdigest()
        if not hmac.compare_digest(checksum, artifact.checksum or ""):
            raise QuarantineImportError(
                QuarantineImportErrorCode.CHECKSUM_MISMATCH,
                "artifact checksum does not match its patch bytes",
            )
        if artifact.base_commit != project.base_commit:
            raise QuarantineImportError(
                QuarantineImportErrorCode.BASE_MISMATCH,
                "artifact base does not match the local project contract",
            )
        if _COMMIT_RE.fullmatch(project.base_commit) is None:
            raise QuarantineImportError(
                QuarantineImportErrorCode.BASE_MISMATCH,
                "project base must be an exact lowercase commit SHA",
            )
        return patch, checksum

    def _verify_repository(
        self,
        repo: Path,
        project: LocalProjectRepository,
        commands: list[tuple[str, ...]],
    ) -> None:
        try:
            top_level = Path(
                self._output(repo, ("rev-parse", "--show-toplevel"), commands)
                .decode("utf-8")
                .strip()
            ).resolve(strict=True)
        except (OSError, UnicodeDecodeError, QuarantineImportError) as exc:
            raise QuarantineImportError(
                QuarantineImportErrorCode.REPOSITORY_INVALID,
                "project path is not a local Git worktree",
            ) from exc
        if top_level != repo:
            raise QuarantineImportError(
                QuarantineImportErrorCode.REPOSITORY_INVALID,
                "project path must identify the Git worktree root",
            )
        filters = self._run_git(
            repo,
            (
                "config",
                "--local",
                "--get-regexp",
                r"^filter\..*\.(clean|smudge|process)$",
            ),
            commands,
        )
        if filters.returncode not in {0, 1}:
            raise QuarantineImportError(
                QuarantineImportErrorCode.REPOSITORY_INVALID,
                "repository filter configuration could not be inspected safely",
            )
        if filters.stdout:
            raise QuarantineImportError(
                QuarantineImportErrorCode.REPOSITORY_INVALID,
                "repository configures external content filters",
            )
        actual_remote = (
            self._output(repo, ("config", "--get", f"remote.{project.remote_name}.url"), commands)
            .decode("utf-8")
            .strip()
        )
        try:
            actual_identity = _canonical_remote(actual_remote, repo)
            expected_identity = _canonical_remote(project.canonical_remote, repo)
        except ValueError as exc:
            raise QuarantineImportError(
                QuarantineImportErrorCode.REMOTE_MISMATCH,
                "repository remote identity is invalid",
            ) from exc
        if actual_identity != expected_identity:
            raise QuarantineImportError(
                QuarantineImportErrorCode.REMOTE_MISMATCH,
                "repository remote does not match the project contract",
            )
        available = self._run_git(
            repo, ("cat-file", "-e", f"{project.base_commit}^{{commit}}"), commands
        )
        if available.returncode != 0:
            raise QuarantineImportError(
                QuarantineImportErrorCode.BASE_UNAVAILABLE,
                "exact base commit is unavailable locally",
            )
        resolved = (
            self._output(repo, ("rev-parse", f"{project.base_commit}^{{commit}}"), commands)
            .decode("ascii")
            .strip()
        )
        if resolved != project.base_commit:
            raise QuarantineImportError(
                QuarantineImportErrorCode.BASE_MISMATCH,
                "local base does not resolve to the exact project commit",
            )

    def _validate_patch(
        self,
        repo: Path,
        base_commit: str,
        patch: bytes,
        commands: list[tuple[str, ...]],
    ) -> tuple[str, ...]:
        text = patch.decode("utf-8")
        if "\x00" in text or "\r" in text:
            self._unsafe("patch contains prohibited control bytes")
        saw_diff = False
        saw_hunk = False
        header_paths: set[str] = set()
        for line in text.splitlines():
            if any(line.startswith(prefix) for prefix in _UNSAFE_METADATA):
                self._unsafe("patch uses unsupported binary or rename metadata")
            if line.startswith(("old mode ", "new mode ", "new file mode ", "deleted file mode ")):
                mode = line.rsplit(" ", 1)[-1]
                if mode not in {"100644", "100755"}:
                    self._unsafe("patch uses a symlink, gitlink, or invalid mode")
            if line.startswith("index "):
                fields = line.split()
                if len(fields) == 3 and fields[2] not in {"100644", "100755"}:
                    self._unsafe("patch uses a symlink, gitlink, or invalid mode")
            if line.startswith("diff --git "):
                saw_diff = True
                try:
                    parts = shlex.split(line)
                except ValueError:
                    self._malformed("patch has a malformed diff header")
                if len(parts) != 4 or parts[:2] != ["diff", "--git"]:
                    self._malformed("patch has a malformed diff header")
                header_paths.add(_safe_patch_path(parts[2], "a/"))
                header_paths.add(_safe_patch_path(parts[3], "b/"))
            elif line.startswith(("--- ", "+++ ")):
                raw = line[4:].split("\t", 1)[0]
                if raw != "/dev/null":
                    prefix = "a/" if line.startswith("--- ") else "b/"
                    header_paths.add(_safe_patch_path(raw, prefix))
            elif line.startswith("@@"):
                if _HUNK_RE.fullmatch(line) is None:
                    self._malformed("patch has a malformed hunk header")
                saw_hunk = True
        if not saw_diff or not saw_hunk:
            self._malformed("patch requires a Git diff and at least one text hunk")

        parsed = self._run_git(
            repo, ("apply", "--numstat", "-z", "-"), commands, input_bytes=patch
        )
        if parsed.returncode != 0:
            self._malformed("Git rejected the patch structure")
        paths: set[str] = set()
        for record in parsed.stdout.split(b"\0"):
            if not record:
                continue
            fields = record.split(b"\t", 2)
            if len(fields) != 3 or fields[0] == b"-" or fields[1] == b"-":
                self._unsafe("patch contains binary or malformed path statistics")
            try:
                path = fields[2].decode("utf-8")
            except UnicodeDecodeError:
                self._unsafe("patch path is not UTF-8")
            paths.add(_safe_repository_path(path))
        if not paths or paths != header_paths:
            self._malformed("patch headers and changed paths do not agree")
        changed_paths = tuple(sorted(paths))
        tree_entries = self._output(
            repo,
            ("ls-tree", "-z", base_commit, "--", *changed_paths),
            commands,
        )
        for entry in tree_entries.split(b"\0"):
            if entry.startswith((b"120000 ", b"160000 ")):
                self._unsafe("patch targets a symlink or submodule in the base tree")
        return changed_paths

    def _changed_paths(self, worktree: Path, commands: list[tuple[str, ...]]) -> tuple[str, ...]:
        output = self._output(
            worktree,
            ("diff", "--cached", "--name-only", "-z", "--no-ext-diff"),
            commands,
        )
        try:
            return tuple(
                sorted(
                    _safe_repository_path(item.decode("utf-8"))
                    for item in output.split(b"\0")
                    if item
                )
            )
        except UnicodeDecodeError as exc:
            raise QuarantineImportError(
                QuarantineImportErrorCode.UNSAFE_PATCH,
                "applied patch produced a non-UTF-8 path",
            ) from exc

    def _run_git(
        self,
        cwd: Path,
        args: tuple[str, ...],
        commands: list[tuple[str, ...]],
        *,
        input_bytes: bytes | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        env = _git_environment(cwd, extra_env)
        actual = (
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "commit.gpgSign=false",
            *args,
        )
        commands.append(actual)
        try:
            return subprocess.run(
                actual,
                cwd=cwd,
                env=env,
                input=input_bytes,
                check=False,
                capture_output=True,
            )
        except OSError as exc:
            raise QuarantineImportError(
                QuarantineImportErrorCode.QUARANTINE_FAILED,
                "local Git command could not be started",
            ) from exc

    def _require_success(
        self,
        cwd: Path,
        args: tuple[str, ...],
        commands: list[tuple[str, ...]],
        *,
        extra_env: dict[str, str] | None = None,
    ) -> None:
        if self._run_git(cwd, args, commands, extra_env=extra_env).returncode != 0:
            raise QuarantineImportError(
                QuarantineImportErrorCode.QUARANTINE_FAILED,
                "local Git quarantine command failed",
            )

    def _output(self, cwd: Path, args: tuple[str, ...], commands: list[tuple[str, ...]]) -> bytes:
        result = self._run_git(cwd, args, commands)
        if result.returncode != 0:
            raise QuarantineImportError(
                QuarantineImportErrorCode.QUARANTINE_FAILED,
                "local Git inspection command failed",
            )
        return result.stdout

    def _ref_exists(self, repo: Path, result_ref: str, commands: list[tuple[str, ...]]) -> bool:
        return (
            self._run_git(
                repo, ("show-ref", "--verify", "--quiet", result_ref), commands
            ).returncode
            == 0
        )

    @staticmethod
    def _matches(
        receipt: QuarantineImportReceipt,
        request: CloudPatchImport,
        project: LocalProjectRepository,
        checksum: str,
        changed_paths: tuple[str, ...],
        worktree: Path,
        result_ref: str,
    ) -> bool:
        return (
            receipt.task_id == request.task_id
            and receipt.base_commit == project.base_commit
            and receipt.patch_checksum == checksum
            and receipt.changed_paths == changed_paths
            and receipt.worktree_path == str(worktree)
            and receipt.result_ref == result_ref
        )

    def _receipt_state_is_valid(
        self,
        repo: Path,
        receipt: QuarantineImportReceipt,
        worktree: Path,
        commands: list[tuple[str, ...]],
    ) -> bool:
        try:
            result_ref_commit = (
                self._output(repo, ("rev-parse", "--verify", receipt.result_ref), commands)
                .decode("ascii")
                .strip()
            )
            if result_ref_commit != receipt.result_commit:
                return False
            if worktree.exists():
                worktree_commit = (
                    self._output(worktree, ("rev-parse", "HEAD"), commands).decode("ascii").strip()
                )
                if worktree_commit != receipt.result_commit:
                    return False
            return True
        except (UnicodeDecodeError, QuarantineImportError):
            return False

    @staticmethod
    def _load_receipt(path: Path) -> QuarantineImportReceipt | None:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                return None
            return QuarantineImportReceipt.from_dict(value)
        except (OSError, ValueError, KeyError, TypeError):
            return None

    @staticmethod
    def _write_receipt(path: Path, receipt: QuarantineImportReceipt) -> None:
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(receipt.to_dict(), sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        temporary.replace(path)

    @staticmethod
    def _write_ownership(
        path: Path,
        task_id: str,
        base_commit: str,
        checksum: str,
        result_ref: str,
        *,
        owned: bool,
    ) -> None:
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(
                {
                    "task_id": task_id,
                    "base_commit": base_commit,
                    "patch_checksum": checksum,
                    "result_ref": result_ref,
                    "state": "owned" if owned else "pending",
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n",
            encoding="utf-8",
        )
        temporary.replace(path)

    @staticmethod
    def _owns_ref(
        path: Path,
        task_id: str,
        base_commit: str,
        result_ref: str,
    ) -> bool:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return (
            isinstance(value, dict)
            and value.get("task_id") == task_id
            and value.get("base_commit") == base_commit
            and value.get("result_ref") == result_ref
            and value.get("state") == "owned"
            and isinstance(value.get("patch_checksum"), str)
            and _SHA256_RE.fullmatch(value["patch_checksum"]) is not None
        )

    @staticmethod
    def _unsafe(message: str) -> Never:
        raise QuarantineImportError(QuarantineImportErrorCode.UNSAFE_PATCH, message)

    @staticmethod
    def _malformed(message: str) -> Never:
        raise QuarantineImportError(QuarantineImportErrorCode.MALFORMED_PATCH, message)


def _task_key(task_id: str) -> str:
    return hashlib.sha256(task_id.encode("utf-8")).hexdigest()


def _safe_patch_path(raw: str, prefix: str) -> str:
    if "\\" in raw or not raw.startswith(prefix):
        raise QuarantineImportError(
            QuarantineImportErrorCode.UNSAFE_PATCH, "patch path has an unsafe prefix"
        )
    return _safe_repository_path(raw[len(prefix) :])


def _safe_repository_path(raw: str) -> str:
    if not raw or raw.startswith(("/", "\\")) or "\\" in raw:
        raise QuarantineImportError(
            QuarantineImportErrorCode.UNSAFE_PATCH, "patch path is absolute or empty"
        )
    if any(ord(character) < 32 or ord(character) == 127 for character in raw):
        raise QuarantineImportError(
            QuarantineImportErrorCode.UNSAFE_PATCH, "patch path contains control characters"
        )
    path = PurePosixPath(raw)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise QuarantineImportError(
            QuarantineImportErrorCode.UNSAFE_PATCH, "patch path contains traversal"
        )
    if any(part.casefold() in {".git", ".gitmodules"} for part in path.parts):
        raise QuarantineImportError(
            QuarantineImportErrorCode.UNSAFE_PATCH, "patch path targets Git metadata"
        )
    if len(path.parts[0]) == 2 and path.parts[0][1] == ":":
        raise QuarantineImportError(
            QuarantineImportErrorCode.UNSAFE_PATCH, "patch path contains a drive prefix"
        )
    return path.as_posix()


def _canonical_remote(value: str, repo: Path) -> str:
    remote = value.strip()
    if not remote or any(ord(character) < 32 for character in remote):
        raise ValueError("invalid remote")
    scp_match = re.fullmatch(r"(?:([^@/:]+)@)?([^/:]+):(.+)", remote)
    if scp_match and "://" not in remote:
        user, host, path = scp_match.groups()
        if user not in {None, "git"}:
            raise ValueError("credential-bearing remote")
        return _remote_identity(host, path)
    parsed = urlsplit(remote)
    if parsed.scheme:
        scheme = parsed.scheme.casefold()
        if scheme == "file":
            if parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise ValueError("invalid file remote")
            return f"file://{Path(unquote(parsed.path)).resolve()}"
        if scheme not in {"https", "ssh", "git"} or not parsed.hostname:
            raise ValueError("unsupported remote")
        if parsed.password or (scheme == "https" and parsed.username):
            raise ValueError("credential-bearing remote")
        if parsed.username not in {None, "git"}:
            raise ValueError("unsupported remote user")
        if parsed.query or parsed.fragment:
            raise ValueError("invalid remote suffix")
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError("invalid remote port") from exc
        default_port = {"https": 443, "ssh": 22, "git": 9418}[scheme]
        return _remote_identity(
            parsed.hostname,
            parsed.path,
            port=None if port in {None, default_port} else port,
        )
    canonical_match = re.fullmatch(r"([^/]+)/(.+)", remote)
    if canonical_match:
        host, path = canonical_match.groups()
        if "." in host or host.casefold() == "localhost":
            return _remote_identity(host, path)
    path = Path(remote)
    if not path.is_absolute():
        path = repo / path
    return f"file://{path.resolve()}"


def _remote_identity(host: str, path: str, port: int | None = None) -> str:
    normalized_path = unquote(path).strip("/")
    if normalized_path.endswith(".git"):
        normalized_path = normalized_path[:-4]
    if not normalized_path or any(part in {"", ".", ".."} for part in normalized_path.split("/")):
        raise ValueError("invalid remote path")
    normalized_host = host.casefold()
    if port is not None:
        normalized_host = f"{normalized_host}:{port}"
    return f"{normalized_host}/{normalized_path}"


def _git_environment(cwd: Path, extra: dict[str, str] | None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never",
        "HOME": str(cwd),
    }
    if os.name == "nt" and "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    if extra:
        env.update(extra)
    return env
