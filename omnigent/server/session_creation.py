"""Internal typed session-creation capability exposed by the sessions router."""

from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from fastapi import Request


class SupportsSessionCreation(Protocol):
    create_session_from_payload: Callable[[Request, dict[str, Any] | None], Awaitable[Any]]
    jarvis_grant_initial_owner: Callable[[str | None, str], Awaitable[None]]
    post_background_event: Callable[[Request, str, Any, str | None, Any], Awaitable[dict]]
