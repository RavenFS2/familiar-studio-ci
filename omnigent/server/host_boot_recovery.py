"""Conservative boot evidence for stopped sessions without a live runner.

WSL can launch Windows processes. Its Linux boot ID alone cannot prove that
all local descendants died; both operating systems must have restarted.
"""

import asyncio
from collections.abc import Mapping
from uuid import UUID

from omnigent.runner.routing import RunnerRouter
from omnigent.server.emergency_stop_receipts import Binding, current_stop_attempt
from omnigent.server.host_registry import HostRegistry
from omnigent.stores import ConversationStore


def _uuid(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = UUID(value)
    except ValueError:
        return None
    return str(parsed) if parsed.int else None


def boot_epoch(payload: Mapping[str, object]) -> str | None:
    """Encode only complete kernel identities from an authenticated host."""
    scope = payload.get("boot_scope")
    kernel = _uuid(payload.get("kernel_boot_id"))
    if scope not in ("linux", "windows", "wsl") or kernel is None:
        return None
    if scope == "wsl":
        windows = _uuid(payload.get("windows_boot_id"))
        return f"wsl:{kernel}:{windows}" if windows else None
    return f"{scope}:{kernel}"


def confirms_boot_change(previous: str | None, current: str) -> bool:
    """First observation, a scope change, or a partial reboot proves nothing."""
    old = _boot_vector(previous)
    new = _boot_vector(current)
    if old is None or new is None or old[0] != new[0] or len(old[1]) != len(new[1]):
        return False
    for before_uuid, after_uuid in zip(old[1], new[1], strict=True):
        if before_uuid.version != after_uuid.version or before_uuid == after_uuid:
            return False
    return True


def _boot_vector(value: str | None) -> tuple[str, tuple[UUID, ...]] | None:
    if value is None:
        return None
    parts = value.split(":")
    if not parts or parts[0] not in ("linux", "windows", "wsl"):
        return None
    expected = 3 if parts[0] == "wsl" else 2
    if len(parts) != expected:
        return None
    try:
        identifiers = tuple(UUID(item) for item in parts[1:])
    except ValueError:
        return None
    if any(not item.int or item.version is None for item in identifiers):
        return None
    return parts[0], identifiers


def _same_boot_identity_format(previous: str | None, current: str) -> bool:
    old = _boot_vector(previous)
    new = _boot_vector(current)
    return bool(
        old is not None
        and new is not None
        and old[0] == new[0]
        and len(old[1]) == len(new[1])
        and all(a.version == b.version for a, b in zip(old[1], new[1], strict=True))
    )


async def try_boot_recovery(
    session_id: str,
    binding: Binding,
    store: ConversationStore,
    router: RunnerRouter | None,
    registry: HostRegistry | None,
) -> bool:
    """Observe a fenced offline binding; only a later complete reboot proves exit.

    Called while the emergency-stop runner binding fence is held. This never
    clears a latch or restarts work. Missing host support remains incomplete.
    """
    from omnigent.server.routes._sessions import helpers

    attempt = current_stop_attempt.get()
    runner_id, host_id = binding
    if attempt is None or not runner_id or registry is None:
        return False
    if host_id is None:
        host_id = await _host_for_runner(store, runner_id)
    if host_id is None:
        return False
    connection = registry.get(host_id)
    if connection is None or (router and router.runner_is_online(runner_id)):
        return False
    payload = await helpers._query_host_runner_status_details(
        connection, registry, runner_id, include_boot_identity=True
    )
    if not payload or payload.get("status") not in ("dead", "unknown"):
        return False
    epoch = boot_epoch(payload)
    if epoch is None:
        return False
    session = await asyncio.to_thread(store.get_conversation, session_id)
    authority = await asyncio.to_thread(store.get_conversation, attempt.authority_id)
    resolved_host = (
        binding[1] if binding[1] is not None else await _host_for_runner(store, runner_id)
    )
    if (
        resolved_host != host_id
        or registry.get(host_id) is not connection
        or (router and router.runner_is_online(runner_id))
        or session is None
        or (session.runner_id, session.host_id) != binding
        or authority is None
        or authority.labels.get("omnigent.emergency_stop") != f"stopping:{attempt.claim}"
    ):
        return False
    previous = attempt.get_boot_witness(session_id, binding)
    prefix = f"host:{host_id}|" if binding[1] is None else ""
    if prefix and previous is not None and not previous.startswith(prefix):
        # An old binding to a different host is not evidence of a kernel reboot.
        return False
    previous_epoch = previous.removeprefix(prefix) if previous is not None else None
    if confirms_boot_change(previous_epoch, epoch):
        return True
    # Preserve the first vector across partial restarts. A changed evidence
    # algorithm is rebaselined once and cannot itself count as a reboot.
    witness = previous if _same_boot_identity_format(previous_epoch, epoch) else f"{prefix}{epoch}"
    assert witness is not None
    attempt.record_boot_witness(session_id, binding, witness)
    return False


async def _host_for_runner(store: ConversationStore, runner_id: str) -> str | None:
    """Infer only from workspace-scoped rows retaining this exact runner lease."""
    rows = await asyncio.to_thread(store.list_conversations_by_runner_id, runner_id)
    hosts = {row.host_id for row in rows if row.runner_id == runner_id and row.host_id}
    return next(iter(hosts)) if len(hosts) == 1 else None
