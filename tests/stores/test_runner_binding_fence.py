"""Runner stop fences exclude attachments across actual store transactions."""

import asyncio
import threading
from contextlib import contextmanager

import pytest

from omnigent.runner.binding_fence import RunnerBindingFenced, runner_binding_fence
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


@pytest.fixture
def store(tmp_path):
    return SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'fence.db'}")


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "set", "replace", "bundle"])
async def test_active_stop_rejects_new_attachment_without_partial_rows(store, operation):
    target = store.create_conversation()
    new_id = "a" * 32

    def attach():
        if operation == "create":
            return store.create_conversation(conversation_id=new_id, runner_id="stopping")
        if operation == "set":
            return store.set_runner_id(target.id, "stopping")
        if operation == "replace":
            return store.replace_runner_id(target.id, "stopping")
        return store._create_session_with_agent_with_id(
            new_id,
            agent_id="b" * 32,
            agent_name="QA",
            agent_bundle_location="qa/bundle",
            agent_description=None,
            runner_id="stopping",
        )

    async with runner_binding_fence("stopping"):
        with pytest.raises(RunnerBindingFenced) as error:
            await asyncio.to_thread(attach)
        assert error.value.http_status == 409
        assert store.get_conversation(new_id) is None
        assert store.get_conversation(target.id).runner_id is None
        assert store.create_conversation(runner_id="unrelated").runner_id == "unrelated"
    await asyncio.to_thread(attach)  # release permits a later explicit admission


@pytest.mark.asyncio
async def test_stop_waits_for_previously_admitted_store_commit_then_sees_sibling(
    store, monkeypatch
):
    entered, release = threading.Event(), threading.Event()
    original = store._session

    @contextmanager
    def paused_commit(name):
        with original(name) as session:
            yield session
            if name == "insert_conversation_metadata":
                entered.set()
                assert release.wait(5)

    monkeypatch.setattr(store, "_session", paused_commit)
    writer = asyncio.create_task(
        asyncio.to_thread(store.create_conversation, runner_id="stopping")
    )
    assert await asyncio.to_thread(entered.wait, 5)
    snapshot = []
    stopping_entered = asyncio.Event()

    async def stop():
        stopping_entered.set()
        async with runner_binding_fence("stopping"):
            snapshot.extend(
                await asyncio.to_thread(store.list_conversations_by_runner_id, "stopping")
            )

    stopping = asyncio.create_task(stop())
    await stopping_entered.wait()
    await asyncio.sleep(0)
    assert not stopping.done()
    release.set()
    child = await writer
    await stopping
    assert [item.id for item in snapshot] == [child.id]


@pytest.mark.asyncio
async def test_clear_rebind_and_fork_cannot_attach_to_captured_runner(store):
    source = store.create_conversation(runner_id="stopping")
    async with runner_binding_fence("stopping"):
        assert store.fork_conversation(source.id).runner_id is None
        store.clear_runner_id(source.id)
        with pytest.raises(RunnerBindingFenced):
            store.set_runner_id(source.id, "stopping")
        assert store.replace_runner_id(source.id, "new-runner").runner_id == "new-runner"
        store.clear_host_binding(source.id)
        assert store.get_conversation(source.id).runner_id is None


@pytest.mark.asyncio
async def test_nested_stop_and_cancel_release_only_their_own_fence(store):
    target = store.create_conversation()
    entered = asyncio.Event()

    async def stop():
        async with runner_binding_fence("stopping"):
            entered.set()
            await asyncio.Event().wait()

    async with runner_binding_fence("stopping"):
        task = asyncio.create_task(stop())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(RunnerBindingFenced):
            store.set_runner_id(target.id, "stopping")
    assert store.set_runner_id(target.id, "stopping")


@pytest.mark.asyncio
async def test_uncertain_stop_quarantines_until_same_key_confirmed_retry(store):
    target = store.create_conversation()
    with pytest.raises(TimeoutError):
        async with runner_binding_fence("uncertain", failure_key="root"):
            raise TimeoutError("host acknowledgement was lost")
    with pytest.raises(RunnerBindingFenced):
        store.set_runner_id(target.id, "uncertain")
    async with runner_binding_fence("uncertain", failure_key="other-root"):
        pass
    with pytest.raises(RunnerBindingFenced):
        store.set_runner_id(target.id, "uncertain")
    async with runner_binding_fence("uncertain", failure_key="root"):
        pass  # confirmed retry; this claim alone is released
    assert store.set_runner_id(target.id, "uncertain")


@pytest.mark.asyncio
async def test_cancelled_keyed_stop_retains_quarantine(store):
    target = store.create_conversation()
    entered = asyncio.Event()

    async def stop():
        async with runner_binding_fence("cancelled", failure_key="root"):
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(stop())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(RunnerBindingFenced):
        await asyncio.to_thread(store.set_runner_id, target.id, "cancelled")
    async with runner_binding_fence("cancelled", failure_key="root"):
        pass
    assert store.set_runner_id(target.id, "cancelled")


@pytest.mark.asyncio
async def test_concurrent_quarantines_require_each_owner_to_confirm_retry(store):
    target = store.create_conversation()
    entered = [asyncio.Event(), asyncio.Event()]

    async def stop(index):
        async with runner_binding_fence("shared", failure_key=str(index)):
            entered[index].set()
            await entered[1 - index].wait()
            raise TimeoutError("uncertain kill")

    outcomes = await asyncio.gather(stop(0), stop(1), return_exceptions=True)
    assert all(isinstance(outcome, TimeoutError) for outcome in outcomes)
    async with runner_binding_fence("shared", failure_key="0"):
        pass
    with pytest.raises(RunnerBindingFenced):
        store.set_runner_id(target.id, "shared")
    async with runner_binding_fence("shared", failure_key="1"):
        pass
    assert store.set_runner_id(target.id, "shared")
