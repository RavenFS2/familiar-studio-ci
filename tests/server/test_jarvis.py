"""Observer recovery without model polling, with owner ACL rechecks."""

from unittest.mock import AsyncMock

import pytest

from omnigent.server.jarvis import JarvisObserver
from omnigent.stores.jarvis_store import JarvisStore


@pytest.fixture
def store(tmp_path):
    result = JarvisStore(f"sqlite:///{tmp_path / 'observer.db'}")
    result.reserve("alice")
    result.activate("alice")
    result.track(
        "alice", {"session_id": "project", "title": "Test", "workspace": "/test", "host_id": None}
    )
    return result


def observer(store, *, busy=False, allowed=True):
    return JarvisObserver(
        store,
        inspect_project=AsyncMock(
            return_value={
                "incident_key": "task:1:failed",
                "kind": "failed",
                "summary": "Failed",
                "phase": "planning",
            }
        ),
        can_access=AsyncMock(return_value=allowed),
        is_busy=AsyncMock(return_value=busy),
        wake=AsyncMock(return_value="delivered"),
    )


@pytest.mark.asyncio
async def test_observer_dedupes_restarts_and_idle_never_calls_model(store):
    service = observer(store)
    await service.tick()
    await service.tick()
    assert service.wake.await_count == 1
    restarted = observer(store)
    await restarted.tick()
    restarted.wake.assert_not_awaited()
    restarted.inspect_project.return_value = None
    await restarted.tick()
    restarted.wake.assert_not_awaited()


@pytest.mark.asyncio
async def test_busy_and_paused_preserve_queue(store):
    service = observer(store, busy=True)
    await service.tick()
    service.wake.assert_not_awaited()
    assert store.events("alice")[0]["status"] == "pending"
    service.is_busy.return_value = False
    store.set_paused("alice", True)
    await service.tick()
    service.wake.assert_not_awaited()
    store.set_paused("alice", False)
    await service.tick()
    service.wake.assert_awaited_once()


@pytest.mark.asyncio
async def test_revoked_project_never_dispatches_and_unknown_is_not_retried(store):
    service = observer(store, allowed=False)
    await service.tick()
    service.inspect_project.assert_not_awaited()
    service.wake.assert_not_awaited()
    service.can_access.return_value = True
    service.wake.side_effect = TimeoutError("unknown delivery")
    await service.tick()
    assert store.events("alice")[0]["status"] == "uncertain"
    await service.tick()
    assert service.wake.await_count == 1


@pytest.mark.asyncio
async def test_acl_revoked_between_observe_and_dispatch(store):
    service = observer(store)
    service.can_access.side_effect = [True, False]
    await service.tick()
    service.wake.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_observers_only_one_dispatch(store):
    import asyncio

    first, second = observer(store), observer(store)
    await asyncio.gather(first.tick(), second.tick())
    assert first.wake.await_count + second.wake.await_count == 1


@pytest.mark.asyncio
async def test_tick_sweeps_durable_monitors_after_profile_observation(store):
    sweep = AsyncMock()
    service = JarvisObserver(
        store,
        inspect_project=AsyncMock(return_value=None),
        wake=AsyncMock(),
        can_access=AsyncMock(return_value=True),
        is_busy=AsyncMock(return_value=False),
        sweep=sweep,
    )
    await service.tick()
    sweep.assert_awaited_once()
    # Profiles gone entirely: the durable sweep still runs on every tick.
    store.untrack("alice", "project")
    await service.tick()
    assert sweep.await_count == 2


@pytest.mark.asyncio
async def test_project_managers_receive_only_own_events_despite_global_pause(store):
    import asyncio

    store.untrack("alice", "project")
    ids = []
    for name in ("a", "b"):
        sid = store.reserve_discussion("alice", name, title=name, host_id="host", workspace="/p")
        store.activate_discussion("alice", sid)
        store.reserve_council(
            "alice", sid, {"session_id": name, "title": name, "host_id": "host", "workspace": "/p"}
        )
        ids.append(sid)
    store.set_paused("alice", True)
    store.set_paused("alice", True, session_id=ids[0])
    first, second = observer(store), observer(store)
    await asyncio.gather(first.tick(), second.tick())
    calls = first.wake.await_args_list + second.wake.await_args_list
    assert len(calls) == 1
    assert calls[0].args[0]["session_id"] == ids[1]
    assert calls[0].args[1]["project_session_id"] == "b"
    store.set_paused("alice", False, session_id=ids[0])
    restarted = observer(store)
    await restarted.tick()
    restarted.wake.assert_awaited_once()
    assert restarted.wake.call_args.args[0]["session_id"] == ids[0]
    assert restarted.wake.call_args.args[1]["project_session_id"] == "a"
