"""Provider-neutral contracts for importing cloud patches into quarantine."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from omnigent.cloud_execution.models import CloudArtifact, CloudTaskState


class QuarantineImportErrorCode(StrEnum):
    TASK_NOT_COMPLETED = "task_not_completed"
    INVALID_ARTIFACT = "invalid_artifact"
    PATCH_TOO_LARGE = "patch_too_large"
    CHECKSUM_MISMATCH = "checksum_mismatch"
    REPOSITORY_INVALID = "repository_invalid"
    REMOTE_MISMATCH = "remote_mismatch"
    BASE_MISMATCH = "base_mismatch"
    BASE_UNAVAILABLE = "base_unavailable"
    UNSAFE_PATCH = "unsafe_patch"
    MALFORMED_PATCH = "malformed_patch"
    TASK_CONFLICT = "task_conflict"
    APPLY_CHECK_FAILED = "apply_check_failed"
    APPLY_FAILED = "apply_failed"
    QUARANTINE_FAILED = "quarantine_failed"


class QuarantineImportError(Exception):
    """A fail-closed import refusal containing no subprocess output."""

    def __init__(
        self,
        code: QuarantineImportErrorCode,
        message: str,
        *,
        quarantine_path: str | None = None,
        result_ref: str | None = None,
    ) -> None:
        self.code = code
        self.quarantine_path = quarantine_path
        self.result_ref = result_ref
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class CloudPatchImport:
    """One completed provider task and its normalized patch artifact."""

    task_id: str
    state: CloudTaskState
    artifact: CloudArtifact

    def __post_init__(self) -> None:
        if not self.task_id.strip():
            raise ValueError("task_id must not be blank")


@dataclass(frozen=True, slots=True)
class LocalProjectRepository:
    """Local repository identity and exact patch base expected by the caller."""

    path: Path
    canonical_remote: str
    base_commit: str
    quarantine_root: Path
    remote_name: str = "origin"

    def __post_init__(self) -> None:
        if not self.canonical_remote.strip():
            raise ValueError("canonical_remote must not be blank")
        if not self.base_commit.strip():
            raise ValueError("base_commit must not be blank")
        if not self.remote_name.strip():
            raise ValueError("remote_name must not be blank")


@dataclass(frozen=True, slots=True)
class QuarantineImportReceipt:
    """Machine-readable proof of an isolated patch import."""

    task_id: str
    base_commit: str
    result_commit: str
    changed_paths: tuple[str, ...]
    patch_checksum: str
    commands: tuple[tuple[str, ...], ...]
    worktree_path: str
    result_ref: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "base_commit": self.base_commit,
            "result_commit": self.result_commit,
            "changed_paths": list(self.changed_paths),
            "patch_checksum": self.patch_checksum,
            "commands": [list(command) for command in self.commands],
            "worktree_path": self.worktree_path,
            "result_ref": self.result_ref,
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> QuarantineImportReceipt:
        return cls(
            task_id=str(value["task_id"]),
            base_commit=str(value["base_commit"]),
            result_commit=str(value["result_commit"]),
            changed_paths=tuple(str(path) for path in value["changed_paths"]),
            patch_checksum=str(value["patch_checksum"]),
            commands=tuple(tuple(str(part) for part in command) for command in value["commands"]),
            worktree_path=str(value["worktree_path"]),
            result_ref=str(value["result_ref"]),
        )


@dataclass(frozen=True, slots=True)
class QuarantineCleanupReceipt:
    task_id: str
    worktree_removed: bool
    ref_deleted: bool
    result_ref: str
