"""Process-local attachment admission for the single Windows server.

Store writes hold an admission through their commit. A stop first fences new
attachments, drains existing admissions, then keeps the fence across host I/O.
No threading lock is held across a database transaction or an async suspension.
"""

from __future__ import annotations

import asyncio
import inspect
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from functools import wraps
from typing import ParamSpec, TypeVar

from omnigent.errors import ErrorCode, OmnigentError

P = ParamSpec("P")
T = TypeVar("T")


class RunnerBindingFenced(OmnigentError):
    """This runner is being stopped; attaching another session is forbidden."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code=ErrorCode.CONFLICT)


@dataclass
class _BindingState:
    writers: int = 0
    stops: int = 0
    quarantines: set[str] = field(default_factory=set)


_lock = threading.Lock()
_states: dict[str, _BindingState] = {}


def _discard_idle(runner_id: str, state: _BindingState) -> None:
    if state.writers == 0 and state.stops == 0 and not state.quarantines:
        _states.pop(runner_id, None)


@contextmanager
def _admit_attachment(runner_id: str | None) -> Iterator[None]:
    if runner_id is None:
        yield
        return
    with _lock:
        state = _states.setdefault(runner_id, _BindingState())
        if state.stops or state.quarantines:
            raise RunnerBindingFenced(f"Runner {runner_id!r} is being stopped")
        state.writers += 1
    try:
        yield
    finally:
        with _lock:
            state.writers -= 1
            _discard_idle(runner_id, state)


def guard_runner_attachment(function: Callable[P, T]) -> Callable[P, T]:
    """Keep admission around a synchronous store mutation, including DB commit."""
    signature = inspect.signature(function)

    @wraps(function)
    def guarded(*args: P.args, **kwargs: P.kwargs) -> T:
        runner_id = signature.bind(*args, **kwargs).arguments.get("runner_id")
        with _admit_attachment(runner_id):
            return function(*args, **kwargs)

    return guarded


@asynccontextmanager
async def runner_binding_fence(
    runner_id: str, *, failure_key: str | None = None
) -> AsyncIterator[None]:
    """Fence attachments until the caller finishes snapshot, host kill and checks.

    The first await happens only after new admissions are rejected. Existing
    writers drain before entry completes; cancellation releases only this stop.
    Runner IDs identify host processes, so the fence deliberately spans workspaces.
    With a failure_key, exceptional exit retains that owner's quarantine until
    a later successful context with the same key confirms the stop. This is
    process-local state; it does not claim persistence across server restarts.
    """
    with _lock:
        state = _states.setdefault(runner_id, _BindingState())
        state.stops += 1
    try:
        while True:
            with _lock:
                drained = state.writers == 0
            if drained:
                break
            await asyncio.sleep(0.01)
        yield
    except BaseException:
        if failure_key is not None:
            with _lock:
                state.quarantines.add(failure_key)
        raise
    else:
        if failure_key is not None:
            with _lock:
                state.quarantines.discard(failure_key)
    finally:
        with _lock:
            state.stops -= 1
            _discard_idle(runner_id, state)
