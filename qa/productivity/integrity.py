"""Local evidence integrity; hashes are not signatures or platform attestations."""

import hashlib
import json
import os
from pathlib import Path

IGNORED = {".git", "__pycache__", ".pytest_cache", ".ruff_cache"}


def digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
    ).hexdigest()


def tree_digest(root: Path) -> str:
    files = {}
    for path in sorted(root.rglob("*")):
        if any(part in IGNORED for part in path.relative_to(root).parts):
            continue
        if path.is_symlink() or path.is_junction():
            raise ValueError("Artifact links are not supported")
        if path.is_file():
            with path.open("rb") as source:
                files[path.relative_to(root).as_posix()] = hashlib.file_digest(
                    source, "sha256"
                ).hexdigest()
    return digest(files)


def write_record(path: Path, data: dict) -> dict:
    record = {**data, "digest": digest(data)}
    with path.open("x", encoding="utf-8") as target:
        json.dump(record, target, indent=2, ensure_ascii=False, allow_nan=False)
        target.write("\n")
        target.flush()
        os.fsync(target.fileno())
    return record


def read_record(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    expected = value.pop("digest")
    if digest(value) != expected:
        raise ValueError(f"Evidence digest mismatch: {path.name}")
    return {**value, "digest": expected}


def harness_digest() -> str:
    return tree_digest(Path(__file__).parent)
