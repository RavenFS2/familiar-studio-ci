"""Browser action bridge routes."""

from __future__ import annotations

import asyncio
import secrets
from typing import Any

from fastapi import (
    APIRouter,
    Request,
)

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime import (
    session_stream,
)
from omnigent.runtime.policies.approval import _ELICITATION_MODE
from omnigent.server._elicitation_registry import (
    _harness_elicitation_owners,
    _harness_elicitation_registry,
    _harness_parked_elicitations,
    _harness_pre_resolved_elicitations,
    _ParkedHarnessElicitation,
    _PreResolvedHarnessElicitation,
)
from omnigent.server.auth import (
    LEVEL_EDIT,
    AuthProvider,
)
from omnigent.server.routes._auth_helpers import (
    get_user_id as _get_user_id,
)
from omnigent.server.routes._auth_helpers import (
    require_access_and_level as _require_access_and_level,
)
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._sessions.common import (
    _BROWSER_ACTION_TIMEOUT_RESULT,
    _BROWSER_ACTION_UNCLAIMED_RESULT,
    _browser_action_claimed_events,
    _browser_action_claims,
    _browser_action_owners,
    _browser_action_registry,
    get_server_runner_router,
    set_server_runner_router,
)
from omnigent.server.schemas import (
    BrowserActionRequestEvent,
)
from omnigent.stores import ConversationStore
from omnigent.stores.permission_store import PermissionStore


def register_browser_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> None:
    """Register the browser routes on router."""
    pending_actions: dict[str, dict[str, Any]] = {}

    @router.get("/browser/pending_actions", include_in_schema=False)
    async def browser_pending_actions(request: Request) -> dict[str, Any]:
        """Recover unclaimed actions without subscribing to private chat transcripts."""
        user_id = require_user(request, auth_provider)
        actions = []
        for action_id, event in list(pending_actions.items()):
            owner = _browser_action_owners.get(action_id)
            if owner is None or action_id in _browser_action_claims:
                continue
            # Resolve in the caller's workspace before any action payload leaves the server.
            conversation = await asyncio.to_thread(conversation_store.get_conversation, owner)
            if conversation is None:
                continue
            try:
                await _require_access_and_level(
                    user_id, owner, LEVEL_EDIT, permission_store, conversation_store
                )
            except OmnigentError as exc:
                if exc.http_status not in {401, 403, 404}:
                    raise
                continue
            # Authorization awaited: the request may have expired or been claimed meanwhile.
            if action_id in pending_actions and action_id not in _browser_action_claims:
                actions.append({"session_id": owner, **event})
            if len(actions) >= 64:
                break
        return {"actions": actions}

    @router.post(
        "/sessions/{session_id}/browser/action_request",
        # Internal embedded-browser flow — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
    )
    async def browser_action_request(
        request: Request,
        session_id: str,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        """
        Park one embedded-browser action and await the renderer result.

        Mints an ``action_id``, parks a Future owned by ``session_id``, publishes
        a ``browser.action_request`` event, waits briefly for a renderer claim,
        then waits within the total action budget for its result. An unclaimed
        action reports only that nobody claimed within the short window (a
        renderer may be busy or absent), distinctly from a claimed action whose
        renderer stalled.

        :param request: The inbound request, used for identity extraction.
        :param session_id: Session/conversation identifier, e.g.
            ``"conv_abc123"``.
        :param body: ``{"action": <str>, "args": <dict>}`` where ``action``
            is the ``browser_`` tool name minus the prefix.
        :returns: The renderer's action-result JSON, or the timeout result.
        :raises OmnigentError: 404 if no session exists.
        """
        user_id = _get_user_id(request, auth_provider)
        await _require_access_and_level(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        action = body.get("action")
        args = body.get("args")
        if not isinstance(action, str) or not action:
            raise OmnigentError(
                "browser action_request requires a non-empty 'action'",
                code=ErrorCode.INVALID_INPUT,
            )
        if not isinstance(args, dict):
            args = {}

        action_id = f"baction_{secrets.token_hex(16)}"
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        claimed = asyncio.Event()
        _browser_action_registry[action_id] = future
        _browser_action_owners[action_id] = session_id
        _browser_action_claimed_events[action_id] = claimed
        try:
            event = BrowserActionRequestEvent(
                type="browser.action_request",
                action_id=action_id,
                action=action,
                args=args,
            )
            pending_actions[action_id] = event.model_dump()
            from omnigent.server.routes import sessions as _sessions_facade

            deadline = loop.time() + _sessions_facade._BROWSER_ACTION_AWAIT_S
            _sessions_facade.session_stream.publish(session_id, event.model_dump())
            claim_wait = asyncio.ensure_future(claimed.wait())
            try:
                done, _pending = await asyncio.wait(
                    {future, claim_wait},
                    timeout=min(
                        _sessions_facade._BROWSER_ACTION_CLAIM_S,
                        _sessions_facade._BROWSER_ACTION_AWAIT_S,
                    ),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if future in done and not future.cancelled():
                    return future.result()
                if claim_wait not in done:
                    return _BROWSER_ACTION_UNCLAIMED_RESULT
            finally:
                claim_wait.cancel()

            done, _pending = await asyncio.wait(
                {future},
                timeout=max(0.0, deadline - loop.time()),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if future in done and not future.cancelled():
                return future.result()
            # Timed out/cancelled after a renderer claimed but returned no result.
            return _BROWSER_ACTION_TIMEOUT_RESULT
        finally:
            # Drop registry entries so a resolved/timed-out action leaks nothing.
            pending_actions.pop(action_id, None)
            if _browser_action_registry.get(action_id) is future:
                _browser_action_registry.pop(action_id, None)
            _browser_action_owners.pop(action_id, None)
            _browser_action_claims.pop(action_id, None)
            if _browser_action_claimed_events.get(action_id) is claimed:
                _browser_action_claimed_events.pop(action_id, None)

    @router.post(
        "/sessions/{session_id}/browser/action_claim/{action_id}",
        # Internal embedded-browser flow — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
    )
    async def browser_action_claim(
        request: Request,
        session_id: str,
        action_id: str,
    ) -> dict[str, Any]:
        """
        Atomically claim a parked browser action (one winner per action).

        The request event fans out to every subscribed renderer; an atomic
        ``setdefault`` grants exactly one claim so they don't double-execute.
        Winner gets ``{"claimed": true, "claim_token": <token>}``; everyone
        else ``{"claimed": false}``.

        :param request: The inbound request, used for identity extraction.
        :param session_id: Session/conversation identifier, e.g.
            ``"conv_abc123"``.
        :param action_id: The action to claim, e.g. ``"baction_abc123"``.
        :returns: ``{"claimed": true, "claim_token": <str>}`` to the winner,
            ``{"claimed": false}`` to losers or for an unknown/expired action.
        :raises OmnigentError: 404 if no session exists.
        """
        user_id = _get_user_id(request, auth_provider)
        await _require_access_and_level(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        # Unknown / already-resolved action: nothing to claim.
        if _browser_action_owners.get(action_id) != session_id:
            return {"claimed": False}
        # Single-winner lease via atomic setdefault: a losing racer sees the
        # winner's token, not its own, and bails.
        claim_token = secrets.token_hex(16)
        existing = _browser_action_claims.setdefault(action_id, claim_token)
        if existing != claim_token:
            return {"claimed": False}
        claimed_event = _browser_action_claimed_events.get(action_id)
        if claimed_event is not None:
            claimed_event.set()
        return {"claimed": True, "claim_token": claim_token}

    @router.post(
        "/sessions/{session_id}/browser/action_result/{action_id}",
        # Internal embedded-browser flow — hidden from the public API reference.
        include_in_schema=False,
        status_code=202,
        response_model=None,
    )
    async def browser_action_result(
        request: Request,
        session_id: str,
        action_id: str,
        body: dict[str, Any],
    ) -> dict[str, bool]:
        """
        Deliver a browser action result, resolving the parked Future.

        Guarded by owner + claim-token: the caller must present the token this
        action was leased under, so a renderer that lost the claim race can't
        resolve the Future with stale work (tokenless/mismatched → 403).

        :param request: The inbound request, used for identity extraction.
        :param session_id: Session/conversation identifier, e.g.
            ``"conv_abc123"``.
        :param action_id: The action being resolved, e.g. ``"baction_abc"``.
        :param body: ``{"result": <dict>, "claim_token": <str>}``.
        :returns: ``{"resolved": true}`` when the Future was set,
            ``{"resolved": false}`` when it was already done/gone.
        :raises OmnigentError: 404 if no session exists; 403 on a missing or
            mismatched claim token or an owner mismatch.
        """
        user_id = _get_user_id(request, auth_provider)
        await _require_access_and_level(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        claim_token = body.get("claim_token")
        expected = _browser_action_claims.get(action_id)
        if not isinstance(claim_token, str) or expected is None or claim_token != expected:
            raise OmnigentError(
                "browser action result requires a matching claim_token",
                code=ErrorCode.FORBIDDEN,
            )
        # Only the session that issued the action may resolve it.
        if _browser_action_owners.get(action_id) != session_id:
            raise OmnigentError(
                "browser action is not owned by this session",
                code=ErrorCode.FORBIDDEN,
            )
        future = _browser_action_registry.get(action_id)
        if future is None or future.done():
            return {"resolved": False}
        result = body.get("result")
        future.set_result(result if isinstance(result, dict) else {"result": result})
        return {"resolved": True}
