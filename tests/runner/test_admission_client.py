"""Runner-facing client for the server-owned admission lifecycle."""

from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest

from omnigent.runner.admission_client import (
    AdmissionClientError,
    acquire_admission,
    bind_admission,
    release_admission,
    reserve_dispatch_admission,
    schedule_child_admission_release,
)


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="http://server",
    )


@pytest.mark.asyncio
async def test_acquire_posts_canonical_orchestration_facts() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            201,
            json={
                "id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "actor_session_id": "parent",
                "status": "pending",
            },
        )

    async with _client(handler) as client:
        lease = await acquire_admission(
            client,
            reservation_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            actor_session_id="parent",
            seat_id="worker:one",
            agent_name="worker",
            harness="codex-native",
            args={"args": {"purpose": "implement"}},
            workspace=r"C:\repo\feature",
        )

    assert lease.reservation_id == "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert requests[0].url.path == "/v1/admissions/reservations"
    assert json.loads(requests[0].content) == {
        "reservation_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "actor_session_id": "parent",
        "seat_id": "worker:one",
        "agent_name": "worker",
        "provider_family": "openai",
        "provider_account": "subscription:openai",
        "purpose": "implement",
        "workspace": r"C:\repo\feature",
    }


@pytest.mark.asyncio
async def test_acquire_surfaces_stable_refusal_and_fails_closed_on_transport() -> None:
    def refused(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={
                "detail": {
                    "code": "admission_refused",
                    "reason_codes": ["SCOPE_HELD_BY_RUNNING_SEAT"],
                    "blocking_seats": ["other"],
                }
            },
        )

    async with _client(refused) as client:
        with pytest.raises(AdmissionClientError, match=r"SCOPE_HELD_BY_RUNNING_SEAT.*other"):
            await acquire_admission(
                client,
                reservation_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                actor_session_id="parent",
                seat_id="worker:one",
                agent_name="worker",
                harness="codex-native",
                args={"args": {"purpose": "implement"}},
                workspace=r"C:\repo\feature",
            )

    def broken(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    async with _client(broken) as client:
        with pytest.raises(AdmissionClientError, match="unavailable"):
            await acquire_admission(
                client,
                reservation_id="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                actor_session_id="parent",
                seat_id="worker:two",
                agent_name="worker",
                harness=None,
                args={},
                workspace=None,
            )


@pytest.mark.asyncio
async def test_bind_and_release_use_owner_scoped_reservation_routes() -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"status": "bound"})

    async with _client(handler) as client:
        await bind_admission(
            client,
            reservation_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            actor_session_id="parent",
            child_session_id="child",
        )
        await release_admission(
            client,
            reservation_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            actor_session_id="parent",
            reason="terminal:completed",
        )

    assert calls == [
        (
            "/v1/admissions/reservations/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/bind",
            {"actor_session_id": "parent", "child_session_id": "child"},
        ),
        (
            "/v1/admissions/reservations/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/release",
            {"actor_session_id": "parent", "reason": "terminal:completed"},
        ),
    ]


@pytest.mark.asyncio
async def test_dispatch_bind_tracks_terminal_release_for_the_real_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("omnigent.runner.admission_client.acquire_admission", acquire_admission)
    monkeypatch.setattr("omnigent.runner.admission_client.bind_admission", bind_admission)
    monkeypatch.setattr("omnigent.runner.admission_client.release_admission", release_admission)
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/v1/admissions/reservations":
            body = json.loads(request.content)
            return httpx.Response(201, json={"id": body["reservation_id"]})
        return httpx.Response(200, json={"status": "ok"})

    tasks: set[asyncio.Task[None]] = set()
    async with _client(handler) as client:
        admission, error = await reserve_dispatch_admission(
            client,
            actor_session_id="parent",
            seat_id="parent:worker:one",
            agent_name="worker",
            harness="codex-native",
            args={"args": {"purpose": "review"}},
            workspace=None,
            logger=logging.getLogger(__name__),
        )
        assert error is None
        assert admission is not None
        assert await admission.bind("child") is None
        schedule_child_admission_release(
            "child",
            "completed",
            client,
            tasks,
            logging.getLogger(__name__),
        )
        await asyncio.gather(*tasks)

    assert paths == [
        "/v1/admissions/reservations",
        f"/v1/admissions/reservations/{admission.reservation_id}/bind",
        f"/v1/admissions/reservations/{admission.reservation_id}/release",
    ]


@pytest.mark.asyncio
async def test_terminal_release_falls_back_to_verified_child_after_tracking_restart() -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json={"released": 1})

    tasks: set[asyncio.Task[None]] = set()
    async with _client(handler) as client:
        schedule_child_admission_release(
            "child-after-restart",
            "completed",
            client,
            tasks,
            logging.getLogger(__name__),
        )
        await asyncio.gather(*tasks)

    assert paths == [
        "/v1/admissions/children/child-after-restart/release",
    ]
