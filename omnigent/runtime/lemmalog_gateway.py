"""Transactional workspace memory around the official Lemmalog MCP binary.

Upstream loads once, writes snapshots non-atomically, ignores auto-save failures,
and does not auto-save retractions. Each call here loads a private snapshot copy
under a process-shared lock, invokes the real engine, explicitly saves mutations,
then replaces one envelope containing snapshot AND source attribution atomically.
The donor never receives the authoritative snapshot pathname.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

_OPERATIONS = {
    "context": ("lemmalog_context", "query"),
    "observe": ("lemmalog_observe", "facts"),
    "query": ("lemmalog_query", "goal"),
    "why": ("lemmalog_why", "fact"),
    "retract": ("lemmalog_retract", "facts"),
    "install_rules": ("lemmalog_install_rules", "rules"),
}
_MUTATIONS = frozenset({"observe", "retract", "install_rules"})
_MAX_STATE_BYTES = 8 * 1024 * 1024
_MAX_STDERR_BYTES = 64 * 1024
_DONOR_TIMEOUT_SECONDS = 20


def _valid_source_record(record: object) -> bool:
    if not isinstance(record, dict) or set(record) != {
        "operation",
        "session_id",
        "source",
        "observed",
        "text_sha256",
        "episode_ids",
    }:
        return False
    operation = record["operation"]
    if not isinstance(operation, str) or operation not in _MUTATIONS:
        return False
    if record["observed"] is not False:
        return False
    for field, limit in (("session_id", 128), ("source", 2048)):
        value = record[field]
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            return False
    digest = record["text_sha256"]
    if (
        not isinstance(digest, str)
        or len(digest) != 64
        or any(c not in "0123456789abcdef" for c in digest)
    ):
        return False
    episodes = record["episode_ids"]
    return (
        isinstance(episodes, list)
        and len(episodes) <= 256
        and all(
            isinstance(value, str) and 0 < len(value) <= 128 and all(ord(c) >= 32 for c in value)
            for value in episodes
        )
    )


def _run_bounded_donor(
    command: tuple[str, ...], *, input_text: str, env: dict[str, str], cwd: str
) -> tuple[subprocess.CompletedProcess[str] | None, str | None]:
    """Spool both streams independently, monitor caps, and always reap the donor.

    Regular files avoid pipe backpressure and unbounded communicate() buffers.
    Disk writes may overshoot a cap during one 10ms polling interval, but reads
    into Python memory never exceed the configured cap plus one sentinel byte.
    """
    with (
        tempfile.TemporaryFile(dir=cwd) as stdin,
        tempfile.TemporaryFile(dir=cwd) as stdout,
        tempfile.TemporaryFile(dir=cwd) as stderr,
    ):
        stdin.write(input_text.encode("utf-8"))
        stdin.seek(0)
        process = subprocess.Popen(
            command, stdin=stdin, stdout=stdout, stderr=stderr, cwd=cwd, env=env
        )
        started = time.monotonic()
        try:
            while True:
                if (
                    os.fstat(stdout.fileno()).st_size > _MAX_STATE_BYTES
                    or os.fstat(stderr.fileno()).st_size > _MAX_STDERR_BYTES
                ):
                    return None, "donor_output_too_large"
                if process.poll() is not None:
                    break
                if time.monotonic() - started >= _DONOR_TIMEOUT_SECONDS:
                    return None, "donor_timeout"
                time.sleep(0.01)
            stdout.seek(0)
            stderr.seek(0)
            out = stdout.read(_MAX_STATE_BYTES + 1)
            err = stderr.read(_MAX_STDERR_BYTES + 1)
            if len(out) > _MAX_STATE_BYTES or len(err) > _MAX_STDERR_BYTES:
                return None, "donor_output_too_large"
            return subprocess.CompletedProcess(
                command,
                process.returncode,
                out.decode("utf-8", errors="replace"),
                err.decode("utf-8", errors="replace"),
            ), None
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()


def _error(reason: str, *, unavailable: bool = False) -> dict[str, Any]:
    return {"status": "unavailable" if unavailable else "error", "reason": reason}


def execute_provenance_memory(
    arguments: dict[str, Any], *, workspace: Path, session_id: str
) -> dict[str, Any]:
    """Invoke using executable/state paths controlled only by the host environment.

    Workspace and session identity must come from ToolContext or runner state,
    never tool arguments. This synchronous API is suitable for ``to_thread``.
    """
    default_root = Path.home() / ".local/share/familiar-studio/lemmalog"
    binary = Path(os.environ.get("FS_LEMMALOG_BINARY", str(default_root / "lemmalog-mcp")))
    if not binary.is_absolute() or not binary.is_file():
        return _error("binary_missing", unavailable=True)
    state_dir = Path(os.environ.get("FS_LEMMALOG_STATE_DIR", str(default_root / "workspaces")))
    if not state_dir.is_absolute():
        return _error("state_directory_invalid", unavailable=True)
    return LemmalogGateway((str(binary),), state_dir).execute(
        arguments, workspace=workspace, session_id=session_id
    )


class LemmalogGateway:
    """One bounded transaction per MCP subprocess; no shared donor process state."""

    def __init__(self, binary_command: tuple[str, ...], state_dir: Path) -> None:
        self._command = binary_command
        self._state_dir = state_dir

    def snapshot_path(self, workspace: Path) -> Path:
        """Derive the store identity from the authoritative resolved workspace."""
        identity = os.path.normcase(str(workspace.resolve(strict=True)))
        return self._state_dir / (hashlib.sha256(identity.encode()).hexdigest() + ".json")

    def execute(
        self, arguments: dict[str, Any], *, workspace: Path, session_id: str
    ) -> dict[str, Any]:
        """Validate, serialize, invoke and commit one operation; failures remain visible."""
        operation = arguments.get("operation")
        if not isinstance(operation, str) or operation not in {"status", *_OPERATIONS}:
            return _error("invalid_operation")
        if (
            not isinstance(session_id, str)
            or not session_id.strip()
            or len(session_id) > 128
            or not workspace.is_dir()
        ):
            return _error("workspace_or_session_missing", unavailable=True)
        text = arguments.get("text", "")
        if operation != "status" and (
            not isinstance(text, str) or not text.strip() or len(text) > 16000
        ):
            return _error("text_required_max_16000")
        source = arguments.get("source", "")
        if operation in _MUTATIONS and (
            not isinstance(source, str) or not source.strip() or len(source) > 2048
        ):
            return _error("source_required_max_2048")
        budget = arguments.get("budget_tokens", 1000)
        if isinstance(budget, bool) or not isinstance(budget, int) or not 50 <= budget <= 4000:
            return _error("budget_tokens_must_be_50_to_4000")
        try:
            self._state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = self.snapshot_path(workspace)
            with FileLock(str(path) + ".lock", timeout=5):
                if path.is_symlink():
                    return _error("state_symlink_refused")
                envelope: dict[str, Any] = {"version": 1, "snapshot": "", "sources": []}
                if path.exists():
                    with path.open("rb") as stream:
                        encoded_state = stream.read(_MAX_STATE_BYTES + 1)
                    if len(encoded_state) > _MAX_STATE_BYTES:
                        return _error("state_size_exceeded")
                    envelope = json.loads(encoded_state.decode("utf-8"))
                    if (
                        not isinstance(envelope, dict)
                        or type(envelope.get("version")) is not int
                        or envelope.get("version") != 1
                        or not isinstance(envelope.get("snapshot"), str)
                        or not envelope["snapshot"]
                        or not isinstance(envelope.get("sources"), list)
                        or not all(_valid_source_record(record) for record in envelope["sources"])
                    ):
                        return _error("invalid_state_envelope")
                return self._transaction(
                    path, envelope, operation, text, source, budget, session_id
                )
        except Timeout:
            return _error("workspace_memory_busy")
        except (OSError, ValueError):
            return _error("state_io_failed")

    def _transaction(
        self,
        path: Path,
        envelope: dict[str, Any],
        operation: str,
        text: str,
        source: str,
        budget: int,
        session_id: str,
    ) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="transaction-", dir=self._state_dir) as scratch:
            private = Path(scratch) / "memory.snapshot"
            if envelope["snapshot"]:
                private.write_text(envelope["snapshot"], encoding="utf-8")
            messages: list[dict[str, Any]] = [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "familiar-studio", "version": "1"},
                    },
                }
            ]
            if operation != "status":
                tool, field = _OPERATIONS[operation]
                args: dict[str, Any] = {field: text}
                if operation == "context":
                    args["budget_tokens"] = budget
                messages.append(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": tool, "arguments": args},
                    }
                )
            if operation in _MUTATIONS:
                messages.append(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "lemmalog_save", "arguments": {}},
                    }
                )
            try:
                run, capture_error = _run_bounded_donor(
                    self._command,
                    input_text="".join(json.dumps(m) + "\n" for m in messages),
                    env={**os.environ, "LEMMALOG_MCP_PATH": str(private)},
                    cwd=scratch,
                )
            except FileNotFoundError:
                return _error("binary_missing", unavailable=True)
            if capture_error is not None or run is None:
                return _error(capture_error or "donor_failed")
            # Upstream's load failure only appears on stderr. Never commit a
            # successful-looking mutation from a process that failed loading.
            if run.returncode != 0 or run.stderr.strip():
                return _error("donor_failed")
            if len(run.stdout) > _MAX_STATE_BYTES:
                return _error("donor_output_too_large")
            try:
                responses = [json.loads(line) for line in run.stdout.splitlines() if line.strip()]
                if len(responses) != len(messages):
                    return _error("invalid_donor_response")
                for request, response in zip(messages, responses, strict=True):
                    if (
                        not isinstance(response, dict)
                        or response.get("id") != request["id"]
                        or "error" in response
                        or not isinstance(response.get("result"), dict)
                    ):
                        return _error("invalid_donor_response")
                    if response["result"].get("isError") is True:
                        content = response["result"].get("content", [])
                        detail = (
                            "\n".join(
                                item["text"]
                                for item in content
                                if isinstance(item, dict) and isinstance(item.get("text"), str)
                            )
                            if isinstance(content, list)
                            else ""
                        )
                        return {**_error("donor_rejected"), "text": detail[:2048]}
                initialized = responses[0]["result"].get("serverInfo", {})
                if initialized.get("name") != "lemmalog":
                    return _error("unexpected_donor")
            except (ValueError, AttributeError):
                return _error("invalid_donor_response")
            if operation == "status":
                return {
                    "status": "ok",
                    "engine": initialized,
                    "persistent": True,
                    "has_snapshot": bool(envelope["snapshot"]),
                }
            content = responses[1]["result"].get("content")
            if not isinstance(content, list):
                return _error("invalid_donor_response")
            result_text = "\n".join(
                item["text"]
                for item in content
                if isinstance(item, dict) and isinstance(item.get("text"), str)
            )
            # Upstream observe may accept malformed lines while returning a
            # success result. Partial assertions are not published as success.
            if operation == "observe" and "NOT asserted:" in result_text:
                return _error("facts_rejected")
            if operation in _MUTATIONS:
                if not private.is_file() or private.stat().st_size > _MAX_STATE_BYTES:
                    return _error("snapshot_not_saved")
                saved = private.read_text(encoding="utf-8")
                if not saved:
                    return _error("snapshot_not_saved")
                previous_episodes = self._episode_ids(envelope["snapshot"])
                record = {
                    "operation": operation,
                    "session_id": session_id,
                    "source": source,
                    "observed": False,
                    "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
                    "episode_ids": sorted(self._episode_ids(saved) - previous_episodes),
                }
                if not _valid_source_record(record):
                    return _error("invalid_source_record")
                envelope = {
                    "version": 1,
                    "snapshot": saved,
                    "sources": [*envelope["sources"], record],
                }
                encoded = json.dumps(envelope, ensure_ascii=False).encode("utf-8")
                if len(encoded) > _MAX_STATE_BYTES:
                    return _error("state_size_exceeded")
                pending = Path(scratch) / "envelope.json"
                with pending.open("wb") as stream:
                    stream.write(encoded)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(pending, path)
            return {
                "status": "ok",
                "operation": operation,
                "text": result_text[:16000],
                "truncated": len(result_text) > 16000,
                "source_records": envelope["sources"][-20:],
                "source_notice": "Recent source references are caller reports, not verification.",
            }

    @staticmethod
    def _episode_ids(snapshot: str) -> set[str]:
        return {
            line.split("\t", 2)[1] for line in snapshot.splitlines() if line.startswith("EP\t")
        }
