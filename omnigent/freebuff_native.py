"""Bounded Linux tmux driver for the stock, free Freebuff interactive CLI.

Every turn owns a fresh process/chat. No SDK, API credential extraction, model
override, terminal transcript return, or acknowledgement-as-completion path.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import BinaryIO

_CHECKPOINT_ERROR = (
    "The session ended before this response completed. Partial progress has been preserved."
)
_MAX_STATE_BYTES = 32 * 1024 * 1024
_BUSY = re.compile(r"(?:thinking|working|connecting|retrying)\.\.\.|high demand.*in line")
_INPUT = "Enter a coding task or / for commands"
_MODEL = "GLM 5.3 Flash"
_ADMISSION_FILE = "omnigent-freebuff-admission.json"
_STREAM_ERROR = (
    "Agent run error: The connection kept dropping mid-response after several retries. "
    "Please check your network connection and try again."
)


def _plain_pane(pane: str) -> str:
    return "\n".join(line.strip(" \t│╭╮╰╯─") for line in pane.splitlines())


def _daily_selection(pane: str) -> tuple[int, int] | None:
    pane = _plain_pane(pane)
    daily = re.search(r"\bFREE\s*·\s*(\d+)/(\d+) Freebucks daily", pane)
    selected = re.search(r"(?m)^\s*›\s*GLM 5\.3 Flash[^\n]*\n\s*(\d+) Freebucks/hr", pane)
    if not daily or not selected:
        return None
    return int(daily[1]), int(selected[1])


def _remaining_seconds(pane: str) -> int | None:
    match = re.search(r"GLM 5\.3 Flash\s*·\s*((?:\d+[hms]\s*)+)left", pane)
    if not match:
        return None
    scale = {"h": 3600, "m": 60, "s": 1}
    return sum(int(value) * scale[unit] for value, unit in re.findall(r"(\d+)([hms])", match[1]))


def _valid_admission(receipt: object, now: float) -> bool:
    if not isinstance(receipt, dict) or receipt.get("model") != _MODEL:
        return False
    keys = ("admitted_at", "expires_at", "daily_before", "price")
    if any(
        isinstance(receipt.get(key), bool)
        or not isinstance(receipt.get(key), (float, int))
        or not math.isfinite(receipt[key])
        for key in keys
    ):
        return False
    return (
        receipt["admitted_at"] <= now < receipt["expires_at"] <= receipt["admitted_at"] + 3600
        and receipt["daily_before"] >= receipt["price"] >= 0
    )


def write_free_admission(
    config_home: Path,
    *,
    admitted_at: float,
    expires_at: float,
    daily_before: int,
    price: int,
) -> None:
    """Persist a witnessed free admission, including operator-observed evidence.

    Call ONLY after a daily-funded picker selection has reached the editor.
    This receipt is local provenance, not a new provider entitlement grant.
    """
    receipt = {
        "model": _MODEL,
        "admitted_at": admitted_at,
        "expires_at": expires_at,
        "daily_before": daily_before,
        "price": price,
    }
    if not _valid_admission(receipt, time.time()):
        raise NativeFreebuffError("FREE_ENTITLEMENT_REQUIRED")
    descriptor, name = tempfile.mkstemp(prefix=".freebuff-admission-", dir=config_home)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(receipt, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, config_home / _ADMISSION_FILE)
    finally:
        temporary.unlink(missing_ok=True)


def validate_free_admission(config_home: Path, pane: str, *, now: float | None = None) -> bool:
    """Accept only the still-live model/time window of an observed free admission."""
    now = time.time() if now is None else now
    path = config_home / _ADMISSION_FILE
    try:
        if path.is_symlink() or path.stat().st_size > 4096:
            return False
        receipt = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return False
    remaining = _remaining_seconds(pane)
    return (
        _valid_admission(receipt, now)
        and remaining is not None
        and 0 < remaining <= receipt["expires_at"] - now + 120
    )


def _startup_action(pane: str) -> str | None:
    """Navigate only the observed stock intro and a funded daily-free GLM slot."""
    pane = _plain_pane(pane)
    if "Meet Freebucks" in pane and "Shown once. Press any key to continue" in pane:
        return "Escape"
    if "Press Enter to continue in a new session" in pane and re.search(
        r"Change model\s+Esc", pane
    ):
        # Enter on the ended banner can rejoin/fallback without showing the
        # daily balance. Escape returns to the separately validated picker.
        return "Escape"
    if "Freebucks/hr" not in pane:
        return None
    selected = _daily_selection(pane)
    if selected is None or selected[0] < selected[1]:
        raise NativeFreebuffError("FREE_ENTITLEMENT_REQUIRED")
    return "Enter"


class NativeFreebuffError(RuntimeError):
    """Sanitized adapter failure; no provider message or transcript is exposed."""

    def __init__(self, code: str, *, state: bytes | None = None) -> None:
        self.code = code
        self.state = state
        super().__init__(f"Freebuff: {code}")


def _failure_code(text: str) -> str:
    lower = text.lower()
    quota_words = (
        "quota",
        "rate limit",
        "out of credits",
        "insufficient credits",
        "resourceexhausted",
    )
    if any(word in lower for word in quota_words):
        return "QUOTA_EXHAUSTED"
    auth_words = ("unauthorized", "authentication", "log in", "login", "invalid api key")
    if any(word in lower for word in auth_words):
        return "AUTH_REQUIRED"
    return "UPSTREAM_ERROR"


def _user_has_nonce(message: dict, nonce: str) -> bool:
    """Stock Freebuff stores long pasted prompts as full text attachments."""
    content = message.get("content")
    if isinstance(content, str) and nonce in content:
        return True
    attachments = message.get("textAttachments")
    if not isinstance(attachments, list):
        return False
    return any(
        isinstance(attachment, dict)
        and isinstance(attachment.get("content"), str)
        and nonce in attachment["content"]
        for attachment in attachments
    )


def _read_only_history(state: dict, nonces: tuple[str, ...]) -> set[str] | None:
    """Check the SDK ledger too: the TUI hides inline/delegated tool calls."""
    session = state.get("sessionState")
    main = session.get("mainAgentState") if isinstance(session, dict) else None
    if not isinstance(main, dict) or main.get("subagents") != [] or main.get("childRunIds") != []:
        return None
    history = main.get("messageHistory")
    if not isinstance(history, list) or not history:
        return None
    calls: set[str] = set()
    results: set[str] = set()
    user_text: list[str] = []
    for message in history:
        if not isinstance(message, dict):
            return None
        role = message.get("role")
        content = message.get("content")
        if role not in ("user", "assistant", "tool") or not isinstance(content, list):
            return None
        if role == "tool":
            call_id = message.get("toolCallId")
            if (
                message.get("toolName") != "read_files"
                or not isinstance(call_id, str)
                or call_id not in calls
                or call_id in results
                or not content
            ):
                return None
            results.add(call_id)
        for block in content:
            if not isinstance(block, dict):
                return None
            kind = block.get("type")
            if isinstance(block.get("text"), str) and "<conversation_summary>" in block["text"]:
                return None
            if role == "user" and kind == "text" and isinstance(block.get("text"), str):
                user_text.append(block["text"])
            elif (role == "assistant" and kind in ("text", "reasoning")) or (
                role == "tool" and kind in ("json", "text")
            ):
                continue
            elif role == "assistant" and kind == "tool-call":
                call_id = block.get("toolCallId")
                if (
                    block.get("toolName") != "read_files"
                    or not isinstance(call_id, str)
                    or not call_id
                    or call_id in calls
                ):
                    return None
                calls.add(call_id)
            else:
                return None
    # Original request must survive compaction; recovery request must have
    # entered the new SDK state, not only the separately flushed UI messages.
    if not user_text or nonces[0] not in user_text[0]:
        return None
    if any(not any(nonce in text for text in user_text) for nonce in nonces):
        return None
    return calls if calls == results else None


def _read_result(
    chat: Path,
    nonce: str,
    *,
    recoveries: tuple[str, ...] = (),
    previous_state: bytes | None = None,
) -> str | None:
    """Read a consistent fresh-turn response; a checkpoint is never success.

    Freebuff atomically writes run-state before messages, separately. Recheck
    both files and their write ordering so the new success state cannot bless
    the preceding partial transcript. `isComplete` is deliberately not used:
    Freebuff persists before setting it and sets it on interrupted restores.
    """
    paths = [chat / "run-state.json", chat / "chat-messages.json"]
    try:
        if any(path.is_symlink() for path in paths):
            return None
        before = [path.stat() for path in paths]
        if any(stat.st_size > _MAX_STATE_BYTES for stat in before):
            raise NativeFreebuffError("STATE_TOO_LARGE")
        if before[1].st_mtime_ns < before[0].st_mtime_ns:
            return None
        state_bytes, message_bytes = [path.read_bytes() for path in paths]
        if state_bytes == previous_state:
            return None
        state, messages = json.loads(state_bytes), json.loads(message_bytes)
        after = [path.stat() for path in paths]
        if any(
            (a.st_size, a.st_mtime_ns, a.st_ino) != (b.st_size, b.st_mtime_ns, b.st_ino)
            for a, b in zip(before, after, strict=True)
        ):
            return None
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict) or not isinstance(messages, list):
        return None
    users = [
        i
        for i, message in enumerate(messages)
        if isinstance(message, dict) and message.get("variant") == "user"
    ]
    expected = (nonce, *recoveries)
    if len(users) != len(expected) or any(
        not _user_has_nonce(messages[index], token)
        for index, token in zip(users, expected, strict=True)
    ):
        return None
    output = state.get("output")
    if not isinstance(output, dict) or not state.get("traceSessionId"):
        return None
    if output.get("type") == "error":
        error = str(output.get("message", ""))
        if error == _CHECKPOINT_ERROR:
            return None
        if error.split("\n", 1)[0] == _STREAM_ERROR:
            # Only a completed read_files call is known read-only. Missing,
            # in-flight, unknown or mutating tool history forbids auto-resume.
            ledger_calls = _read_only_history(state, expected)
            visible_calls: set[str] = set()
            safe = ledger_calls is not None
            for message in messages:
                if not isinstance(message, dict) or message.get("variant") not in ("user", "ai"):
                    safe = False
                    break
                if message["variant"] == "user":
                    continue
                blocks = message.get("blocks")
                if not isinstance(blocks, list):
                    safe = False
                    break
                for block in blocks:
                    if (
                        not isinstance(block, dict)
                        or not isinstance(block.get("type"), str)
                        or block.get("type") not in {"text", "mode-divider", "tool"}
                        or (
                            block["type"] == "tool"
                            and (
                                block.get("toolName") != "read_files"
                                or not isinstance(block.get("output"), str)
                                or block.get("pendingExecution", False) is not False
                            )
                        )
                    ):
                        safe = False
                    elif block["type"] == "tool":
                        call_id = block.get("toolCallId")
                        if not isinstance(call_id, str) or call_id in visible_calls:
                            safe = False
                        else:
                            visible_calls.add(call_id)
            safe = safe and visible_calls == ledger_calls
            raise NativeFreebuffError(
                "STREAM_INTERRUPTED" if safe else "PARTIAL_EXECUTION", state=state_bytes
            )
        raise NativeFreebuffError(_failure_code(error))
    if output.get("type") not in {"lastMessage", "allMessages", "structuredOutput"}:
        return None
    answers = [
        message
        for message in messages[users[-1] + 1 :]
        if isinstance(message, dict) and message.get("variant") == "ai"
    ]
    for message in reversed(answers):
        if message.get("userError"):
            raise NativeFreebuffError(_failure_code(str(message["userError"])))
        blocks = message.get("blocks")
        if isinstance(blocks, list) and blocks:
            text = "\n".join(
                block["content"]
                for block in blocks
                if isinstance(block, dict)
                and block.get("type") == "text"
                and block.get("textType") != "reasoning"
                and isinstance(block.get("content"), str)
            ).strip()
        else:
            text = str(message.get("content", "")).strip()
        if text:
            return text
    return None


class NativeFreebuff:
    """Run isolated Freebuff turns, serialized across the account's single slot."""

    def __init__(self, cwd: Path, timeout: float = 600) -> None:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        self.cwd = cwd.resolve()
        self.timeout = timeout
        self._home = Path.home() / ".config" / "manicode"
        self._chat_root = self._home / "projects" / self.cwd.name / "chats"
        self._binary = self._home / "freebuff"
        self._tmux = ""
        self._nonce = ""
        self._temp: tempfile.TemporaryDirectory[str] | None = None
        self._socket: Path | None = None
        self._lock_file: BinaryIO | None = None
        self._cancelled = asyncio.Event()
        self._active: asyncio.Task | None = None
        self._cleanup_lock = asyncio.Lock()
        self._poll_interval = 0.2
        self._recovery_delay = 3.0

    def _preflight(self) -> None:
        if not sys.platform.startswith("linux"):
            raise NativeFreebuffError("UNSUPPORTED_HOST")
        if not self.cwd.is_dir():
            raise NativeFreebuffError("WORKSPACE_UNAVAILABLE")
        try:
            with self._binary.open("rb") as binary:
                native = binary.read(4) == b"\x7fELF"
        except OSError:
            native = False
        tmux = shutil.which("tmux")
        if not native or not os.access(self._binary, os.X_OK) or not tmux:
            raise NativeFreebuffError("CLI_UNAVAILABLE")
        assert isinstance(tmux, str)
        self._tmux = str(Path(tmux).resolve())
        if not (self._home / "credentials.json").is_file():
            raise NativeFreebuffError("AUTH_REQUIRED")

    def _acquire_lock(self) -> None:
        import fcntl

        lock = (self._home / "omnigent-freebuff-account.lock").open("a+b")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock.close()
            raise NativeFreebuffError("WORKSPACE_BUSY") from None
        self._lock_file = lock

    async def _invoke(self, *args: str, data: bytes | None = None, check: bool = True) -> str:
        env = dict(os.environ)
        env.pop("CODEBUFF_API_KEY", None)
        env.pop("TMUX", None)
        try:
            process = await asyncio.create_subprocess_exec(
                self._tmux,
                "-S",
                str(self._socket),
                *args,
                stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=env,
            )
            try:
                stdout, _ = await asyncio.wait_for(process.communicate(data), timeout=5)
            except BaseException:
                if process.returncode is None:
                    process.kill()
                await process.wait()
                raise
        except (OSError, TimeoutError):
            if check:
                raise NativeFreebuffError("TERMINAL_UNAVAILABLE") from None
            return ""
        if check and process.returncode:
            raise NativeFreebuffError("PROCESS_EXITED")
        return stdout.decode("utf-8", errors="replace")

    async def _start(self) -> None:
        self._temp = tempfile.TemporaryDirectory(prefix="fs-fb-", dir="/tmp")
        self._socket = Path(self._temp.name) / "tmux"
        # Prompt content never enters this shell command. Only validated argv
        # paths are quoted; the binary is Freebuff, never Codebuff or its SDK.
        command = "exec " + shlex.join([str(self._binary), "--cwd", str(self.cwd)])
        await self._invoke(
            "new-session",
            "-d",
            "-s",
            "worker",
            "-x",
            "160",
            "-y",
            "50",
            "-c",
            str(self.cwd),
            command,
        )

    async def _pane(self) -> tuple[bool, str]:
        alive = await self._invoke("list-panes", "-t", "worker", "-F", "#{pane_dead}", check=False)
        if alive.strip() != "0":
            return False, ""
        return True, await self._invoke("capture-pane", "-p", "-t", "worker")

    async def _send(self, text: str) -> None:
        await self._invoke("load-buffer", "-b", self._nonce, "-", data=text.encode("utf-8"))
        await self._invoke("paste-buffer", "-p", "-d", "-b", self._nonce, "-t", "worker")
        await self._invoke("send-keys", "-t", "worker", "Enter")

    async def run(self, prompt: str) -> str:
        """Return a correlated completed answer, or raise a sanitized failure."""
        if self._active is not None:
            raise NativeFreebuffError("WORKSPACE_BUSY")
        if not prompt.strip() or any(ord(char) < 32 and char not in "\n\r\t" for char in prompt):
            raise NativeFreebuffError("INVALID_PROMPT")
        self._active = asyncio.current_task()
        self._cancelled.clear()
        self._nonce = f"fs-freebuff-{uuid.uuid4().hex}"
        try:
            self._preflight()
            self._acquire_lock()
            previous = set(self._chat_root.iterdir()) if self._chat_root.is_dir() else set()
            async with asyncio.timeout(self.timeout):
                await self._start()
                sent = False
                chat = None
                candidate = None
                ready_ticks = 0
                startup_actions = set()
                admission = None
                recoveries: tuple[str, ...] = ()
                previous_state = None
                error_candidate = None
                while True:
                    if self._cancelled.is_set():
                        raise NativeFreebuffError("CANCELLED")
                    alive, pane = await self._pane()
                    if not alive:
                        raise NativeFreebuffError("PROCESS_EXITED")
                    lower = pane.lower()
                    auth_markers = (
                        "press enter to login",
                        "waiting for login",
                        "please log in again",
                    )
                    if any(term in lower for term in auth_markers):
                        raise NativeFreebuffError("AUTH_REQUIRED")
                    if not sent:
                        action = _startup_action(pane)
                        phase = (
                            "ended"
                            if "Press Enter to continue in a new session" in pane
                            else ("intro" if "Meet Freebucks" in pane else "picker")
                        )
                        if action and (action, phase) not in startup_actions:
                            await self._invoke("send-keys", "-t", "worker", action)
                            startup_actions.add((action, phase))
                            if action == "Enter":
                                admission = (time.time(), _daily_selection(pane))
                            await asyncio.sleep(self._poll_interval)
                            continue
                    ready = _INPUT in pane and "GLM 5.3 Flash" in pane and not _BUSY.search(pane)
                    ready_ticks = ready_ticks + 1 if ready else 0
                    if not sent and ready_ticks >= 2:
                        if admission is not None:
                            admitted_at, selection = admission
                            remaining = _remaining_seconds(pane)
                            if selection is None or remaining is None or remaining <= 0:
                                raise NativeFreebuffError("FREE_ENTITLEMENT_REQUIRED")
                            write_free_admission(
                                self._home,
                                admitted_at=admitted_at,
                                expires_at=admitted_at + min(3600, remaining),
                                daily_before=selection[0],
                                price=selection[1],
                            )
                        if not validate_free_admission(self._home, pane):
                            raise NativeFreebuffError("FREE_ENTITLEMENT_REQUIRED")
                        await self._send(f"[request-id: {self._nonce}]\n{prompt}")
                        sent = True
                    if sent:
                        entries = self._chat_root.iterdir() if self._chat_root.is_dir() else ()
                        fresh = [
                            path
                            for path in entries
                            if path not in previous and path.is_dir() and not path.is_symlink()
                        ]
                        if len(fresh) > 1:
                            raise NativeFreebuffError("AMBIGUOUS_CHAT")
                        if fresh:
                            if chat is not None and chat != fresh[0]:
                                raise NativeFreebuffError("AMBIGUOUS_CHAT")
                            chat = fresh[0]
                            try:
                                result = _read_result(
                                    chat,
                                    self._nonce,
                                    recoveries=recoveries,
                                    previous_state=previous_state,
                                )
                                error_candidate = None
                            except NativeFreebuffError as exc:
                                # A persisted failure is not enough while the
                                # stock CLI is still recovering or flushing UI.
                                if not ready or ready_ticks < 2:
                                    await asyncio.sleep(self._poll_interval)
                                    continue
                                if exc.code != "STREAM_INTERRUPTED" or recoveries:
                                    raise
                                if error_candidate != exc.state:
                                    error_candidate = exc.state
                                    await asyncio.sleep(self._poll_interval)
                                    continue
                                await asyncio.sleep(self._recovery_delay)
                                if self._cancelled.is_set():
                                    raise NativeFreebuffError("CANCELLED") from None
                                alive, pane = await self._pane()
                                if not alive:
                                    raise NativeFreebuffError("PROCESS_EXITED") from None
                                if _INPUT not in pane or _BUSY.search(pane):
                                    continue
                                if not validate_free_admission(self._home, pane):
                                    raise NativeFreebuffError(
                                        "FREE_ENTITLEMENT_REQUIRED"
                                    ) from None
                                # Recheck the settled snapshot after backoff;
                                # changed state must be observed afresh.
                                try:
                                    _read_result(chat, self._nonce)
                                except NativeFreebuffError as latest:
                                    if latest.code != exc.code or latest.state != exc.state:
                                        continue
                                else:
                                    continue
                                recovery = f"fs-freebuff-{uuid.uuid4().hex}"
                                previous_state = exc.state
                                recoveries = (recovery,)
                                await self._send(
                                    f"[request-id: {recovery}]\n"
                                    "The response stream was interrupted. Continue this same task "
                                    "from the saved conversation and completed tool results. "
                                    "Do not restart the task or repeat completed actions. "
                                    "Think briefly and finish with the requested concise answer."
                                )
                                candidate = None
                                ready_ticks = 0
                                continue
                            if result and ready:
                                if candidate == result:
                                    return result
                                candidate = result
                            else:
                                candidate = None
                    await asyncio.sleep(self._poll_interval)
        except NativeFreebuffError:
            if self._cancelled.is_set():
                raise NativeFreebuffError("CANCELLED") from None
            raise
        except TimeoutError:
            raise NativeFreebuffError("TIMEOUT") from None
        finally:
            try:
                await asyncio.shield(self._cleanup())
            finally:
                self._active = None

    async def cancel(self) -> None:
        """Stop this driver's owned process; never infer completion from stopping."""
        self._cancelled.set()
        await self._cleanup()

    async def close(self) -> None:
        """Idempotently release resources and settle any active turn."""
        active = self._active
        await self.cancel()
        if active is not None and active is not asyncio.current_task():
            with contextlib.suppress(NativeFreebuffError, asyncio.CancelledError):
                await asyncio.shield(active)

    async def _cleanup(self) -> None:
        async with self._cleanup_lock:
            if self._socket is not None:
                try:
                    await self._invoke("kill-server", check=False)
                finally:
                    self._socket = None
            if self._temp is not None:
                self._temp.cleanup()
                self._temp = None
            if self._lock_file is not None:
                self._lock_file.close()
                self._lock_file = None
