"""Runner-local shell ownership, independent of the SDK/MCP request lifetime."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from omnigent.inner.os_env import OpResult


@dataclass
class _Session:
    tasks: set[asyncio.Task[OpResult]] = field(default_factory=set)
    stopped: bool = False
    uncertain: bool = False
    stop_leases: int = 0


class ShellLifecycle:
    def __init__(self) -> None:
        self._sessions: dict[str, _Session] = {}

    def block(self, session_id: str) -> None:
        self._sessions.setdefault(session_id, _Session()).stopped = True

    def begin_stop(self, session_id: str) -> None:
        self.block(session_id)
        self._sessions[session_id].stop_leases += 1

    def end_stop(self, session_id: str) -> None:
        self._sessions[session_id].stop_leases -= 1

    def note_managed_start(self, session_id: str) -> None:
        state = self._sessions.setdefault(session_id, _Session())
        if state.stopped:
            raise RuntimeError("Session shell execution is stopped")
        # Managed jobs have separate lifetime/containment. A PID or the legacy
        # process_stop 'stopped' flag is not a verified tree-exit receipt.
        # Until that contract exists, do not issue a complete drain proof.
        state.uncertain = True

    def drained(self, session_id: str) -> bool:
        state = self._sessions.get(session_id)
        return state is None or (not state.tasks and not state.uncertain)

    def admission_stopped(self, session_id: str) -> bool:
        state = self._sessions.get(session_id)
        return state is not None and state.stopped

    def resume(self, session_id: str) -> None:
        state = self._sessions.get(session_id)
        if state is not None and state.stopped:
            if state.stop_leases:
                raise RuntimeError("Session stop is still in progress")
            if not self.drained(session_id):
                raise RuntimeError("Previous shell cleanup is not confirmed")
            state.stopped = False

    async def run(self, session_id: str, operation: Callable[[], Awaitable[OpResult]]) -> OpResult:
        state = self._sessions.setdefault(session_id, _Session())
        if state.stopped:
            raise RuntimeError("Session shell execution is stopped")

        async def owned() -> OpResult:
            try:
                result = await operation()
                if result.get("cleanup_failed") is True:
                    state.uncertain = True
                return result
            except Exception:
                state.uncertain = True
                raise

        pending = asyncio.create_task(owned())
        state.tasks.add(pending)
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            pending.cancel()
            while not pending.done():
                try:
                    await asyncio.shield(pending)
                except asyncio.CancelledError:
                    continue
            # Propagate cleanup errors; cancellation alone is not such an error.
            if not pending.cancelled():
                pending.result()
            raise
        finally:
            if pending.done():
                state.tasks.discard(pending)

    async def stop(self, session_id: str, *, timeout: float = 5.0) -> bool:
        self.block(session_id)
        state = self._sessions[session_id]
        tasks = tuple(state.tasks)
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)
            # Completion callbacks/owners can run after asyncio.wait wakes.
            for task in tasks:
                if task.done():
                    state.tasks.discard(task)
        return self.drained(session_id)


shell_lifecycle = ShellLifecycle()
