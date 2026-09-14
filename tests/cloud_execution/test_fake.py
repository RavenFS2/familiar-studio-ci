from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

import omnigent.cloud_execution as cloud_execution
from omnigent.cloud_execution.adapter import (
    CloudAuthenticationError,
    CloudExecutionCoordinator,
    CloudExecutionError,
    CloudQuotaRefusal,
    CloudTransientError,
)
from omnigent.cloud_execution.fake import FakeCloudCodingProvider, FakeCloudTaskScript
from omnigent.cloud_execution.models import (
    CloudArtifact,
    CloudEvent,
    CloudTaskState,
    CreateCloudTask,
)


async def test_coordinator_runs_two_cells_while_a_third_waits() -> None:
    coordinator = CloudExecutionCoordinator()
    release = asyncio.Event()
    started: list[int] = []

    async def cell(number: int) -> int:
        started.append(number)
        await release.wait()
        return number

    tasks = [asyncio.create_task(coordinator.run(lambda n=n: cell(n))) for n in range(3)]
    await asyncio.sleep(0)

    assert started == [0, 1]
    assert not tasks[2].done()
    release.set()
    assert await asyncio.gather(*tasks) == [0, 1, 2]


@pytest.mark.parametrize("outcome", ["success", "failure", "cancellation"])
async def test_coordinator_releases_permit_for_every_exit(outcome: str) -> None:
    coordinator = CloudExecutionCoordinator(max_concurrency=1)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def first() -> None:
        entered.set()
        await release.wait()
        if outcome == "failure":
            raise RuntimeError("scripted failure")

    first_task = asyncio.create_task(coordinator.run(first))
    await entered.wait()
    second_task = asyncio.create_task(coordinator.run(_return_42))
    await asyncio.sleep(0)
    assert not second_task.done()

    if outcome == "cancellation":
        first_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first_task
    else:
        release.set()
        if outcome == "failure":
            with pytest.raises(RuntimeError, match="scripted failure"):
                await first_task
        else:
            await first_task

    assert await second_task == 42


async def _return_42() -> int:
    return 42


def test_fake_reports_complete_deterministic_capabilities() -> None:
    capabilities = FakeCloudCodingProvider().capabilities
    assert capabilities.private_github is True
    assert capabilities.polling is True
    assert capabilities.streaming is False
    assert capabilities.cancel is True
    assert capabilities.patch is True
    assert capabilities.branch is True
    assert capabilities.pull_request is False
    assert capabilities.artifacts is True
    assert capabilities.logs is True


def test_package_exports_coordinator_and_deterministic_fake() -> None:
    assert cloud_execution.CloudExecutionCoordinator is CloudExecutionCoordinator
    assert cloud_execution.FakeCloudCodingProvider is FakeCloudCodingProvider


def _create_request() -> CreateCloudTask:
    return CreateCloudTask(
        prompt="Fix the focused test",
        provider_source_id="fake-source-1",
        starting_branch="main",
        title="Focused repair",
        require_plan_approval=False,
        output_mode="patch",
    )


async def test_fake_runs_scripted_lifecycle_to_completed_patch() -> None:
    provider = FakeCloudCodingProvider(
        scripts=(
            FakeCloudTaskScript(
                states=(
                    CloudTaskState.QUEUED,
                    CloudTaskState.PLANNING,
                    CloudTaskState.RUNNING,
                    CloudTaskState.COMPLETED,
                ),
                patch="diff --git a/a.py b/a.py",
                base_commit="abc123",
            ),
        )
    )

    task = await provider.create_task(_create_request())
    assert task.provider_id == "fake-task-1"
    assert task.state is CloudTaskState.QUEUED
    assert (await provider.get_task(task.provider_id)).state is CloudTaskState.PLANNING
    assert (await provider.get_task(task.provider_id)).state is CloudTaskState.RUNNING
    completed = await provider.get_task(task.provider_id)
    assert completed.state is CloudTaskState.COMPLETED
    assert completed.outputs == (
        CloudArtifact(
            kind="patch",
            media_type="text/x-diff",
            base_commit="abc123",
            patch="diff --git a/a.py b/a.py",
        ),
    )


async def test_fake_approval_advances_an_awaiting_plan() -> None:
    provider = FakeCloudCodingProvider(
        scripts=(
            FakeCloudTaskScript(
                states=(
                    CloudTaskState.AWAITING_APPROVAL,
                    CloudTaskState.RUNNING,
                    CloudTaskState.COMPLETED,
                )
            ),
        )
    )
    task = await provider.create_task(_create_request())

    assert (await provider.approve_plan(task.provider_id)).state is CloudTaskState.RUNNING
    assert (await provider.get_task(task.provider_id)).state is CloudTaskState.COMPLETED


async def test_fake_can_script_task_failure() -> None:
    provider = FakeCloudCodingProvider(
        scripts=(
            FakeCloudTaskScript(
                states=(CloudTaskState.RUNNING, CloudTaskState.FAILED),
                safe_error="scripted failure",
            ),
        )
    )
    task = await provider.create_task(_create_request())

    failed = await provider.get_task(task.provider_id)
    assert failed.state is CloudTaskState.FAILED
    assert failed.safe_error == "scripted failure"


@pytest.mark.parametrize(
    "refusal",
    [
        CloudQuotaRefusal("scripted quota refusal"),
        CloudAuthenticationError("scripted access refusal"),
    ],
)
async def test_fake_can_refuse_creation_with_typed_error(refusal: CloudExecutionError) -> None:
    provider = FakeCloudCodingProvider(scripts=(FakeCloudTaskScript(create_error=refusal),))

    with pytest.raises(type(refusal), match=str(refusal)):
        await provider.create_task(_create_request())


async def test_fake_transient_poll_failure_recovers_deterministically() -> None:
    provider = FakeCloudCodingProvider(
        scripts=(
            FakeCloudTaskScript(
                states=(CloudTaskState.RUNNING, CloudTaskState.COMPLETED), poll_failures=1
            ),
        )
    )
    task = await provider.create_task(_create_request())

    with pytest.raises(CloudTransientError, match="scripted transient poll failure"):
        await provider.get_task(task.provider_id)
    assert (await provider.get_task(task.provider_id)).state is CloudTaskState.COMPLETED


async def test_fake_supported_cancel_returns_terminal_cancelled_failure() -> None:
    provider = FakeCloudCodingProvider(
        scripts=(FakeCloudTaskScript(states=(CloudTaskState.RUNNING,)),)
    )
    task = await provider.create_task(_create_request())

    cancelled = await provider.cancel_task(task.provider_id)
    assert cancelled.state is CloudTaskState.FAILED
    assert cancelled.safe_error == "Task cancelled"
    assert (await provider.get_task(task.provider_id)) == cancelled


async def test_fake_uses_injected_clock_for_messages_and_preserves_events() -> None:
    now = datetime(2026, 8, 25, 12, 0, tzinfo=UTC)
    scripted_event = CloudEvent(
        provider_event_id="event-1",
        timestamp=now,
        originator="agent",
        description="Started work",
    )
    provider = FakeCloudCodingProvider(
        scripts=(
            FakeCloudTaskScript(states=(CloudTaskState.AWAITING_INPUT,), events=(scripted_event,)),
        ),
        clock=lambda: now,
    )
    task = await provider.create_task(_create_request())

    returned = await provider.send_message(task.provider_id, "Use the narrow fix")
    events = await provider.list_events(task.provider_id)
    assert returned.state is CloudTaskState.AWAITING_INPUT
    assert events == (
        scripted_event,
        CloudEvent(
            provider_event_id="fake-message-1",
            timestamp=now,
            originator="user",
            description="Use the narrow fix",
        ),
    )


async def test_fake_lists_only_provider_discovered_sources() -> None:
    sources = await FakeCloudCodingProvider().list_sources()

    assert [(source.provider_id, source.display_name) for source in sources] == [
        ("fake-source-1", "Fake source")
    ]
