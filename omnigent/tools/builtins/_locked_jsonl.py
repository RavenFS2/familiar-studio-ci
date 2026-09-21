"""Cross-process, crash-safe JSONL storage for orchestration builtins.

The lock covers the whole store directory so a caller can read, decide, and
write one or several logs without another process observing an intermediate
state.  Pure reads never repair data or replay a pending write transaction.
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from filelock import FileLock

JsonRecord = dict[str, Any]
PathLike = str | os.PathLike[str]


class JsonlStoreError(RuntimeError):
    """Base error for the locked JSONL store."""


class JsonlCorruptionError(JsonlStoreError):
    """A JSONL file is malformed or its sequence is not contiguous."""


class PendingTransactionError(JsonlStoreError):
    """A pure read encountered a transaction that needs mutating recovery."""


class TransactionJournalError(JsonlStoreError):
    """The transaction journal is malformed and cannot be replayed safely."""


class LockedJsonlStore:
    """A folder-scoped FileLock-backed store of sequenced JSONL files.

    Records use one-based contiguous integer ``seq`` values. ``append`` assigns
    the next sequence when it is omitted and validates it when supplied.
    ``read`` is observational only. Use ``update`` for a locked read-modify-write
    cycle; its reads may quarantine and remove only a malformed final byte tail.
    """

    _JOURNAL_VERSION = 1

    def __init__(self, folder: Path, *, lock_timeout: float = 30.0) -> None:
        self.folder = folder.expanduser().resolve()
        self.lock_timeout = lock_timeout

    @property
    def journal_path(self) -> Path:
        return self.folder / ".jsonl-transaction.json"

    @property
    def lock_path(self) -> Path:
        return self.folder / ".jsonl.lock"

    def read(self, path: PathLike) -> list[JsonRecord]:
        """Read and validate a log without repairing or otherwise mutating it."""
        target = self._target(path)
        if not self.folder.exists():
            return []
        with self._lock():
            if self.journal_path.exists():
                raise PendingTransactionError(
                    f"pending JSONL transaction at {self.journal_path}; call recover()"
                )
            return self._read_unlocked(target, repair_final_tail=False)

    def read_all(self, pattern: str = "*.jsonl") -> dict[Path, list[JsonRecord]]:
        """Read a folder snapshot under one lock without recovery or repair."""
        if not self.folder.exists():
            return {}
        with self._lock():
            if self.journal_path.exists():
                raise PendingTransactionError(
                    f"pending JSONL transaction at {self.journal_path}; call recover()"
                )
            return {
                path: self._read_unlocked(path, repair_final_tail=False)
                for path in sorted(self.folder.glob(pattern))
                if path.is_file()
            }

    @contextmanager
    def update(self) -> Iterator[LockedJsonlUpdate]:
        """Open one globally locked, recovery-capable read-modify-write cycle."""
        self.folder.mkdir(parents=True, exist_ok=True)
        with self._lock():
            self._recover_unlocked()
            update = LockedJsonlUpdate(self)
            try:
                yield update
            finally:
                update._active = False

    def append(self, path: PathLike, record: Mapping[str, Any]) -> JsonRecord:
        """Atomically append one record, assigning ``seq`` when absent."""
        with self.update() as update:
            return update.append(path, record)

    def write(self, path: PathLike, records: Sequence[Mapping[str, Any]]) -> None:
        """Atomically replace one complete log after strict validation."""
        with self.update() as update:
            update.write(path, records)

    def write_many(self, writes: Mapping[PathLike, Sequence[Mapping[str, Any]]]) -> None:
        """Crash-safely replace multiple logs as one recoverable transaction."""
        with self.update() as update:
            update.write_many(writes)

    def recover(self) -> bool:
        """Replay a pending multi-file transaction. Return whether one existed."""
        if not self.folder.exists():
            return False
        with self._lock():
            return self._recover_unlocked()

    def _lock(self) -> FileLock:
        return FileLock(str(self.lock_path), timeout=self.lock_timeout)

    def _target(self, path: PathLike) -> Path:
        raw = Path(path)
        if raw.is_absolute():
            target = raw.expanduser().resolve()
        else:
            target = (self.folder / raw).resolve()
        if target == self.folder or not target.is_relative_to(self.folder):
            raise ValueError(f"JSONL path must be inside {self.folder}")
        if target in {self.journal_path, self.lock_path}:
            raise ValueError("JSONL path is reserved by the store")
        return target

    def _relative(self, target: Path) -> str:
        return target.relative_to(self.folder).as_posix()

    def _read_unlocked(self, target: Path, *, repair_final_tail: bool) -> list[JsonRecord]:
        if not target.is_file():
            return []
        payload = target.read_bytes()
        if not payload:
            return []
        lines = payload.splitlines(keepends=True)
        records: list[JsonRecord] = []
        for index, raw_line in enumerate(lines):
            line_number = index + 1
            is_final = index == len(lines) - 1
            terminated = raw_line.endswith(b"\n")
            body = raw_line[:-1] if terminated else raw_line
            if body.endswith(b"\r"):
                body = body[:-1]

            parse_error: Exception | None = None
            try:
                text = body.decode("utf-8")
                value = json.loads(text)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                parse_error = exc
                value = None

            if parse_error is not None or (is_final and not terminated):
                if not is_final:
                    raise JsonlCorruptionError(
                        f"{target}: invalid JSON at line {line_number}"
                    ) from parse_error
                if repair_final_tail:
                    self._quarantine_final_tail(
                        target,
                        valid_prefix=b"".join(lines[:index]),
                        bad_tail=b"".join(lines[index:]),
                    )
                    return records
                raise JsonlCorruptionError(
                    f"{target}: corrupt or truncated final tail at line {line_number}"
                ) from parse_error

            if not isinstance(value, dict):
                raise JsonlCorruptionError(
                    f"{target}: line {line_number} must contain a JSON object"
                )
            expected = len(records) + 1
            seq = value.get("seq")
            if isinstance(seq, bool) or not isinstance(seq, int) or seq != expected:
                raise JsonlCorruptionError(
                    f"{target}: expected seq {expected} at line {line_number}, got {seq!r}"
                )
            records.append(value)
        return records

    def _quarantine_final_tail(
        self, target: Path, *, valid_prefix: bytes, bad_tail: bytes
    ) -> None:
        quarantine_dir = self.folder / ".jsonl-quarantine"
        quarantine_dir.mkdir(parents=True, exist_ok=True)
        quarantine = quarantine_dir / f"{target.name}.{uuid.uuid4().hex}.tail"
        self._replace_bytes(quarantine, bad_tail)
        self._replace_bytes(target, valid_prefix)

    def _encode(self, records: Sequence[Mapping[str, Any]], *, target: Path) -> bytes:
        normalized = self._normalize(records, target=target)
        return b"".join(
            (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            for record in normalized
        )

    def _normalize(
        self, records: Sequence[Mapping[str, Any]], *, target: Path
    ) -> list[JsonRecord]:
        normalized: list[JsonRecord] = []
        for index, record in enumerate(records, start=1):
            if not isinstance(record, Mapping):
                raise TypeError(f"{target}: record {index} is not a mapping")
            row = dict(record)
            seq = row.get("seq")
            if isinstance(seq, bool) or not isinstance(seq, int) or seq != index:
                raise JsonlCorruptionError(
                    f"{target}: expected seq {index} at record {index}, got {seq!r}"
                )
            normalized.append(row)
        return normalized

    def _write_many_unlocked(self, writes: Mapping[PathLike, Sequence[Mapping[str, Any]]]) -> None:
        prepared: list[tuple[Path, list[JsonRecord]]] = []
        seen: set[Path] = set()
        for path, records in writes.items():
            target = self._target(path)
            if target in seen:
                raise ValueError(f"duplicate JSONL transaction target: {target}")
            seen.add(target)
            prepared.append((target, self._normalize(records, target=target)))
        if not prepared:
            return

        prepared.sort(key=lambda item: self._relative(item[0]))
        journal = {
            "version": self._JOURNAL_VERSION,
            "transaction_id": uuid.uuid4().hex,
            "writes": [
                {"path": self._relative(target), "records": records}
                for target, records in prepared
            ],
        }
        journal_payload = (
            json.dumps(journal, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        self._replace_bytes(self.journal_path, journal_payload)
        for target, records in prepared:
            self._replace_bytes(target, self._encode(records, target=target))
        self.journal_path.unlink()
        self._fsync_directory(self.folder)

    def _recover_unlocked(self) -> bool:
        if not self.journal_path.exists():
            return False
        try:
            raw = json.loads(self.journal_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or raw.get("version") != self._JOURNAL_VERSION:
                raise ValueError("unsupported journal version")
            writes = raw.get("writes")
            if not isinstance(writes, list) or not writes:
                raise ValueError("journal writes must be a non-empty list")
            prepared: list[tuple[Path, list[JsonRecord]]] = []
            seen: set[Path] = set()
            for item in writes:
                if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                    raise ValueError("invalid journal write entry")
                records = item.get("records")
                if not isinstance(records, list):
                    raise ValueError("invalid journal records")
                target = self._target(item["path"])
                if target in seen:
                    raise ValueError("duplicate journal target")
                seen.add(target)
                prepared.append((target, self._normalize(records, target=target)))
        except (JsonlStoreError, OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise TransactionJournalError(
                f"cannot recover JSONL transaction at {self.journal_path}: {exc}"
            ) from exc

        for target, records in prepared:
            self._replace_bytes(target, self._encode(records, target=target))
        self.journal_path.unlink()
        self._fsync_directory(self.folder)
        return True

    def _replace_bytes(self, path: Path, payload: bytes) -> None:
        """Atomically replace one file after flushing its complete new contents."""
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        temp = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, path)
            self._fsync_directory(path.parent)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        if os.name == "nt":
            return
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


class LockedJsonlUpdate:
    """Operations available while the store's global update lock is held."""

    def __init__(self, store: LockedJsonlStore) -> None:
        self._store = store
        self._active = True

    def _ensure_active(self) -> None:
        if not self._active:
            raise RuntimeError("JSONL update is no longer active")

    def read(self, path: PathLike) -> list[JsonRecord]:
        """Read a log, repairing only a malformed or truncated final byte tail."""
        self._ensure_active()
        return self._store._read_unlocked(self._store._target(path), repair_final_tail=True)

    def append(self, path: PathLike, record: Mapping[str, Any]) -> JsonRecord:
        """Read, sequence, and atomically replace a log under the same lock."""
        self._ensure_active()
        target = self._store._target(path)
        records = self._store._read_unlocked(target, repair_final_tail=True)
        row = dict(record)
        expected = len(records) + 1
        if "seq" not in row:
            row["seq"] = expected
        seq = row.get("seq")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq != expected:
            raise JsonlCorruptionError(
                f"{target}: expected seq {expected} for append, got {seq!r}"
            )
        updated = [*records, row]
        self._store._replace_bytes(target, self._store._encode(updated, target=target))
        return row

    def write(self, path: PathLike, records: Sequence[Mapping[str, Any]]) -> None:
        """Atomically replace one full log."""
        self._ensure_active()
        target = self._store._target(path)
        self._store._replace_bytes(target, self._store._encode(records, target=target))

    def write_many(self, writes: Mapping[PathLike, Sequence[Mapping[str, Any]]]) -> None:
        """Commit full replacements through a durable replay journal."""
        self._ensure_active()
        self._store._write_many_unlocked(writes)
