"""Close interrupted durable work only after an authoritative runner death."""

from __future__ import annotations

import asyncio
import logging

from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes._sessions.helpers import _query_host_runner_status
from omnigent.stores.task_store import TaskStore

_logger = logging.getLogger(__name__)
_HOST_QUERY_CONCURRENCY = 4


async def reconcile_stopped_session_tasks(
    task_store: TaskStore | None,
    session_id: str,
    *,
    expected_runner_id: str | None,
) -> None:
    """Persist confirmed emergency cancellation before the runner binding clears.

    The stop executor holds the session stop barrier. Refusals and storage
    failures propagate so an incomplete cleanup cannot report full success.
    """
    if task_store is None:
        return
    changed = await asyncio.to_thread(
        task_store.abandon_running_tasks_for_session,
        session_id,
        expected_runner_id=expected_runner_id,
    )
    if changed:
        _logger.info("Abandoned %d tasks after emergency stop of %s", len(changed), session_id)


async def reconcile_runner_tasks(
    task_store: TaskStore | None,
    runner_id: str,
    *,
    reason_code: str,
    host_id: str | None = None,
) -> None:
    """Persist the runner-loss verdict without claiming acceptance passed."""
    if task_store is None:
        return
    changed = await asyncio.to_thread(
        task_store.fail_running_tasks_for_runner,
        runner_id,
        reason_code=reason_code,
        host_id=host_id,
    )
    if changed:
        _logger.info(
            "Reconciled %d interrupted tasks on runner %s (%s)",
            len(changed),
            runner_id,
            reason_code,
        )


async def reconcile_host_tasks(
    task_store: TaskStore | None,
    host_id: str,
    host_registry: HostRegistry,
    tunnel_registry: TunnelRegistry,
) -> None:
    """Recover old orphans on host connect after a bounded process-status RPC.

    A reconnect, missing tunnel, timeout or unavailable RPC proves nothing.
    Only this host's explicit dead/unknown response permits reconciliation.
    """
    if task_store is None:
        return
    connection = host_registry.get(host_id)
    if connection is None:
        return
    runners = await asyncio.to_thread(task_store.list_running_runner_ids, host_id)

    # Small waves bound both RPC concurrency and the number of asyncio tasks.
    async def reconcile(runner_id: str) -> None:
        if (
            host_registry.get(host_id) is not connection
            or tunnel_registry.get(runner_id) is not None
        ):
            return
        verdict = await _query_host_runner_status(connection, host_registry, runner_id)
        if verdict not in ("dead", "unknown"):
            return
        if (
            host_registry.get(host_id) is not connection
            or tunnel_registry.get(runner_id) is not None
        ):
            return
        await reconcile_runner_tasks(
            task_store,
            runner_id,
            reason_code=f"host_reported_{verdict}",
            host_id=host_id,
        )

    for offset in range(0, len(runners), _HOST_QUERY_CONCURRENCY):
        await asyncio.gather(
            *(
                reconcile(runner_id)
                for runner_id in runners[offset : offset + _HOST_QUERY_CONCURRENCY]
            )
        )
