import asyncio

import pytest

from omnigent.runner.os_shell_lifecycle import ShellLifecycle


@pytest.mark.asyncio
async def test_stop_waits_for_detached_tool_cleanup_and_fences_only_target():
    registry = ShellLifecycle()
    started, cleanup, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def operation():
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleanup.set()
            await release.wait()
            raise
        return {"exit_code": 0}

    task = asyncio.create_task(registry.run("target", operation))
    await started.wait()
    stop = asyncio.create_task(registry.stop("target"))
    await cleanup.wait()
    assert not registry.drained("target")
    assert not stop.done()
    with pytest.raises(RuntimeError, match="stopped"):
        await registry.run("target", operation)
    assert await registry.run("neighbor", lambda: asyncio.sleep(0, result={"exit_code": 0})) == {
        "exit_code": 0
    }
    release.set()
    assert await stop
    with pytest.raises(asyncio.CancelledError):
        await task
    assert registry.drained("target")


@pytest.mark.asyncio
async def test_timeout_does_not_forget_cleanup_or_allow_new_turn():
    registry = ShellLifecycle()
    started, release = asyncio.Event(), asyncio.Event()

    async def operation():
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await release.wait()
            raise
        return {"exit_code": 0}

    task = asyncio.create_task(registry.run("target", operation))
    await started.wait()
    assert not await registry.stop("target", timeout=0.01)
    assert not registry.drained("target")
    with pytest.raises(RuntimeError, match="cleanup"):
        registry.resume("target")
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    registry.resume("target")
    assert registry.drained("target")


@pytest.mark.asyncio
async def test_failed_cleanup_stays_unknown():
    registry = ShellLifecycle()
    assert await registry.run(
        "target", lambda: asyncio.sleep(0, result={"cleanup_failed": True})
    ) == {"cleanup_failed": True}
    assert not registry.drained("target")
    assert not await registry.stop("target")


@pytest.mark.asyncio
async def test_managed_start_is_uncertain_before_reply_and_cannot_bypass_stop():
    registry = ShellLifecycle()
    registry.note_managed_start("target")
    assert not registry.drained("target")
    assert not await registry.stop("target")
    with pytest.raises(RuntimeError, match="stopped"):
        registry.note_managed_start("target")
    assert registry.drained("neighbor")
