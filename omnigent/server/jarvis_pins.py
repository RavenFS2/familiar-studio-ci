"""Protect the permanent manager's explicit model selection on generic APIs."""

import asyncio
from typing import Any

from fastapi import HTTPException

from omnigent.jarvis_spec import JARVIS_MODEL


async def _is_jarvis(request: Any, session_id: str) -> bool:
    """Use the durable workspace registry, never client-controlled labels."""
    store = getattr(request.app.state, "jarvis_store", None)
    return store is not None and await asyncio.to_thread(store.is_jarvis_session, session_id)


async def reject_jarvis_agent_switch(request: Any, session_id: str) -> None:
    """A permanent manager cannot be rebound to another agent bundle."""
    if await _is_jarvis(request, session_id):
        raise HTTPException(409, "The permanent Jarvis chat cannot switch agents")


async def validate_jarvis_model_report(request: Any, session_id: str, model: Any) -> None:
    """Reject an external model report that would replace Jarvis's exact pin."""
    if await _is_jarvis(request, session_id) and (
        not isinstance(model, str) or model.strip() != JARVIS_MODEL
    ):
        raise HTTPException(409, "Jarvis is pinned to Fable 5.1")


async def validate_jarvis_overrides(request: Any, session_id: str, body: Any) -> None:
    if not await _is_jarvis(request, session_id):
        return
    if getattr(body, "model_override", None) not in {None, JARVIS_MODEL}:
        raise HTTPException(409, "Jarvis is pinned to Fable 5.1")
    if getattr(body, "harness_override", None) not in {None, "claude-sdk"}:
        raise HTTPException(409, "Jarvis requires the Claude SDK harness")
