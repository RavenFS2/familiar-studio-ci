"""Private stop evidence survives server restarts, but never a resumed generation."""

import pytest

from omnigent.server.emergency_stop import EmergencyStopService
from omnigent.server.emergency_stop_receipts import current_stop_attempt
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [False, True])
async def test_only_successful_stop_persists_final_execution_receipt(db_uri, complete):
    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation(runner_id="owned-runner")
    binding = (root.runner_id, root.host_id)

    def first_stop(session_id):
        attempt = current_stop_attempt.get()
        assert attempt is not None
        attempt.record(session_id, binding)
        if not complete:
            raise RuntimeError("host status unknown")

    service = EmergencyStopService(store, stop_session=first_stop)
    assert (await service.stop(root.id)).incomplete is not complete
    store = SqlAlchemyConversationStore(db_uri)
    observed = []

    def offline_retry(session_id):
        attempt = current_stop_attempt.get()
        assert attempt is not None
        observed.append(attempt.execution_stopped(session_id, binding))
        if not observed[-1]:
            raise RuntimeError("host status still unknown")

    service = EmergencyStopService(store, stop_session=offline_retry)
    assert (await service.stop(root.id)).incomplete is not complete
    assert observed == [complete]
    if complete:
        await service.restart_tree(root.id, confirmed=True)
        assert (await service.stop(root.id)).incomplete
        assert observed == [True, False]


@pytest.mark.asyncio
async def test_callback_success_without_cleanup_does_not_mint_execution_proof(db_uri):
    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation()
    service = EmergencyStopService(store, stop_session=lambda _session_id: None)
    assert not (await service.stop(root.id)).incomplete
    assert store.emergency_stop_receipts().get(root.id) is None


@pytest.mark.asyncio
async def test_changed_binding_cannot_promote_cleanup_to_execution_proof(db_uri):
    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation(runner_id="old-runner")

    def stop(session_id):
        attempt = current_stop_attempt.get()
        assert attempt is not None
        attempt.record(session_id, (root.runner_id, root.host_id))
        store.replace_runner_id(session_id, "new-runner")

    assert (await EmergencyStopService(store, stop_session=stop).stop(root.id)).incomplete
    receipt = store.emergency_stop_receipts()[root.id]
    assert receipt.confirmed
    assert not receipt.execution_stopped


@pytest.mark.asyncio
async def test_receipt_survives_service_and_store_recreation(db_uri):
    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation()
    binding = ("runner", "host")

    def first_stop(session_id):
        attempt = current_stop_attempt.get()
        assert attempt is not None
        attempt.record(session_id, binding)
        raise RuntimeError("host acknowledgement lost")

    assert (await EmergencyStopService(store, stop_session=first_stop).stop(root.id)).incomplete
    store = SqlAlchemyConversationStore(db_uri)

    def retry(session_id):
        attempt = current_stop_attempt.get()
        assert attempt is not None
        assert attempt.confirmed(session_id, binding)
        assert not attempt.confirmed(session_id, ("other", "host"))

    service = EmergencyStopService(store, stop_session=retry)
    assert not (await service.stop(root.id)).incomplete
    # A second retry must retain the proof, even when no new runner proof is available.
    assert not (await EmergencyStopService(store, stop_session=retry).stop(root.id)).incomplete
    await service.restart_tree(root.id, confirmed=True)

    def after_resume(session_id):
        attempt = current_stop_attempt.get()
        assert attempt is not None
        assert not attempt.confirmed(session_id, binding)

    assert not (
        await EmergencyStopService(store, stop_session=after_resume).stop(root.id)
    ).incomplete


def test_boot_witness_is_pending_private_and_generation_scoped(db_uri):
    from omnigent.db import workspace_scope
    from omnigent.server.emergency_stop_receipts import StopAttempt

    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation()
    other = store.create_conversation()
    key = "omnigent.emergency_stop"
    assert store.compare_and_set_label(root.id, key, {None}, "stopping:first")
    attempt = StopAttempt(root.id, "first", None, store.emergency_stop_receipts())
    binding = ("runner", "host")
    attempt.record_boot_witness(root.id, binding, "wsl:linux-boot:windows-boot")
    assert not attempt.confirmed(root.id, binding)
    fork = store.fork_conversation(root.id)
    assert attempt.get_boot_witness(fork.id, binding) is None
    assert attempt.get_boot_witness(root.id, binding) == "wsl:linux-boot:windows-boot"
    assert attempt.get_boot_witness(other.id, binding) is None
    assert attempt.get_boot_witness(root.id, ("new-runner", "host")) is None
    assert (
        StopAttempt(other.id, "first", None, store.emergency_stop_receipts()).get_boot_witness(
            root.id, binding
        )
        is None
    )
    with workspace_scope(42):
        assert attempt.get_boot_witness(root.id, binding) is None
    # A lost CAS cannot transfer authority. A successful retry transfers pending evidence too.
    assert not store.compare_and_set_label(root.id, key, {None}, "stopping:stale")
    assert store.compare_and_set_label(root.id, key, {"stopping:first"}, f"retry:{root.id}:first")
    assert store.compare_and_set_label(root.id, key, {f"retry:{root.id}:first"}, "stopping:second")
    retry = StopAttempt(
        root.id, "second", None, SqlAlchemyConversationStore(db_uri).emergency_stop_receipts()
    )
    assert retry.get_boot_witness(root.id, binding) == "wsl:linux-boot:windows-boot"
    assert not retry.confirmed(root.id, binding)
    retry.record(root.id, binding)
    assert retry.confirmed(root.id, binding)
    assert retry.get_boot_witness(root.id, binding) == "wsl:linux-boot:windows-boot"
    with pytest.raises(RuntimeError, match="active stop claim"):
        attempt.record(root.id, binding)
    assert store.compare_and_set_label(
        root.id, key, {"stopping:second"}, f"stopped:{root.id}:second"
    )
    assert store.compare_and_set_label(root.id, key, {f"stopped:{root.id}:second"}, None)
    assert retry.get_boot_witness(root.id, binding) is None
    with pytest.raises(RuntimeError, match="active stop claim"):
        retry.record_boot_witness(root.id, binding, "forbidden-after-resume")
    refreshed = store.get_conversation(root.id)
    assert refreshed is not None
    assert not any("receipt" in k for k in refreshed.labels)


def test_concurrent_claim_only_transfers_receipt_to_winner(db_uri):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from omnigent.server.emergency_stop_receipts import StopAttempt

    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation()
    key = "omnigent.emergency_stop"
    binding = ("runner", "host")
    assert store.compare_and_set_label(root.id, key, {None}, "stopping:first")
    StopAttempt(root.id, "first", None, store.emergency_stop_receipts()).record(root.id, binding)
    old = f"retry:{root.id}:first"
    assert store.compare_and_set_label(root.id, key, {"stopping:first"}, old)
    barrier = Barrier(2)

    def claim(value):
        barrier.wait(timeout=5)
        return store.compare_and_set_label(root.id, key, {old}, f"stopping:{value}")

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(claim, ["one", "two"]))
    assert sum(outcomes) == 1
    for value, won in zip(["one", "two"], outcomes, strict=True):
        attempt = StopAttempt(root.id, value, None, store.emergency_stop_receipts())
        assert attempt.confirmed(root.id, binding) is won
