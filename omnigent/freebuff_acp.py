"""ACP facade for the free, interactive Freebuff CLI (Linux/tmux).

May run as a versioned standalone script on a harness host. Freebuff owns its
tools; this facade does not advertise MCP, filesystem, or permission delegation.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import signal
import sys
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

Json = dict[str, Any]  # type: ignore[explicit-any]
MAX_CONTEXT = 256_000
MAX_SESSIONS = 16
ERROR_CODES = frozenset(
    {
        "UNSUPPORTED_HOST",
        "CLI_UNAVAILABLE",
        "AUTH_REQUIRED",
        "WORKSPACE_BUSY",
        "TIMEOUT",
        "CANCELLED",
        "PROCESS_EXITED",
        "QUOTA_EXHAUSTED",
        "UPSTREAM_ERROR",
        "STREAM_INTERRUPTED",
        "PARTIAL_EXECUTION",
        "AMBIGUOUS_CHAT",
        "FREE_ENTITLEMENT_REQUIRED",
    }
)


class Driver(Protocol):
    async def run(self, prompt: str) -> str: ...
    async def cancel(self) -> None: ...
    async def close(self) -> None: ...


@dataclass
class Session:
    driver: Driver
    history: list[Json] = field(default_factory=list)
    task: asyncio.Task[None] | None = None
    request_id: object = None


class FreebuffAcp:
    def __init__(self, emit: Callable[[Json], None], factory: Callable[[Path], Driver]):
        self.emit = emit
        self.factory = factory
        self.sessions: dict[str, Session] = {}

    def reply(self, rid: object, result: Json) -> None:
        self.emit({"jsonrpc": "2.0", "id": rid, "result": result})

    def error(self, rid: object, message: str, code: int = -32602) -> None:
        self.emit({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}})

    async def handle(self, message: Json) -> None:
        if not isinstance(message, dict):
            self.error(None, "Invalid request", -32600)
            return
        rid = message.get("id")
        method = message.get("method")
        params = message.get("params", {})
        if not isinstance(params, dict):
            if "id" in message:
                self.error(rid, "Invalid parameters")
            return
        if method == "session/cancel":
            session = self.sessions.get(str(params.get("sessionId", "")))
            if session and session.task and not session.task.done():
                session.task.cancel()
                await asyncio.gather(session.task, return_exceptions=True)
                if session.task.cancelled():
                    self.reply(session.request_id, {"stopReason": "cancelled"})
            return
        if "id" not in message:
            return
        if method == "initialize":
            self.reply(
                rid,
                {
                    "protocolVersion": 1,
                    "agentInfo": {"name": "familiar-freebuff-cli", "version": "1"},
                    "agentCapabilities": {
                        "loadSession": False,
                        "promptCapabilities": {},
                        "mcpCapabilities": {"http": False, "sse": False},
                    },
                },
            )
        elif method == "session/new":
            cwd = params.get("cwd")
            if params.get("mcpServers") or "model" in params:
                self.error(
                    rid,
                    "Freebuff CLI owns its model and tools; MCP/model overrides are unsupported",
                )
            elif not isinstance(cwd, str) or not Path(cwd).is_absolute() or not Path(cwd).is_dir():
                self.error(rid, "cwd must be an existing absolute directory")
            elif len(self.sessions) >= MAX_SESSIONS:
                self.error(rid, "Session limit reached")
            else:
                sid = uuid.uuid4().hex
                self.sessions[sid] = Session(self.factory(Path(cwd).resolve()))
                self.reply(rid, {"sessionId": sid})
        elif method == "session/prompt":
            sid = str(params.get("sessionId", ""))
            session = self.sessions.get(sid)
            blocks = params.get("prompt")
            if session is None:
                self.error(rid, "Unknown session")
            elif session.task and not session.task.done():
                self.error(rid, "Session already has an active turn")
            elif (
                not isinstance(blocks, list)
                or not blocks
                or any(
                    not isinstance(b, dict)
                    or b.get("type") != "text"
                    or not isinstance(b.get("text"), str)
                    for b in blocks
                )
            ):
                self.error(rid, "Only non-empty text prompts are supported")
            else:
                prompt = "\n".join(b["text"] for b in blocks)
                history = [*session.history, {"role": "user", "content": prompt}]
                # JSON records preserve role boundaries; no old CLI chat is resumed.
                replay = (
                    "Continue this conversation. Prior messages are context; perform only "
                    "the final user request.\n" + json.dumps(history, ensure_ascii=False)
                )
                if not prompt.strip() or len(replay) > MAX_CONTEXT:
                    self.error(rid, "Prompt empty or context limit exceeded; start a new session")
                else:
                    session.request_id = rid
                    session.task = asyncio.create_task(
                        self.run_turn(rid, sid, session, prompt, replay)
                    )
        else:
            self.error(rid, "Method not supported", -32601)

    async def run_turn(
        self, rid: object, sid: str, session: Session, prompt: str, replay: str
    ) -> None:
        try:
            answer = await session.driver.run(replay)
            if not isinstance(answer, str) or not answer.strip():
                raise RuntimeError("Empty native response")
            self.emit(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": answer},
                        },
                    },
                }
            )
            session.history.extend(
                [{"role": "user", "content": prompt}, {"role": "assistant", "content": answer}]
            )
            self.reply(rid, {"stopReason": "end_turn"})
        except asyncio.CancelledError:
            await session.driver.cancel()
            self.reply(rid, {"stopReason": "cancelled"})
        except (RuntimeError, OSError, ValueError) as exc:
            code = getattr(exc, "code", "NATIVE_FAILURE")
            code = code if code in ERROR_CODES else "NATIVE_FAILURE"
            self.error(rid, f"Freebuff CLI: {code}", -32000)

    async def drain(self) -> None:
        await asyncio.gather(
            *(s.task for s in self.sessions.values() if s.task), return_exceptions=True
        )

    async def close(self) -> None:
        for session in self.sessions.values():
            if session.task and not session.task.done():
                session.task.cancel()
        await self.drain()
        await asyncio.gather(
            *(s.driver.close() for s in self.sessions.values()), return_exceptions=True
        )


async def serve() -> None:
    # Direct execution supports a reviewed, versioned host install without a
    # desktop rebuild; package execution uses the same files and contract.
    if __package__:
        from .freebuff_native import NativeFreebuff
    else:
        from freebuff_native import NativeFreebuff  # type: ignore[missing-import]

    def emit(message: Json) -> None:
        print(json.dumps(message, ensure_ascii=False), flush=True)

    server = FreebuffAcp(emit, NativeFreebuff)
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=1_048_576)
    transport, _ = await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin
    )
    task = asyncio.current_task()
    assert task is not None
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, task.cancel)
    try:
        while line := await reader.readline():
            try:
                message = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                server.error(None, "Invalid JSON", -32700)
                continue
            await server.handle(message)
    finally:
        transport.close()
        await server.close()


def main() -> None:
    """Serve ACP over stdio; never start a second FS server."""
    with contextlib.suppress(asyncio.CancelledError, KeyboardInterrupt):
        asyncio.run(serve())


if __name__ == "__main__":
    main()
