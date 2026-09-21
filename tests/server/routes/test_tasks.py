"""Tests for the task routes (FS-TASK-ENTITY-01, ``/v1/tasks``).

These prove the HTTP surface is a real production path — the thing the
dropped upstream ``tasks`` table never had — and that the store's
refusals survive the trip through it instead of being softened into
successes.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.orchestration.task_acceptance import (
    ACCEPTANCE_COMMAND,
    ACCEPTANCE_MANUAL,
    CHECK_PASSED,
    DRAFT,
    FAILED,
    PROVENANCE_AGENT_REPORTED,
    PROVENANCE_HUMAN_ATTESTED,
    PROVENANCE_PLATFORM_OBSERVED,
    READY,
    RUNNING,
    SUCCEEDED,
    TRANSITION_ACCEPTANCE_INVALID,
    TRANSITION_ACCEPTANCE_NOT_PASSED,
    TRANSITION_MANUAL_NEEDS_HUMAN,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.task_store.sqlalchemy_store import SqlAlchemyTaskStore

_COMMAND_ACCEPTANCE: dict[str, Any] = {
    "kind": ACCEPTANCE_COMMAND,
    "spec": {"command": "pytest -q tests/foo", "expected_exit_code": 0},
}


@pytest.mark.asyncio
async def test_cancelled_receipt_requires_exact_runner_authority(tasks_client, db_uri):
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id

    token = "runner-test-receipt-secret"
    child = SqlAlchemyConversationStore(db_uri).create_conversation(
        runner_id=token_bound_runner_id(token)
    )
    task = await _declare(tasks_client, conversation_id=child.id)
    await _transition(tasks_client, task["id"], READY)
    await _transition(tasks_client, task["id"], RUNNING)
    url = f"/v1/tasks/{task['id']}/cancelled-attempt"
    body = {"conversation_id": child.id, "attempts": 1}
    assert (await tasks_client.post(url, json=body)).status_code == 403
    foreign = await tasks_client.post(
        url, json=body, headers={RUNNER_TUNNEL_TOKEN_HEADER: "foreign"}
    )
    assert foreign.json()["changed"] is False
    accepted = await tasks_client.post(url, json=body, headers={RUNNER_TUNNEL_TOKEN_HEADER: token})
    assert accepted.json()["task"]["state"] == "abandoned"


@pytest.fixture()
def tasks_app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    """
    :returns: An app with the task routes mounted.
    """
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        task_store=SqlAlchemyTaskStore(db_uri),
    )


@pytest.mark.asyncio
async def test_recovery_transition_refuses_stale_runner_without_spending_attempt(
    tasks_client, db_uri
):
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id

    token = "isolated-recovery-owner"
    runner = token_bound_runner_id(token)
    conversation = SqlAlchemyConversationStore(db_uri).create_conversation(runner_id=runner)
    task = await _declare(
        tasks_client,
        conversation_id=conversation.id,
        max_attempts=3,
        acceptance={"kind": "artifact", "spec": {"path": "result.txt"}},
    )
    tid = task["id"]
    for state in (READY, RUNNING):
        assert (await _transition(tasks_client, tid, state)).status_code == 200
    store = SqlAlchemyTaskStore(db_uri)
    store.fail_running_tasks_for_runner(runner, reason_code="runner_exited")
    before = store.get(tid)
    assert before is not None
    body = {"target_state": RUNNING, "recovery": {"expected_attempt": before.attempts}}
    response = await tasks_client.post(
        f"/v1/tasks/{tid}/transitions",
        json=body,
        headers={RUNNER_TUNNEL_TOKEN_HEADER: "stale-runner"},
    )
    assert response.status_code == 403, response.text
    assert store.get(tid) == before
    response = await tasks_client.post(
        f"/v1/tasks/{tid}/transitions", json=body, headers={RUNNER_TUNNEL_TOKEN_HEADER: token}
    )
    assert response.status_code == 200, response.text
    again = await tasks_client.post(
        f"/v1/tasks/{tid}/transitions", json=body, headers={RUNNER_TUNNEL_TOKEN_HEADER: token}
    )
    assert again.status_code == 400
    current = store.get(tid)
    assert current is not None and current.attempts == before.attempts + 1


@pytest_asyncio.fixture()
async def tasks_client(tasks_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """
    :returns: An HTTP client bound to the task app.
    """
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=tasks_app), base_url="http://test"
    ) as client:
        yield client


@pytest.mark.asyncio
async def test_child_artifact_recovery_after_parent_runner_loss(tasks_client, db_uri, tmp_path):
    """Real routes/store preserve the marker and account for the observation attempt."""
    import hashlib
    import json

    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
    from omnigent.runner.task_recovery import recover_task

    token = "isolated-parent-child-recovery"
    runner = token_bound_runner_id(token)
    conversations = SqlAlchemyConversationStore(db_uri)
    parent_session = conversations.create_conversation(runner_id=runner)
    child_session = conversations.create_conversation(
        runner_id=runner, parent_conversation_id=parent_session.id
    )
    parent = await _declare(tasks_client, conversation_id=parent_session.id, max_attempts=3)
    for state in (READY, RUNNING):
        assert (await _transition(tasks_client, parent["id"], state)).status_code == 200
    marker = tmp_path / "marker.txt"
    marker.write_bytes(b"one persisted mutation\n")
    before = marker.stat()
    child = await _declare(
        tasks_client,
        conversation_id=child_session.id,
        parent_task_id=parent["id"],
        max_attempts=3,
        acceptance={
            "kind": "artifact",
            "spec": {
                "path": marker.name,
                "sha256": hashlib.sha256(marker.read_bytes()).hexdigest(),
            },
        },
    )
    for state in (READY, RUNNING):
        assert (await _transition(tasks_client, child["id"], state)).status_code == 200
    store = SqlAlchemyTaskStore(db_uri)
    store.fail_running_tasks_for_runner(runner, reason_code="runner_exited")
    tasks_client.headers[RUNNER_TUNNEL_TOKEN_HEADER] = token

    async def recover():
        return json.loads(
            await recover_task(
                {"task_id": child["id"]},
                server_client=tasks_client,
                conversation_id=child_session.id,
                workspace=tmp_path,
            )
        )

    assert (await recover())["reason"] == "parent_task_recovery_required"
    current = store.get(child["id"])
    assert current is not None and current.attempts == 1
    assert len(store.list_checks(child["id"])) == 1
    assert (await _transition(tasks_client, parent["id"], RUNNING)).status_code == 200
    recovered = await recover()
    assert recovered["status"] == "recovered", recovered
    assert recovered["task"]["state"] == SUCCEEDED
    assert recovered["task"]["attempts"] == 2
    assert recovered["check"]["attempt"] == 2
    assert recovered["check"]["provenance"] == PROVENANCE_PLATFORM_OBSERVED
    checks = store.list_checks(child["id"])
    assert (await recover())["status"] == "already_closed"
    assert store.list_checks(child["id"]) == checks
    assert marker.stat().st_mtime_ns == before.st_mtime_ns
    assert marker.read_bytes() == b"one persisted mutation\n"


async def _declare(client: httpx.AsyncClient, **overrides: Any) -> dict[str, Any]:
    """Declare a task over HTTP.

    :param client: The test client.
    :param overrides: Body fields to override.
    :returns: The response body.
    """
    body: dict[str, Any] = {"goal": "Make the suite green", "acceptance": _COMMAND_ACCEPTANCE}
    body.update(overrides)
    response = await client.post("/v1/tasks", json=body)
    assert response.status_code == 200, response.text
    return response.json()


async def _transition(
    client: httpx.AsyncClient, task_id: str, target: str, reason: str | None = None
) -> httpx.Response:
    """Ask for one transition.

    :param client: The test client.
    :param task_id: The task to move.
    :param target: The requested state.
    :param reason: Terminal reason, when closing.
    :returns: The raw response, so refusals can be inspected.
    """
    payload: dict[str, Any] = {"target_state": target}
    if reason is not None:
        payload["terminal_reason"] = reason
    return await client.post(f"/v1/tasks/{task_id}/transitions", json=payload)


@pytest.mark.asyncio
async def test_declared_task_is_a_draft_with_a_verdict_slot(
    tasks_client: httpx.AsyncClient,
) -> None:
    """A task exists before any work does, and starts without a verdict."""
    task = await _declare(tasks_client)
    assert task["state"] == DRAFT
    assert task["closed"] is False
    assert task["terminal_reason"] is None
    assert task["machine_checkable"] is True
    assert task["attempts"] == 0


@pytest.mark.asyncio
async def test_start_flag_takes_a_declared_task_to_ready(
    tasks_client: httpx.AsyncClient,
) -> None:
    """The common path — declare and start — is one call."""
    task = await _declare(tasks_client, start=True)
    assert task["state"] == READY


@pytest.mark.asyncio
async def test_unusable_acceptance_refuses_the_start(tasks_client: httpx.AsyncClient) -> None:
    """The refusal reaches the caller as a 400 naming its reason code."""
    response = await tasks_client.post(
        "/v1/tasks",
        json={
            "goal": "Do something",
            "acceptance": {"kind": ACCEPTANCE_COMMAND, "spec": {}},
            "start": True,
        },
    )
    assert response.status_code == 400
    assert TRANSITION_ACCEPTANCE_INVALID in response.text


@pytest.mark.asyncio
async def test_malformed_acceptance_block_is_rejected(tasks_client: httpx.AsyncClient) -> None:
    """A body without an acceptance object cannot declare a task at all."""
    response = await tasks_client.post("/v1/tasks", json={"goal": "Do something"})
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_manual_acceptance_is_reported_as_not_machine_checkable(
    tasks_client: httpx.AsyncClient,
) -> None:
    """The flag that keeps human-closed work countable apart."""
    task = await _declare(
        tasks_client,
        acceptance={"kind": ACCEPTANCE_MANUAL, "spec": {"instructions": "Watch the clip"}},
    )
    assert task["machine_checkable"] is False


@pytest.mark.asyncio
async def test_full_lifecycle_closes_with_evidence(tasks_client: httpx.AsyncClient) -> None:
    """Declare, start, verify, close — with the check recorded on the way."""
    task = await _declare(tasks_client, start=True)
    task_id = task["id"]
    assert (await _transition(tasks_client, task_id, RUNNING)).json()["attempts"] == 1

    check = await tasks_client.post(
        f"/v1/tasks/{task_id}/acceptance-checks",
        json={
            "outcome": CHECK_PASSED,
            "provenance": PROVENANCE_HUMAN_ATTESTED,
            "detail": {"exit_code": 0},
            "evidence": "artifacts/pytest.log",
        },
    )
    assert check.status_code == 200, check.text
    assert check.json()["attempt"] == 1
    assert check.json()["kind"] == ACCEPTANCE_COMMAND

    closed = await _transition(tasks_client, task_id, SUCCEEDED, "acceptance command passed")
    assert closed.status_code == 200, closed.text
    body = closed.json()
    assert body["state"] == SUCCEEDED
    assert body["closed"] is True
    assert body["terminal_reason"] == "acceptance command passed"
    assert body["closed_at"] is not None


@pytest.mark.asyncio
async def test_platform_observation_requires_the_task_bound_runner(tasks_client, db_uri) -> None:
    """A normal caller cannot promote its own claim to platform evidence."""
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id

    token = "runner-test-observation-secret"
    conversation = SqlAlchemyConversationStore(db_uri).create_conversation(
        runner_id=token_bound_runner_id(token)
    )
    task = await _declare(tasks_client, conversation_id=conversation.id, start=True)
    task_id = task["id"]
    await _transition(tasks_client, task_id, RUNNING)
    url = f"/v1/tasks/{task_id}/acceptance-checks"
    body = {"outcome": CHECK_PASSED, "provenance": PROVENANCE_PLATFORM_OBSERVED}

    assert (await tasks_client.post(url, json=body)).status_code == 403
    foreign = await tasks_client.post(
        url, json=body, headers={RUNNER_TUNNEL_TOKEN_HEADER: "foreign"}
    )
    assert foreign.status_code == 403

    accepted = await tasks_client.post(url, json=body, headers={RUNNER_TUNNEL_TOKEN_HEADER: token})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["provenance"] == PROVENANCE_PLATFORM_OBSERVED


@pytest.mark.asyncio
async def test_recovery_queue_is_read_only_and_only_recommends_a_fresh_check(
    tasks_client: httpx.AsyncClient, db_uri: str
) -> None:
    """Reading recovery never resumes work; a caller must choose the next check."""
    conversation = SqlAlchemyConversationStore(db_uri).create_conversation(runner_id="runner-lost")
    task = await _declare(
        tasks_client,
        conversation_id=conversation.id,
        max_attempts=3,
        acceptance={"kind": "artifact", "spec": {"path": "result.txt"}},
    )
    await _transition(tasks_client, task["id"], READY)
    await _transition(tasks_client, task["id"], RUNNING)
    store = SqlAlchemyTaskStore(db_uri)
    store.fail_running_tasks_for_runner("runner-lost", reason_code="runner_exited")

    before = store.get(task["id"])
    response = await tasks_client.get("/v1/tasks/recovery")

    assert response.status_code == 200, response.text
    candidate = response.json()["data"][0]
    assert candidate["task"]["id"] == task["id"]
    assert candidate["action"] == "resume_check"
    assert candidate["reason"] == "runner_loss:runner_exited"
    assert store.get(task["id"]) == before


@pytest.mark.asyncio
async def test_recovery_queue_requires_attention_for_command_runner_loss(
    tasks_client: httpx.AsyncClient, db_uri: str
) -> None:
    conversation = SqlAlchemyConversationStore(db_uri).create_conversation(runner_id="runner-lost")
    task = await _declare(tasks_client, conversation_id=conversation.id, max_attempts=3)
    await _transition(tasks_client, task["id"], READY)
    await _transition(tasks_client, task["id"], RUNNING)
    store = SqlAlchemyTaskStore(db_uri)
    store.fail_running_tasks_for_runner("runner-lost", reason_code="runner_exited")

    response = await tasks_client.get("/v1/tasks/recovery", params={"task_id": task["id"]})

    assert response.status_code == 200, response.text
    candidate = response.json()["data"][0]
    assert candidate["action"] == "attention_required"
    assert candidate["reason"] == "command_replay_requires_attention"


@pytest.mark.asyncio
async def test_close_without_evidence_is_refused_over_http(
    tasks_client: httpx.AsyncClient,
) -> None:
    """An agent cannot declare its own work complete by asking nicely."""
    task = await _declare(tasks_client, start=True)
    await _transition(tasks_client, task["id"], RUNNING)
    response = await _transition(tasks_client, task["id"], SUCCEEDED, "trust me")
    assert response.status_code == 400
    assert TRANSITION_ACCEPTANCE_NOT_PASSED in response.text


@pytest.mark.asyncio
async def test_manual_task_cannot_be_closed_by_an_agent_report(
    tasks_client: httpx.AsyncClient,
) -> None:
    """The provenance tier is load-bearing for human-decided work."""
    task = await _declare(
        tasks_client,
        acceptance={"kind": ACCEPTANCE_MANUAL, "spec": {"instructions": "Watch it"}},
        start=True,
    )
    task_id = task["id"]
    await _transition(tasks_client, task_id, RUNNING)
    await tasks_client.post(
        f"/v1/tasks/{task_id}/acceptance-checks",
        json={"outcome": CHECK_PASSED, "provenance": PROVENANCE_AGENT_REPORTED},
    )
    refused = await _transition(tasks_client, task_id, SUCCEEDED, "agent says done")
    assert refused.status_code == 400
    assert TRANSITION_MANUAL_NEEDS_HUMAN in refused.text

    await tasks_client.post(
        f"/v1/tasks/{task_id}/acceptance-checks",
        json={"outcome": CHECK_PASSED, "provenance": PROVENANCE_HUMAN_ATTESTED},
    )
    assert (await _transition(tasks_client, task_id, SUCCEEDED, "reviewed")).status_code == 200


@pytest.mark.asyncio
async def test_checks_are_listed_including_failures(tasks_client: httpx.AsyncClient) -> None:
    """The record of what was tried survives, not only what closed the work."""
    task = await _declare(tasks_client, start=True)
    task_id = task["id"]
    await _transition(tasks_client, task_id, RUNNING)
    for outcome in ("failed", CHECK_PASSED):
        await tasks_client.post(
            f"/v1/tasks/{task_id}/acceptance-checks",
            json={"outcome": outcome, "provenance": PROVENANCE_AGENT_REPORTED},
        )
    listing = await tasks_client.get(f"/v1/tasks/{task_id}/acceptance-checks")
    assert [item["outcome"] for item in listing.json()["data"]] == ["failed", CHECK_PASSED]


@pytest.mark.asyncio
async def test_unknown_check_vocabulary_is_refused_over_http(
    tasks_client: httpx.AsyncClient,
) -> None:
    """An unreadable outcome never reaches the append-only table."""
    task = await _declare(tasks_client, start=True)
    response = await tasks_client.post(
        f"/v1/tasks/{task['id']}/acceptance-checks",
        json={"outcome": "probably-fine", "provenance": PROVENANCE_AGENT_REPORTED},
    )
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_listing_filters_by_state_and_session(tasks_client: httpx.AsyncClient) -> None:
    """The listing a completion metric reads must filter honestly."""
    session_id = "a" * 32
    bound = await _declare(tasks_client, conversation_id=session_id, start=True)
    unbound = await _declare(tasks_client)

    by_session = await tasks_client.get("/v1/tasks", params={"conversation_id": session_id})
    assert [item["id"] for item in by_session.json()["data"]] == [bound["id"]]

    by_state = await tasks_client.get("/v1/tasks", params={"state": DRAFT})
    assert [item["id"] for item in by_state.json()["data"]] == [unbound["id"]]

    both = await tasks_client.get("/v1/tasks", params=[("state", DRAFT), ("state", READY)])
    assert len(both.json()["data"]) == 2


@pytest.mark.asyncio
async def test_unknown_state_filter_is_rejected(tasks_client: httpx.AsyncClient) -> None:
    """A typo in a filter must not silently return everything."""
    response = await tasks_client.get("/v1/tasks", params={"state": "finished"})
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_task_rebinds_to_the_session_that_picks_it_up(
    tasks_client: httpx.AsyncClient,
) -> None:
    """Survival across a restart is the reason the task is not owned by a session."""
    task = await _declare(tasks_client, conversation_id="a" * 32, start=True)
    response = await tasks_client.put(
        f"/v1/tasks/{task['id']}/conversation", json={"conversation_id": "b" * 32}
    )
    assert response.status_code == 200
    assert response.json()["conversation_id"] == "b" * 32


@pytest.mark.asyncio
async def test_acceptance_can_be_repaired_only_while_draft(
    tasks_client: httpx.AsyncClient,
) -> None:
    """A draft is correctable; a runnable task's definition of done is fixed."""
    task = await _declare(tasks_client, acceptance={"kind": ACCEPTANCE_COMMAND, "spec": {}})
    repaired = await tasks_client.put(
        f"/v1/tasks/{task['id']}/acceptance", json=_COMMAND_ACCEPTANCE
    )
    assert repaired.status_code == 200
    assert (await _transition(tasks_client, task["id"], READY)).status_code == 200
    frozen = await tasks_client.put(
        f"/v1/tasks/{task['id']}/acceptance",
        json={"kind": ACCEPTANCE_COMMAND, "spec": {"command": "true"}},
    )
    assert frozen.status_code == 400


@pytest.mark.asyncio
async def test_closed_task_is_immutable_over_http(tasks_client: httpx.AsyncClient) -> None:
    """Nothing reopens a closed task through the API either."""
    task = await _declare(tasks_client, start=True)
    task_id = task["id"]
    await _transition(tasks_client, task_id, RUNNING)
    assert (await _transition(tasks_client, task_id, FAILED, "gave up")).status_code == 200
    assert (await _transition(tasks_client, task_id, RUNNING)).status_code == 400
    rejected = await tasks_client.post(
        f"/v1/tasks/{task_id}/acceptance-checks",
        json={"outcome": CHECK_PASSED, "provenance": PROVENANCE_AGENT_REPORTED},
    )
    assert rejected.status_code == 400


@pytest.mark.asyncio
async def test_unknown_task_is_a_404(tasks_client: httpx.AsyncClient) -> None:
    """Every task-scoped endpoint reports an unknown id the same way."""
    missing = "f" * 32
    assert (await tasks_client.get(f"/v1/tasks/{missing}")).status_code == 404
    assert (await _transition(tasks_client, missing, READY)).status_code == 404
    assert (await tasks_client.get(f"/v1/tasks/{missing}/acceptance-checks")).status_code == 404


@pytest.mark.asyncio
async def test_a_refused_start_names_the_criterion_field(
    tasks_client: httpx.AsyncClient,
) -> None:
    """The 400 must reach the caller with the field name in it.

    Declaring with ``start`` refuses the draft -> ready transition when the
    criterion is malformed. Until 2026-09-07 the whole message was "Refused
    draft -> ready. Reason codes: TRANSITION_ACCEPTANCE_INVALID", so the
    orchestrator could only guess which field to change — and re-sent the
    same shape 25 times in 36 hours.
    """
    response = await tasks_client.post(
        "/v1/tasks",
        json={
            "goal": "g",
            "acceptance": {"kind": ACCEPTANCE_COMMAND, "spec": {"timeout_seconds": 0}},
            "start": True,
        },
    )

    assert response.status_code == 400, response.text
    assert "TRANSITION_ACCEPTANCE_INVALID" in response.text
    assert "command: required field is missing" in response.text
    assert "timeout_seconds: must be at least 1, got 0" in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "spec",
    [
        "pytest -q",
        ["command", "pytest -q"],
        7,
    ],
)
async def test_a_non_object_acceptance_spec_is_refused_by_name(
    tasks_client: httpx.AsyncClient, spec: object
) -> None:
    """The declare route must name the field, not raise ``dict()``'s ValueError.

    ``Task.__post_init__`` calls ``dict(acceptance_spec)``, so a string or a
    list reached the client as the same unhandled 500 that the acceptance-check
    ``detail`` gave until 2026-09-07 — an error that names neither the field
    nor the shape it wanted.
    """
    response = await tasks_client.post(
        "/v1/tasks",
        json={"goal": "g", "acceptance": {"kind": ACCEPTANCE_COMMAND, "spec": spec}},
    )

    assert response.status_code == 400, response.text
    assert "acceptance.spec" in response.text
    assert type(spec).__name__ in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("max_attempts", ["three", [3], {"n": 3}, 2.5])
async def test_a_non_integer_attempt_budget_is_refused_by_name(
    tasks_client: httpx.AsyncClient, max_attempts: object
) -> None:
    """``int(body["max_attempts"])`` raised out of the route as a 500."""
    response = await tasks_client.post(
        "/v1/tasks",
        json={
            "goal": "g",
            "acceptance": _COMMAND_ACCEPTANCE,
            "max_attempts": max_attempts,
        },
    )

    assert response.status_code == 400, response.text
    assert "max_attempts" in response.text
    assert type(max_attempts).__name__ in response.text


@pytest.mark.asyncio
async def test_an_integer_attempt_budget_still_declares(
    tasks_client: httpx.AsyncClient,
) -> None:
    """The guard must not reject the shape the schema asks for."""
    response = await tasks_client.post(
        "/v1/tasks",
        json={"goal": "g", "acceptance": _COMMAND_ACCEPTANCE, "max_attempts": 3},
    )

    assert response.status_code == 200, response.text
    assert response.json()["max_attempts"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "detail",
    [
        "APPROVE",
        ["exit_code", 0],
        ["a", "bb"],
        42,
    ],
)
async def test_a_non_object_detail_is_refused_by_name(
    tasks_client: httpx.AsyncClient, detail: object
) -> None:
    """A non-object ``detail`` must be a 400 naming the field, never a 500.

    ``TaskAcceptanceCheck.__post_init__`` calls ``dict(detail)``, which raises
    ValueError for a string or a list and reached the client as an unhandled
    500 ("dictionary update sequence element #0 has length 1; 2 is required").
    The orchestrator retried the same shape five times in a row without
    learning which field was wrong (2026-09-07).
    """
    task = await _declare(tasks_client, start=True)
    task_id = task["id"]
    await _transition(tasks_client, task_id, RUNNING)

    response = await tasks_client.post(
        f"/v1/tasks/{task_id}/acceptance-checks",
        json={
            "outcome": CHECK_PASSED,
            "provenance": PROVENANCE_AGENT_REPORTED,
            "detail": detail,
        },
    )

    assert response.status_code == 400, response.text
    assert "detail" in response.text
    assert type(detail).__name__ in response.text
