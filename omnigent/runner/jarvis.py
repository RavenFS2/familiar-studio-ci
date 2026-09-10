"""Thin Jarvis tool transport; authority remains on the server."""

import json
from typing import Any

import httpx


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
    path = f"/v1/jarvis/{conversation_id}"
    try:
        response = await server_client.post(
            f"{path}/projects" if action == "create_project" else f"{path}/manage",
            json=payload if action == "create_project" else {"action": action, "payload": payload},
            timeout=90.0,
        )
    except (httpx.HTTPError, ConnectionError, TimeoutError):
        return json.dumps(
            {"error": "Jarvis request delivery uncertain; read status before retrying"}
        )
    if response.status_code >= 400:
        return json.dumps(
            {
                "error": f"Jarvis request rejected ({response.status_code})",
                "detail": response.text[:1500],
            }
        )
    return response.text
