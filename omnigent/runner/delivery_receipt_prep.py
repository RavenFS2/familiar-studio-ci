"""
FS-OMNI-13 — prepare a delivery receipt's artifact set from the workspace.

Both delivery receipts ever recorded on the live server (2026-09-10) were
``NOT_READY`` for the same clerical reasons: ``MALFORMED_ARTIFACT_PATH`` and
``CANDIDATE_DIGEST_MISMATCH``. The orchestrator named artifacts by absolute
path (the gate wants canonical, workspace-relative ``/``-separated paths) and
typed a candidate digest it had no way to compute — the digest is a
domain-separated hash of every artifact's path, sha256 and size, in sorted
order. Together with the reviewer's unresolved provider family (fixed
server-side) the gate could never say ``READY_FOR_HUMAN_MERGE``, so the
delivery metric read 0 of 2 for structural reasons, not because the work was
bad.

This module lets the runner do the mechanical part before the request leaves:

- every artifact path is rendered relative to the session workspace in the
  gate's canonical form;
- ``sha256`` and ``size_bytes`` are **read from the file** — a platform
  observation the receipt can carry honestly — and a caller-supplied value
  that disagrees is a refusal, not a silent overwrite;
- ``candidate_digest`` is computed from the prepared set when the caller
  omitted it; a caller-supplied digest that disagrees is refused with the
  computed value in the message, so the orchestrator can rebind its review
  to the right candidate instead of burning a ``NOT_READY`` receipt.

What it does not do: touch the review block. ``reviewed_candidate_digest``
is the reviewer's statement about what it looked at; making it agree by
rewriting it would forge the very independence the gate exists to check.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from omnigent.orchestration.artifact_bound_delivery_gate import (
    ArtifactRef,
    compute_artifact_set_digest,
)
from omnigent.runner.artifact_observation import observe_file


class ReceiptPreparationError(ValueError):
    """The caller's artifact set cannot be turned into a truthful receipt."""


def canonical_artifact_path(raw: str, *, workspace: Path | None) -> tuple[str, Path]:
    """Render one artifact path in the gate's canonical form and locate the file.

    :param raw: The caller's path — absolute, or relative to the workspace,
        with either separator.
    :param workspace: The session workspace, or ``None`` when unknown.
    :returns: ``(canonical_path, resolved_file)``.
    :raises ReceiptPreparationError: When the path is empty, escapes the
        workspace, or is absolute while no workspace is known.
    """
    text = raw.strip()
    if not text:
        raise ReceiptPreparationError("artifact path is empty")
    candidate = Path(text.replace("\\", "/")).expanduser()
    if candidate.is_absolute():
        if workspace is None:
            raise ReceiptPreparationError(
                f"artifact {raw!r} is absolute but the session has no workspace to "
                "express it relative to"
            )
        resolved = candidate.resolve(strict=False)
        root = workspace.resolve(strict=False)
        try:
            relative = resolved.relative_to(root)
        except ValueError as exc:
            raise ReceiptPreparationError(
                f"artifact {raw!r} lies outside the session workspace {str(root)!r}"
            ) from exc
    else:
        relative = PurePosixPath(candidate.as_posix())
        if any(part in ("", ".", "..") for part in relative.parts):
            raise ReceiptPreparationError(f"artifact {raw!r} contains '.'/'..' segments")
        resolved = (workspace / relative) if workspace is not None else Path(relative)
        resolved = resolved.resolve(strict=False)
        if workspace is not None and not resolved.is_relative_to(workspace.resolve()):
            raise ReceiptPreparationError(
                f"artifact {raw!r} resolves outside the session workspace"
            )
    canonical = PurePosixPath(*relative.parts).as_posix()
    if not canonical or canonical == ".":
        raise ReceiptPreparationError(f"artifact {raw!r} names the workspace itself")
    return canonical, resolved


def prepare_artifacts(
    artifacts: Sequence[Mapping[str, Any]], *, workspace: Path | None
) -> list[dict[str, Any]]:
    """Normalise paths and read each artifact's sha256 and size from disk.

    :param artifacts: Caller-supplied ``{"path", "sha256"?, "size_bytes"?}``
        entries.
    :param workspace: The session workspace.
    :returns: Entries with canonical ``path`` and observed ``sha256`` /
        ``size_bytes``.
    :raises ReceiptPreparationError: For an unreadable file, or a
        caller-supplied digest or size that disagrees with the file.
    """
    prepared: list[dict[str, Any]] = []
    for entry in artifacts:
        raw_path = entry.get("path")
        if not isinstance(raw_path, str):
            raise ReceiptPreparationError("every artifact needs a string path")
        canonical, resolved = canonical_artifact_path(raw_path, workspace=workspace)
        if not resolved.is_file():
            raise ReceiptPreparationError(f"artifact {canonical!r} does not exist")
        try:
            size, digest = observe_file(resolved)
        except OSError as exc:
            raise ReceiptPreparationError(f"artifact {canonical!r} unreadable: {exc}") from exc
        claimed_digest = entry.get("sha256")
        if isinstance(claimed_digest, str) and claimed_digest and claimed_digest != digest:
            raise ReceiptPreparationError(
                f"artifact {canonical!r}: caller sha256 {claimed_digest[:12]}… disagrees with "
                f"the file ({digest[:12]}…); re-read the artifact before recording"
            )
        claimed_size = entry.get("size_bytes")
        if isinstance(claimed_size, int) and not isinstance(claimed_size, bool):
            if claimed_size != size:
                raise ReceiptPreparationError(
                    f"artifact {canonical!r}: caller size {claimed_size} disagrees with the "
                    f"file ({size})"
                )
        prepared.append({"path": canonical, "sha256": digest, "size_bytes": size})
    return prepared


def prepare_receipt_args(args: MutableMapping[str, Any], *, workspace: Path | None) -> None:
    """Normalise the artifact set and settle ``candidate_digest`` in place.

    :param args: The ``delivery_receipt`` tool arguments; mutated.
    :param workspace: The session workspace.
    :raises ReceiptPreparationError: When the artifact set cannot be read
        truthfully, or the caller's ``candidate_digest`` disagrees with the
        prepared set (the message carries the computed digest).
    """
    artifacts = args.get("artifacts")
    if not isinstance(artifacts, list) or not artifacts:
        return  # the gate reports EMPTY_ARTIFACT_SET itself; nothing to prepare
    prepared = prepare_artifacts(artifacts, workspace=workspace)
    computed = compute_artifact_set_digest(
        [
            ArtifactRef(path=item["path"], sha256=item["sha256"], size_bytes=item["size_bytes"])
            for item in prepared
        ]
    )
    args["artifacts"] = prepared
    claimed = args.get("candidate_digest")
    if isinstance(claimed, str) and claimed:
        if claimed != computed:
            raise ReceiptPreparationError(
                "candidate_digest disagrees with the prepared artifact set: the set "
                f"digests to {computed}. Bind the review to that digest "
                "(review.reviewed_candidate_digest) and record again."
            )
    else:
        args["candidate_digest"] = computed
