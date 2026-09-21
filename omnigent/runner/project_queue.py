"""Fill ready governance seats through the existing delegate, without an LLM turn."""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress

import httpx

from omnigent.orchestration.project_work_queue import all_queue_nodes, queue_assignment
from omnigent.spec import AgentSpec


async def run_queue(client: httpx.AsyncClient, root: str, spec: AgentSpec | None) -> dict:
    from omnigent.runner.project_governance import _post, _read, execute_delegate

    state = await _read(client, root)
    if state is None or state["root_session_id"] != root or not state.get("work_queue"):
        return {"admitted": 0, "reason": "queue_unavailable"}
    await _post(client, root, "queue_observe", {}, 0)
    state = await _read(client, root)
    if state is None or not state.get("work_queue"):
        return {"admitted": 0, "reason": "queue_unavailable"}
    graph = state["work_queue"]
    if graph["paused"]:
        return {"admitted": 0, "reason": "paused"}

    async def release(reservation_id: str, revision: int) -> None:
        try:
            await _post(client, root, "release", {"reservation_id": reservation_id}, revision)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 409:
                raise
            # The server rechecks terminal state and missing output; active or
            # ambiguous children cannot be abandoned by this fallback.
            latest = await _read(client, root)
            if latest is not None:
                await _post(
                    client,
                    root,
                    "abandon",
                    {
                        "reservation_id": reservation_id,
                        "reason": "Queue observed a terminal dispatch without completed output",
                    },
                    latest["revision"],
                )

    for node in all_queue_nodes(graph).values():
        reservation_id = node.get("reservation_id")
        reservation = state["reservations"].get(reservation_id, {})
        runtime = state.get("member_runtime", {}).get(node["member_id"], {})
        if (
            reservation.get("status") == "bound"
            and runtime.get("session_id") == reservation.get("session_id")
            and runtime.get("status") in {"idle", "failed", "completed"}
            and node.get("task_state") in {"succeeded", "failed", "abandoned"}
        ):
            # Keep reservation and evidence intact for the next observation.
            with suppress(httpx.HTTPError, ValueError):
                await release(reservation_id, state["revision"])
    await _post(client, root, "queue_observe", {}, 0)
    pauses: list[str] = []

    async def launch(node: dict) -> dict:
        from omnigent.runner.tool_dispatch import _evaluate_async_tool_call_policy

        arguments = {
            "member_id": node["member_id"],
            "input": queue_assignment(node),
            "expected_revision": 0,
        }
        allowed = await _evaluate_async_tool_call_policy(
            "project_delegate",
            json.dumps(arguments),
            server_client=client,
            conversation_id=root,
        )
        if allowed:
            raw = await execute_delegate(
                {**arguments, "queue_reservation_id": node["reservation_id"]},
                server_client=client,
                conversation_id=root,
                agent_spec=spec,
            )
            result = json.loads(raw)
        else:
            # Queue automation must not broaden permission to delegate. The
            # existing background gate owns ASK/approval and fails closed.
            await _post(client, root, "queue_pause", {"paused": True}, 0)
            pauses.append("policy_denied")
            result = {"error": "Delegate policy denied or unavailable; queue paused"}
        if result.get("status") != "launching":
            latest = await _read(client, root)
            if latest is not None:
                # An uncertain send is never automatically replayed.
                with suppress(httpx.HTTPError, ValueError):
                    await release(node["reservation_id"], latest["revision"])
        return result

    launches = []
    try:
        for _ in range(100):
            result = await _post(client, root, "queue_claim", {}, 0)
            claim = result.get("claim")
            if claim is None:
                break
            launches.append(asyncio.create_task(launch(claim)))
    finally:
        outcomes = await asyncio.gather(*launches, return_exceptions=True)
    await _post(client, root, "queue_observe", {}, 0)
    admitted = sum(
        isinstance(outcome, dict) and outcome.get("status") == "launching" for outcome in outcomes
    )
    return {
        "admitted": admitted,
        "not_admitted": len(outcomes) - admitted,
        "execution_verified": False,
        # Name the pause the launcher applied, so the observer can hold the
        # durable monitor with a reason instead of retrying a denied delegate.
        **({"paused_reason": pauses[0]} if pauses else {}),
    }
