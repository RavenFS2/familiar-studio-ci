"""An offline tunnel alone, or only a WSL reboot, is not cleanup proof."""

from typing import Any

import pytest

from omnigent.server import host_boot_recovery
from omnigent.server.host_boot_recovery import boot_epoch, confirms_boot_change

A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"
C = "33333333-3333-4333-8333-333333333333"
D = "44444444-4444-4444-8444-444444444444"
OLD_WINDOWS_V1 = "981243c6-9ec2-11f0-9402-cb63ecf8fd0d"
NEW_WINDOWS_V5 = "6425f90f-a027-5201-a7bd-e762be98b913"
LATER_WINDOWS_V5 = "b1457a03-5ac0-5050-8a6a-53ff4ba210b4"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "none",
        "host_changed",
        "removed",
        "ambiguous",
        "rebind",
        "other_workspace",
        "missing",
        "legacy_witness",
    ],
)
async def test_hostless_binding_requires_stable_exact_runner_host(db_uri, monkeypatch, change):
    from types import SimpleNamespace

    from omnigent.db import workspace_scope
    from omnigent.server.emergency_stop_receipts import StopAttempt, current_stop_attempt
    from omnigent.server.routes._sessions import helpers
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    store = SqlAlchemyConversationStore(db_uri)
    host = A.replace("-", "")
    other_host = B.replace("-", "")
    owner = store.create_conversation(runner_id="shared", host_id=host, workspace="/qa")
    child = store.create_conversation(runner_id="shared", parent_conversation_id=owner.id)
    binding = (child.runner_id, child.host_id)
    assert child.host_id is None
    assert store.compare_and_set_label(
        child.id, "omnigent.emergency_stop", {None}, "stopping:claim"
    )
    attempt = StopAttempt(child.id, "claim", None, store.emergency_stop_receipts())
    connection = object()
    registry: Any = SimpleNamespace(get=lambda hid: connection)
    router: Any = SimpleNamespace(runner_is_online=lambda rid: False)
    queries = []
    epoch = [A]

    async def query(*args, **kwargs):
        queries.append(True)
        return {"status": "unknown", "boot_scope": "linux", "kernel_boot_id": epoch[0]}

    monkeypatch.setattr(helpers, "_query_host_runner_status_details", query)
    token = current_stop_attempt.set(attempt)
    try:
        assert not await host_boot_recovery.try_boot_recovery(
            child.id, binding, store, router, registry
        )
        original = attempt.get_boot_witness(child.id, binding)
        assert original == f"host:{host}|linux:{A}"
        epoch[0] = B
        if change == "host_changed":
            store.set_host_id(owner.id, other_host)
        elif change == "missing":
            store.replace_runner_id(owner.id, "unrelated")
        elif change == "legacy_witness":
            attempt.record_boot_witness(child.id, binding, f"linux:{A}")
            original = f"linux:{A}"
        elif change == "ambiguous":
            store.create_conversation(runner_id="shared", host_id=other_host, workspace="/qa")
        elif change == "other_workspace":
            with workspace_scope(42):
                store.create_conversation(runner_id="shared", host_id=other_host, workspace="/qa")

        async def racing_query(*args, **kwargs):
            if change == "removed":
                store.replace_runner_id(owner.id, "unrelated")
            elif change == "rebind":
                store.replace_runner_id(child.id, "unrelated")
            return await query(*args, **kwargs)

        monkeypatch.setattr(helpers, "_query_host_runner_status_details", racing_query)
        result = await host_boot_recovery.try_boot_recovery(
            child.id, binding, store, router, registry
        )
        assert result is (change in {"none", "other_workspace"})
        assert attempt.get_boot_witness(child.id, binding) == original
        if change in {"missing", "ambiguous"}:
            assert len(queries) == 1
    finally:
        current_stop_attempt.reset(token)


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"boot_scope": "linux"},
        {"boot_scope": "linux", "kernel_boot_id": "not-a-uuid"},
        {"boot_scope": "unknown", "kernel_boot_id": A},
        {"boot_scope": "wsl", "kernel_boot_id": A},
        {"boot_scope": "wsl", "kernel_boot_id": A, "windows_boot_id": ""},
    ],
)
def test_missing_or_unverified_epoch_is_not_evidence(payload):
    assert boot_epoch(payload) is None


@pytest.mark.parametrize(
    "old,new,expected",
    [
        (None, f"linux:{A}", False),
        (f"linux:{A}", f"linux:{A}", False),
        (f"linux:{A}", f"linux:{B}", True),
        (f"linux:{A}", f"windows:{B}", False),
        (f"wsl:{A}:{B}", f"wsl:{C}:{B}", False),
        (f"wsl:{A}:{B}", f"wsl:{A}:{D}", False),
        (f"wsl:{A}:{B}", f"wsl:{C}:{D}", True),
        (f"wsl:{A}:{OLD_WINDOWS_V1}", f"wsl:{C}:{NEW_WINDOWS_V5}", False),
        (f"windows:{A}", f"windows:{B}", True),
        ("invalid", f"linux:{A}", False),
    ],
)
def test_all_relevant_kernels_must_change(old, new, expected):
    assert confirms_boot_change(old, new) is expected


def test_valid_wsl_epoch_requires_both_kernel_ids():
    assert (
        boot_epoch({"boot_scope": "wsl", "kernel_boot_id": A, "windows_boot_id": B})
        == f"wsl:{A}:{B}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case,expected",
    [
        ("first", False),
        ("same", False),
        ("changed", True),
        ("alive", False),
        ("online", False),
        ("reconnect", False),
        ("rebind", False),
        ("unlatched", False),
        ("partial_wsl", False),
        ("complete_wsl", True),
        ("missing", False),
    ],
)
async def test_recovery_requires_continuous_authority_and_fresh_host_proof(
    monkeypatch, case, expected
):
    from types import SimpleNamespace

    from omnigent.server.emergency_stop_receipts import current_stop_attempt
    from omnigent.server.routes._sessions import helpers

    binding = ("runner", "host")
    previous = None if case == "first" else f"linux:{A}"
    payload = {"status": "unknown", "boot_scope": "linux", "kernel_boot_id": B}
    if case == "same":
        payload["kernel_boot_id"] = A
    if case == "alive":
        payload["status"] = "alive"
    if case == "missing":
        payload = {"status": "unknown"}
    if case.endswith("wsl"):
        previous = f"wsl:{A}:{B}"
        payload = {
            "status": "unknown",
            "boot_scope": "wsl",
            "kernel_boot_id": C,
            "windows_boot_id": D if case == "complete_wsl" else B,
        }
    session = SimpleNamespace(runner_id="runner", host_id="host")
    authority = SimpleNamespace(labels={"omnigent.emergency_stop": "stopping:claim"})
    store: Any = SimpleNamespace(
        get_conversation=lambda sid: authority if sid == "root" else session
    )
    connection = object()
    current = [connection]
    registry: Any = SimpleNamespace(get=lambda hid: current[0])
    router: Any = SimpleNamespace(runner_is_online=lambda rid: case == "online")
    records = []
    attempt: Any = SimpleNamespace(
        authority_id="root",
        claim="claim",
        get_boot_witness=lambda sid, bound: previous,
        record_boot_witness=lambda sid, bound, epoch: records.append(epoch),
    )

    async def query(*args, **kwargs):
        if case == "reconnect":
            current[0] = object()
        if case == "rebind":
            session.runner_id = "other"
        if case == "unlatched":
            authority.labels.clear()
        return payload

    monkeypatch.setattr(helpers, "_query_host_runner_status_details", query)
    token = current_stop_attempt.set(attempt)
    try:
        result = await host_boot_recovery.try_boot_recovery(
            "session", binding, store, router, registry
        )
    finally:
        current_stop_attempt.reset(token)
    assert result is expected
    if case in {"alive", "online", "reconnect", "rebind", "unlatched", "missing"}:
        assert not records
    elif not expected:
        assert records == [previous or f"linux:{B}"]


@pytest.mark.asyncio
async def test_real_stop_retry_rebaselines_algorithm_then_requires_later_full_reboot(
    db_uri, monkeypatch
):
    from types import SimpleNamespace

    from omnigent.server.emergency_stop import EmergencyStopConfirmationError, EmergencyStopService
    from omnigent.server.emergency_stop_execution import stop_emergency_session
    from omnigent.server.routes._sessions import helpers
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    monkeypatch.setattr("omnigent.runner.binding_fence._states", {})
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation(
        runner_id="old-runner", host_id=A.replace("-", ""), workspace="/work/boot-recovery"
    )
    epochs = [A, OLD_WINDOWS_V1]
    connection = object()
    registry: Any = SimpleNamespace(get=lambda hid: connection)
    router: Any = SimpleNamespace(runner_is_online=lambda rid: False)

    async def no_relay(*args):
        return False

    async def no_client(*args):
        return None

    async def details(*args, **kwargs):
        return {
            "status": "unknown",
            "boot_scope": "wsl",
            "kernel_boot_id": epochs[0],
            "windows_boot_id": epochs[1],
        }

    async def status(*args):
        return "unknown"

    async def stop(sid):
        await stop_emergency_session(sid, store, router, registry)

    monkeypatch.setattr(helpers, "_stop_session_via_runner", no_relay)
    monkeypatch.setattr(helpers, "_stop_session_host_runner", no_relay)
    monkeypatch.setattr(helpers, "_get_runner_client", no_client)
    monkeypatch.setattr(helpers, "_query_host_runner_status_details", details)
    monkeypatch.setattr(helpers, "_query_host_runner_status", status)
    service = EmergencyStopService(store, stop_session=stop)
    assert (await service.stop(session.id, scope="session")).incomplete
    with pytest.raises(EmergencyStopConfirmationError):
        await service.restart_tree(session.id, confirmed=True)
    # New store and service, same durable database, old process no longer exists.
    store = SqlAlchemyConversationStore(db_uri)
    service = EmergencyStopService(store, stop_session=stop)
    epochs[:] = [C, NEW_WINDOWS_V5]
    assert (await service.stop(session.id, scope="session")).incomplete
    receipt = store.emergency_stop_receipts()[session.id]
    assert receipt.boot_witness == f"wsl:{C}:{NEW_WINDOWS_V5}"
    epochs[:] = [D, LATER_WINDOWS_V5]
    assert not (await service.stop(session.id, scope="session")).incomplete
    # Rechecking the completed stop must not demand a vanished PID tombstone.
    service = EmergencyStopService(SqlAlchemyConversationStore(db_uri), stop_session=stop)
    assert not (await service.stop(session.id, scope="session")).incomplete
    await service.restart_tree(session.id, confirmed=True)
    resumed = store.get_conversation(session.id)
    assert resumed is not None
    assert "omnigent.emergency_stop" not in resumed.labels
    # Clearing admission invalidates old evidence; same binding cannot reuse it.
    assert (await service.stop(session.id, scope="session")).incomplete


@pytest.mark.asyncio
async def test_completed_cleanup_survives_loss_of_host_tombstone(db_uri, monkeypatch):
    from types import SimpleNamespace

    import httpx

    from omnigent.server.emergency_stop import EmergencyStopService
    from omnigent.server.emergency_stop_execution import stop_emergency_session
    from omnigent.server.routes._sessions import helpers
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    monkeypatch.setattr("omnigent.runner.binding_fence._states", {})
    store = SqlAlchemyConversationStore(db_uri)
    row = store.create_conversation(
        runner_id="complete-runner", host_id=A.replace("-", ""), workspace="/work/completed-stop"
    )
    live = [True]
    connection = object()
    registry: Any = SimpleNamespace(get=lambda hid: connection)
    router: Any = SimpleNamespace(runner_is_online=lambda rid: live[0])
    client = httpx.AsyncClient(
        base_url="http://runner",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"active": False, "os_shells_drained": True, "os_admission_stopped": True},
            )
        ),
    )

    async def relay(*args):
        return live[0]

    async def get_client(*args):
        return client if live[0] else None

    async def status(*args, **kwargs):
        return None

    async def stop(sid):
        await stop_emergency_session(sid, store, router, registry)

    monkeypatch.setattr(helpers, "_stop_session_via_runner", relay)
    monkeypatch.setattr(helpers, "_stop_session_host_runner", relay)
    monkeypatch.setattr(helpers, "_get_runner_client", get_client)
    monkeypatch.setattr(helpers, "_query_host_runner_status_details", status)
    monkeypatch.setattr(helpers, "_query_host_runner_status", status)
    try:
        service = EmergencyStopService(store, stop_session=stop)
        assert not (await service.stop(row.id, scope="session")).incomplete
        live[0] = False
        store = SqlAlchemyConversationStore(db_uri)
        service = EmergencyStopService(store, stop_session=stop)
        assert not (await service.stop(row.id, scope="session")).incomplete
        await service.restart_tree(row.id, confirmed=True)
    finally:
        await client.aclose()
