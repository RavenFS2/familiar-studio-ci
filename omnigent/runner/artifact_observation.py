"""Observe one file version for acceptance and delivery receipts."""

import hashlib
import os
from pathlib import Path


def _signature(stat: os.stat_result) -> tuple[int, ...]:
    # Windows stat/fstat may expose different ctime semantics. Compare ctime
    # only between the two descriptor reads, not against the path lookup.
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)


def observe_file(path: Path) -> tuple[int, str]:
    """Return size and digest, refusing detected writes or replacement during the read.

    This is an observation of a version, not a lock against future writes.
    """
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        before = os.fstat(handle.fileno())
        while chunk := handle.read(1 << 20):
            size += len(chunk)
            digest.update(chunk)
        after = os.fstat(handle.fileno())
    current = path.stat()
    if (
        size != before.st_size
        or before.st_ctime_ns != after.st_ctime_ns
        or not (_signature(before) == _signature(after) == _signature(current))
    ):
        raise OSError("artifact changed during observation; retry against a stable version")
    return size, digest.hexdigest()
