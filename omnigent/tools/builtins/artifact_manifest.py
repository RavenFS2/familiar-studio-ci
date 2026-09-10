"""``artifact_manifest`` — freeze an artifact set before review, void it on change.

Dogfood 2026-09-03 P3-1: QA reviewed an artifact the implementer kept editing,
so the verdict described a file that no longer existed. A review is only
meaningful for one exact byte set. This tool hashes the files a review is
about (``create``) and later checks the same paths against that manifest
(``verify``): any changed, missing or added file makes the verdict ``VOID``.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from omnigent.tools.base import Tool, ToolContext

__all__ = ["ArtifactManifestTool", "build_manifest", "verify_manifest"]

_SKIP_DIRS = frozenset(
    {".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".ruff_cache"}
)
_MAX_FILES = 5000


def _sha256(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _is_link_like(path: Path) -> bool:
    """Whether *path* is a symlink or Windows junction/reparse directory."""
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(callable(is_junction) and is_junction())


def _confined_entry(path: Path, workspace: Path) -> Path:
    """Resolve one discovered entry without allowing workspace escape."""
    resolved = path.resolve()
    if not resolved.is_relative_to(workspace):
        raise ValueError(f"path is outside workspace via symlink/reparse point: {path}")
    if _is_link_like(path):
        raise ValueError(f"symlink/reparse entries are not supported in manifests: {path}")
    return resolved


def _iter_files(root: Path, *, workspace: Path | None = None) -> list[Path]:
    if root.is_file():
        return [root]
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        kept_dirs: list[str] = []
        for name in sorted(d for d in dirnames if d not in _SKIP_DIRS):
            child_dir = Path(dirpath) / name
            if workspace is not None:
                _confined_entry(child_dir, workspace)
            kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            child = Path(dirpath) / name
            out.append(_confined_entry(child, workspace) if workspace is not None else child)
            if len(out) > _MAX_FILES:
                raise ValueError(f"more than {_MAX_FILES} files under {root}; narrow the paths")
    return out


def _resolve(path_text: str, base: Path | None) -> Path:
    workspace = (base or Path.cwd()).expanduser().resolve()
    candidate = Path(path_text).expanduser()
    if not candidate.is_absolute():
        candidate = workspace / candidate
    # Preserve the caller's lexical path long enough to reject links. Calling
    # ``resolve`` first erases a root symlink's identity and lets a later
    # retarget silently keep the old target bound in the manifest.
    lexical = Path(os.path.abspath(candidate))
    if not lexical.is_relative_to(workspace):
        raise ValueError(f"path is outside workspace: {path_text}")
    current = workspace
    for part in lexical.relative_to(workspace).parts:
        current /= part
        if _is_link_like(current):
            raise ValueError(f"symlink/reparse entries are not supported in manifests: {current}")
    resolved = lexical.resolve()
    if not resolved.is_relative_to(workspace):
        raise ValueError(f"path is outside workspace: {path_text}")
    return resolved


def _manifest_digest(
    files: dict[str, dict[str, Any]],
    roots: list[dict[str, str]] | None = None,
) -> str:
    """Bind both file bytes and file-vs-directory coverage semantics."""
    if roots is None:
        # Compatibility with manifests created before root semantics were
        # recorded in their digest.
        lines = [f"{path}:{meta['sha256']}" for path, meta in sorted(files.items())]
    else:
        lines = [
            *(
                f"root:{root['kind']}:{root['path']}"
                for root in sorted(roots, key=lambda item: (item["kind"], item["path"]))
            ),
            *(f"file:{path}:{meta['sha256']}" for path, meta in sorted(files.items())),
        ]
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def build_manifest(paths: list[str], *, base: Path | None = None) -> dict[str, Any]:
    """
    Hash every file under *paths*.

    :param paths: Files or directories (relative paths resolve against *base*).
    :param base: Base directory for relative paths (the session workspace).
    :returns: ``{"files": ..., "roots": ..., "digest", "count", "total_bytes"}``.
        ``roots`` preserves whether each requested path was a file or directory;
        the digest binds that coverage metadata together with the file hashes.
    :raises FileNotFoundError: If a path does not exist.
    :raises ValueError: If the set is too large.
    """
    files: dict[str, dict[str, Any]] = {}
    roots: list[dict[str, str]] = []
    total = 0
    workspace = (base or Path.cwd()).expanduser().resolve()
    for text in paths:
        root = _resolve(text, base)
        if not root.exists():
            raise FileNotFoundError(text)
        roots.append({"path": str(root), "kind": "file" if root.is_file() else "directory"})
        for file_path in _iter_files(root, workspace=workspace):
            file_key = str(file_path)
            if file_key in files:
                continue
            digest, size = _sha256(file_path)
            files[file_key] = {"sha256": digest, "bytes": size}
            total += size
    return {
        "files": files,
        "roots": roots,
        "digest": _manifest_digest(files, roots),
        "count": len(files),
        "total_bytes": total,
    }


def verify_manifest(manifest: dict[str, Any], *, base: Path | None = None) -> dict[str, Any]:
    """
    Re-hash the files named by *manifest* and compare.

    :param manifest: A ``build_manifest`` result (or its ``files`` map).
    :param base: Base directory for relative paths.
    :returns: ``{"verdict": "INTACT" | "VOID", "changed", "missing", "added",
        "digest", "expected_digest"}``. ``added`` lists new files recursively
        under requested directory roots; siblings of requested files are out
        of scope. Legacy manifests retain their original parent-based check.
    """
    expected_files = manifest.get("files") if isinstance(manifest.get("files"), dict) else manifest
    if not isinstance(expected_files, dict):
        raise ValueError("manifest must carry a non-empty 'files' map")
    raw_roots = manifest.get("roots")
    roots: list[dict[str, str]] | None = None
    if raw_roots is not None:
        if not isinstance(raw_roots, list) or not all(
            isinstance(root, dict)
            and isinstance(root.get("path"), str)
            and root.get("kind") in {"file", "directory"}
            for root in raw_roots
        ):
            raise ValueError("manifest 'roots' must contain file/directory path entries")
        if not raw_roots:
            raise ValueError("manifest 'roots' must not be empty")
        roots = [
            {"path": str(_resolve(root["path"], base)), "kind": root["kind"]} for root in raw_roots
        ]
    elif not expected_files:
        raise ValueError("legacy manifest must carry a non-empty 'files' map")
    changed: list[str] = []
    missing: list[str] = []
    workspace = (base or Path.cwd()).expanduser().resolve()
    if roots is not None:
        for root in roots:
            root_path = Path(root["path"])
            if not root_path.exists():
                missing.append(root["path"])
            elif (root["kind"] == "file" and not root_path.is_file()) or (
                root["kind"] == "directory" and not root_path.is_dir()
            ):
                changed.append(root["path"])
    current: dict[str, dict[str, Any]] = {}
    for path_text, meta in expected_files.items():
        path = _resolve(path_text, base)
        if not path.is_file():
            missing.append(path_text)
            continue
        digest, size = _sha256(path)
        current[str(path)] = {"sha256": digest, "bytes": size}
        expected = meta.get("sha256") if isinstance(meta, dict) else None
        if digest != expected:
            changed.append(path_text)
    known = {str(_resolve(p, base)) for p in expected_files}
    if roots is None:
        # Legacy manifests did not retain whether callers supplied files or
        # directories. Preserve their original immediate-parent behavior;
        # newly-created manifests use the precise roots branch below.
        coverage_roots = sorted({_resolve(path, base).parent for path in expected_files})
        candidates = [
            child for parent in coverage_roots if parent.is_dir() for child in parent.iterdir()
        ]
    else:
        coverage_roots = [Path(root["path"]) for root in roots if root["kind"] == "directory"]
        candidates = [
            child
            for coverage_root in coverage_roots
            if coverage_root.is_dir()
            for child in _iter_files(coverage_root, workspace=workspace)
        ]
    added = sorted(
        {
            str(child.resolve())
            for child in candidates
            if child.is_file() and str(child.resolve()) not in known
        }
    )
    digest = _manifest_digest(current, roots) if current or roots is not None else None
    expected_digest = manifest.get("digest")
    digest_matches = expected_digest is None or digest == expected_digest
    intact = not changed and not missing and not added and digest_matches
    return {
        "verdict": "INTACT" if intact else "VOID",
        "changed": changed,
        "missing": missing,
        "added": added,
        "digest": digest,
        "expected_digest": expected_digest,
    }


class ArtifactManifestTool(Tool):
    """Freeze an artifact set (``create``) or check it against a manifest (``verify``)."""

    def __init__(self, config: dict[str, str] | None = None) -> None:
        self._config = dict(config or {})

    @classmethod
    def name(cls) -> str:
        """:returns: ``"artifact_manifest"``."""
        return "artifact_manifest"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description."""
        return (
            "Freeze the exact artifact set a review or QA verdict is about. mode=create hashes "
            "the given files/directories (sha256 per file plus a set digest) — pass the digest "
            "to the reviewer and record it in the report. mode=verify re-hashes the same paths "
            "against a saved manifest and answers INTACT or VOID (changed/missing/added files). "
            "A verdict on a VOID set is void: re-freeze and review again."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: OpenAI function-format tool schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "mode": {"type": "string", "enum": ["create", "verify"]},
                        "paths": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Files or directories to freeze (mode=create).",
                        },
                        "manifest": {
                            "type": "object",
                            "description": "A manifest returned by mode=create (mode=verify).",
                        },
                    },
                    "required": ["mode"],
                },
            },
        }

    def invoke(self, arguments: str, ctx: ToolContext) -> str:
        """
        :param arguments: JSON arguments (see :meth:`get_schema`).
        :param ctx: Execution context; relative paths resolve against ``ctx.workspace``.
        :returns: JSON manifest or verification result, or a JSON ``error``.
        """
        try:
            args = json.loads(arguments) if arguments else {}
        except json.JSONDecodeError as exc:
            return json.dumps({"error": f"invalid JSON arguments: {exc}"})
        if not isinstance(ctx.workspace, Path):
            return json.dumps({"error": "workspace_required"})
        base = ctx.workspace
        mode = args.get("mode")
        try:
            if mode == "create":
                paths = args.get("paths")
                if (
                    not isinstance(paths, list)
                    or not paths
                    or not all(isinstance(p, str) and p for p in paths)
                ):
                    return json.dumps({"error": "mode=create requires a non-empty 'paths' list"})
                return json.dumps(build_manifest(paths, base=base))
            if mode == "verify":
                manifest = args.get("manifest")
                if not isinstance(manifest, dict):
                    return json.dumps({"error": "mode=verify requires a 'manifest' object"})
                return json.dumps(verify_manifest(manifest, base=base))
        except FileNotFoundError as exc:
            return json.dumps({"error": "path_not_found", "path": str(exc)})
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        return json.dumps({"error": "mode must be 'create' or 'verify'"})
