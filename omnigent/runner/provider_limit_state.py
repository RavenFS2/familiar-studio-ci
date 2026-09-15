"""Durable record of provider-limit waits, so a wait survives the runner process.

A provider session/usage limit holds a session in ``waiting`` and re-drives the
same turn after the reset (see ``_begin_provider_limit_wait`` in
``omnigent.runner.app``). The timer, the attempt budget and the reset moment
used to live only in that process: a runner restart forgot all three, and the
server kept showing ``waiting`` with nothing left to resume it.

This module keeps one small JSON file per runner data dir::

    <data-dir>/runner/provider-limit-waits.json
    {"<session_id>": {"agent_id": "...", "resume_at": 1788380000.0,
                      "attempts": 1, "resets_at": "13:10 UTC",
                      "message": "...", "recorded_at": 1788376400.0}}

No turn body is stored: after a restart the server re-initializes the runner's
bound sessions (``_on_runner_connect``) and the runner's crash-recovery path
re-drives the unanswered turn from the persisted history, so the record only
has to say *that* a wait is pending, *until when*, and *how many* resumes were
already spent. Writes are atomic (temp file + ``os.replace``) and every
operation is best-effort for callers: a broken state file must never take a
turn down with it, so readers treat unreadable content as "no pending waits".
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from filelock import FileLock

from omnigent.process_logging import data_dir

__all__ = [
    "PendingLimitWait",
    "clear_pending_wait",
    "default_state_path",
    "load_pending_waits",
    "record_pending_wait",
]

logger = logging.getLogger(__name__)

#: Environment override for the state file, mainly for tests and for hosts that
#: keep runner state outside the data dir.
STATE_PATH_ENV_VAR = "OMNIGENT_PROVIDER_LIMIT_STATE_PATH"


@dataclass(frozen=True)
class PendingLimitWait:
    """
    One session's pending provider-limit wait.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
    :param agent_id: The session's agent id, needed to re-initialize the
        session after a restart, e.g. ``"ag_123"``.
    :param resume_at: Unix time (seconds) at which the turn may be re-driven.
    :param attempts: Resumes already spent on this session, including the one
        this record schedules; bounds the wait→resume loop across restarts.
    :param resets_at: Human-readable reset time from the provider message,
        e.g. ``"13:10 UTC"``, or ``""`` when it could not be parsed.
    :param message: The normalized provider-limit error message, republished
        with the ``waiting`` status after a restart.
    :param recorded_at: Unix time the record was written.
    """

    session_id: str
    agent_id: str
    resume_at: float
    attempts: int
    resets_at: str
    message: str
    recorded_at: float


def default_state_path() -> Path:
    """
    Return the state file location.

    :returns: :data:`STATE_PATH_ENV_VAR` when set, else
        ``<data-dir>/runner/provider-limit-waits.json``.
    """
    override = os.environ.get(STATE_PATH_ENV_VAR)
    if override:
        return Path(override).expanduser()
    return data_dir() / "runner" / "provider-limit-waits.json"


def _read(path: Path) -> dict[str, dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError:
        logger.warning(
            "provider-limit state unreadable at %s; treating as empty", path, exc_info=True
        )
        return {}
    try:
        data = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        logger.warning("provider-limit state at %s is not valid JSON; treating as empty", path)
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, dict)}


def _write(path: Path, data: dict[str, dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".provider-limit-", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _transaction_lock(path: Path) -> FileLock:
    """Return the cross-process lock protecting one read-modify-write."""
    path.parent.mkdir(parents=True, exist_ok=True)
    return FileLock(str(path.with_name(f"{path.name}.lock")))


def _coerce(session_id: str, raw: dict[str, Any]) -> PendingLimitWait | None:
    try:
        return PendingLimitWait(
            session_id=session_id,
            agent_id=str(raw["agent_id"]),
            resume_at=float(raw["resume_at"]),
            attempts=int(raw["attempts"]),
            resets_at=str(raw.get("resets_at") or ""),
            message=str(raw.get("message") or ""),
            recorded_at=float(raw.get("recorded_at") or 0.0),
        )
    except (KeyError, TypeError, ValueError):
        logger.warning("provider-limit state: dropping malformed record for %s", session_id)
        return None


def load_pending_waits(path: Path | None = None) -> dict[str, PendingLimitWait]:
    """
    Read every pending wait.

    :param path: Override for the state file (default :func:`default_state_path`).
    :returns: Records keyed by session id; empty when there is no readable file.
    """
    target = default_state_path() if path is None else path
    out: dict[str, PendingLimitWait] = {}
    with _transaction_lock(target):
        raw_records = _read(target)
    for session_id, raw in raw_records.items():
        record = _coerce(session_id, raw)
        if record is not None:
            out[session_id] = record
    return out


def record_pending_wait(wait: PendingLimitWait, path: Path | None = None) -> None:
    """
    Write or replace one session's pending wait.

    :param wait: The record to persist.
    :param path: Override for the state file.
    :raises OSError: If the file cannot be written; callers log and continue.
    """
    target = default_state_path() if path is None else path
    with _transaction_lock(target):
        data = _read(target)
        payload = asdict(wait)
        payload.pop("session_id", None)
        data[wait.session_id] = payload
        _write(target, data)


def clear_pending_wait(session_id: str, path: Path | None = None) -> bool:
    """
    Remove one session's pending wait, if recorded.

    :param session_id: Session/conversation identifier.
    :param path: Override for the state file.
    :returns: ``True`` if a record was removed.
    :raises OSError: If the file cannot be rewritten; callers log and continue.
    """
    target = default_state_path() if path is None else path
    with _transaction_lock(target):
        data = _read(target)
        if session_id not in data:
            return False
        del data[session_id]
        _write(target, data)
        return True
