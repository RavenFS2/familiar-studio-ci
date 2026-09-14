"""HTTP dispatch adapter for delivery receipts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from omnigent.runner.delivery_receipt_prep import prepare_receipt_args


async def execute_delivery_receipt_tool(
    args: dict[str, Any],
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
    workspace: Path | None = None,
) -> str:
    """Prepare exact evidence and record it through the authoritative server route."""
    if server_client is None or conversation_id is None:
        return "Error: delivery_receipt requires server access and a session id"
    try:
        prepare_receipt_args(args, workspace=workspace)
        from omnigent.runner.delivery_observation import prepare_delivery_observation

        await prepare_delivery_observation(
            args, client=server_client, conversation_id=conversation_id, workspace=workspace
        )
    except (ValueError, OSError, httpx.HTTPError) as exc:
        return f"Error: delivery_receipt refused: {exc}"
    response = await server_client.post(
        f"/v1/sessions/{conversation_id}/delivery-receipts", json=args, timeout=30.0
    )
    if response.status_code >= 400:
        return f"Error: delivery_receipt returned {response.status_code}: {response.text[:500]}"
    return json.dumps(response.json())
