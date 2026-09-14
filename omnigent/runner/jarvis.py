"""Thin Jarvis tool transport; authority remains on the server."""

import hashlib
import json
from typing import Any

import httpx

_READ_ACTIONS = {"status", "read_project"}
_PAGE_FIELDS = {"response_path", "response_offset", "response_sha256"}


def _paging_error(action: Any, payload: dict[str, Any]) -> str | None:
    if _PAGE_FIELDS.intersection(payload) and action not in _READ_ACTIONS:
        return "Response paging is only valid for status/read_project, never for mutations"
    offset = payload.get("response_offset", 0)
    path = payload.get("response_path", [])
    digest = payload.get("response_sha256")
    if type(offset) is not int or offset < 0:
        return "response_offset must be a non-negative integer"
    if (
        not isinstance(path, list)
        or len(path) > 16
        or any(not isinstance(key, str) or len(key) > 128 for key in path)
    ):
        return "response_path must be a list of at most 16 object keys"
    if len(json.dumps(path, ensure_ascii=False)) > 2000:
        return "response_path is too large"
    if (
        action in _READ_ACTIONS
        and "session_id" in payload
        and (not isinstance(payload["session_id"], str) or len(payload["session_id"]) > 128)
    ):
        return "session_id must be a string of at most 128 characters"
    if (offset or digest is not None) and (
        not isinstance(digest, str)
        or len(digest) != 64
        or any(char not in "0123456789abcdef" for char in digest)
    ):
        return "Continuation requires response_sha256 from the previous page"
    return None


def _read_reply(body: dict[str, Any], raw: str, payload: dict[str, Any]) -> str:
    """Page a fresh authorized read; never join different evidence revisions."""
    selected: Any = body
    for key in payload.get("response_path", []):
        if not isinstance(selected, dict) or key not in selected:
            return json.dumps({"error": "response_path not found"})
        selected = selected[key]
    if not _PAGE_FIELDS.intersection(payload) and len(raw) <= 12000:
        return raw
    # The observation clock changes on every read; keep it outside the content digest.
    server_time = None
    response_path = payload.get("response_path", [])
    if isinstance(selected, dict) and response_path in ([], ["project"]):
        selected = dict(selected)
        if response_path == ["project"]:
            server_time = selected.pop("server_time", None)
        elif isinstance(selected.get("project"), dict):
            selected["project"] = dict(selected["project"])
            server_time = selected["project"].pop("server_time", server_time)
    content = json.dumps(selected, ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(content.encode()).hexdigest()
    if payload.get("response_sha256") not in {None, digest}:
        return json.dumps(
            {
                "error": "response_changed",
                "detail": (
                    "Restart this read or select a stable response_path; do not combine pages."
                ),
            }
        )
    offset = payload.get("response_offset", 0)
    if offset >= len(content):
        return json.dumps({"error": "response_offset out of range"})
    page = content[offset : offset + 10000]
    while len(json.dumps(page, ensure_ascii=False)) > 12000:
        page = page[: len(page) // 2]
    end = offset + len(page)
    next_payload = None
    if end < len(content):
        next_payload = {
            key: payload[key] for key in ("session_id", "response_path") if key in payload
        } | {"response_offset": end, "response_sha256": digest}
    return json.dumps(
        {
            "response_page": page,
            "response_sha256": digest,
            "response_offset": offset,
            "total_chars": len(content),
            "server_time": server_time,
            "next_payload": next_payload,
            "detail": (
                "JSON text fragment; concatenate pages before parsing. "
                "Continue the same read action with next_payload."
            ),
        },
        ensure_ascii=False,
    )


def _uncertain_reply() -> str:
    return json.dumps(
        {
            "ok": False,
            "outcome": "uncertain",
            "error": "Jarvis request delivery uncertain",
            "detail": (
                "Read status/read_project before retrying; do not repeat a mutation blindly."
            ),
            "execution_verified": False,
        }
    )


def _command_reply(action: str, payload: dict[str, Any], body: dict[str, Any]) -> str:
    """Acknowledge a command without echoing the entire growing portfolio."""
    if "error" in body:
        return json.dumps({"ok": False, "error": str(body["error"])[:1500]})
    if action == "send":
        outcome = body.get("outcome")
        if not isinstance(outcome, str) or outcome not in {
            "delivered",
            "offline",
            "deferred",
            "uncertain",
        }:
            return _uncertain_reply()
        return json.dumps(
            {
                "action": action,
                "ok": outcome == "delivered",
                "outcome": outcome,
                "session_id": payload.get("session_id"),
                "execution_verified": False,
                "detail": (
                    "Server accepted input; project execution/completion is not verified."
                    if outcome == "delivered"
                    else "Delivery not confirmed. Read status/read_project before retrying."
                ),
            }
        )
    if action == "create_project":
        session_id = body.get("session_id")
        if not isinstance(session_id, str) or not session_id or len(session_id) > 128:
            return _uncertain_reply()
        return json.dumps(
            {
                "action": action,
                "ok": True,
                "session_id": session_id,
                "execution_verified": False,
                "detail": "Project created; read_project is required to inspect execution.",
            }
        )
    if not isinstance(body.get("session_id"), str) or not body["session_id"]:
        return _uncertain_reply()
    return json.dumps(
        {"action": action, "ok": True, "detail": "Read status to inspect updated state."}
    )


async def execute_manage(
    args: dict[str, Any],
    *,
    server_client: Any,
    conversation_id: str | None,
) -> str:
    if server_client is None or not conversation_id:
        return json.dumps({"error": "Jarvis requires server access and a session"})
    action = args.get("action")
    payload = args.get("payload", {})
    if not isinstance(payload, dict):
        return json.dumps({"error": "payload must be an object"})
    if not isinstance(action, str):
        return json.dumps({"error": "action must be a string"})
    if error := _paging_error(action, payload):
        return json.dumps({"error": error})
    request_payload = {key: value for key, value in payload.items() if key not in _PAGE_FIELDS}
    path = f"/v1/jarvis/{conversation_id}"
    try:
        response = await server_client.post(
            f"{path}/projects" if action == "create_project" else f"{path}/manage",
            json=request_payload
            if action == "create_project"
            else {"action": action, "payload": request_payload},
            timeout=90.0,
        )
    except (httpx.HTTPError, ConnectionError, TimeoutError):
        return _uncertain_reply()
    if response.status_code >= 500:
        return _uncertain_reply()
    if response.status_code >= 400:
        return json.dumps(
            {
                "ok": False,
                "error": f"Jarvis request rejected ({response.status_code})",
                "detail": response.text[:1500],
            }
        )
    try:
        body = json.loads(response.text)
    except (ValueError, TypeError):
        return _uncertain_reply()
    if not isinstance(body, dict):
        return _uncertain_reply()
    if action in _READ_ACTIONS:
        return _read_reply(body, response.text, payload)
    return _command_reply(str(action), payload, body)
