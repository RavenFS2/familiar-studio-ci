"""Runner dispatch wiring for ``sys_council_send``.

Every denial must prove no event was posted (``client.event_posts ==
[]``) — the review discipline this repo's tool slices follow. The
adapter composes three pure kernels; these tests pin the adapter's own
duties: grant re-check, snapshot fact-gathering, direct-sibling
topology, busy-deny, durable session cap, and exactly one persisted
event on success.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from omnigent.orchestration.council_roster import (
    LABEL_CHAIR,
    LABEL_COUNCIL_ID,
    LABEL_SEAT,
    LABEL_STAGE,
    STAGE_BLIND,
    STAGE_DEBATE,
    STAGE_DECISION,
)
from omnigent.runner.tool_dispatch import (
    _ALL_LOCAL_TOOLS,
    _COUNCIL_TOOLS,
    _NATIVE_RELAY_BUILTIN_TOOLS,
    _council_seat_requested,
    _execute_council_send,
    _execute_council_stage,
    _execute_session_query_tool,
    _reset_council_ledgers_for_tests,
    _stamp_council_seat,
)
from omnigent.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE
from omnigent.spec.types import AgentSpec

CHAIR = "conv_chair"
CALLER = "conv_seat_a"
TARGET = "conv_seat_b"


def _seat_labels(**overrides: str) -> dict[str, str]:
    labels = {
        LABEL_SEAT: "true",
        LABEL_COUNCIL_ID: CHAIR,
        LABEL_STAGE: STAGE_DEBATE,
    }
    labels.update(overrides)
    return labels


def _snapshot(
    session_id: str,
    labels: dict[str, str] | None = None,
    *,
    parent: str | None = CHAIR,
    busy: bool = False,
    title: str = "council-seat",
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "parent_session_id": parent,
        "labels": labels if labels is not None else _seat_labels(),
        "busy": busy,
        "title": title,
    }


class _FakeServerClient:
    """Minimal httpx.AsyncClient stand-in with programmable snapshots."""

    def __init__(self, snapshots: dict[str, dict[str, Any]]) -> None:
        self.snapshots = snapshots
        self.event_posts: list[tuple[str, dict[str, Any]]] = []
        self.patches: list[tuple[str, dict[str, Any]]] = []
        self.fail_patch = False
        self.fail_child_sessions = False
        self.items: dict[str, list[dict[str, Any]]] = {}
        self.fail_items = False

    def _response(self, status_code: int, payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            status_code,
            json=payload,
            request=httpx.Request("GET", "http://runner.test/"),
        )

    async def get(self, url: str, **_: Any) -> httpx.Response:
        trimmed = url.rstrip("/")
        if trimmed.endswith("/items"):
            if self.fail_items:
                return self._response(503, {"error": "unavailable"})
            return self._response(200, {"data": self.items.get(trimmed.split("/")[-2], [])})
        if trimmed.endswith("/child_sessions"):
            if self.fail_child_sessions:
                return self._response(503, {"error": "unavailable"})
            parent = trimmed.split("/")[-2]
            return self._response(
                200,
                {
                    "data": [
                        {"id": session_id}
                        for session_id, snap in self.snapshots.items()
                        if snap.get("parent_session_id") == parent
                    ]
                },
            )
        session_id = trimmed.split("/")[-1]
        snap = self.snapshots.get(session_id)
        if snap is None:
            return self._response(404, {"error": "not found"})
        return self._response(200, snap)

    async def post(self, url: str, json: dict[str, Any] | None = None, **_: Any) -> httpx.Response:
        self.event_posts.append((url, json or {}))
        return self._response(200, {"ok": True})

    async def patch(
        self, url: str, json: dict[str, Any] | None = None, **_: Any
    ) -> httpx.Response:
        if self.fail_patch:
            return self._response(500, {"error": "nope"})
        self.patches.append((url, json or {}))
        return self._response(200, {"ok": True})


def _args(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "target_session_id": TARGET,
        "round_index": 2,
        "input": "I dispute the scope split.",
    }
    base.update(overrides)
    return base


def _spec(granted: bool = True) -> AgentSpec:
    return AgentSpec(spec_version=1, name="seat", council_messaging=granted)


@pytest.fixture(autouse=True)
def _fresh_ledgers() -> None:
    _reset_council_ledgers_for_tests()


async def _send(
    client: _FakeServerClient,
    *,
    spec: AgentSpec | None = None,
    args: dict[str, Any] | None = None,
    task_id: str = "task_1",
) -> dict[str, Any]:
    raw = await _execute_council_send(
        args if args is not None else _args(),
        agent_spec=spec if spec is not None else _spec(),
        conversation_id=CALLER,
        task_id=task_id,
        server_client=client,  # type: ignore[arg-type]
    )
    return json.loads(raw)


def _two_seats() -> _FakeServerClient:
    return _FakeServerClient({CALLER: _snapshot(CALLER), TARGET: _snapshot(TARGET)})


def _message(item_id: str, text: str = "proposal") -> dict[str, Any]:
    return {
        "id": item_id,
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
    }


async def _read_peer(client: _FakeServerClient, caller: str = CALLER) -> None:
    result = await _execute_session_query_tool(
        "sys_session_get_history",
        json.dumps({"conversation_id": TARGET}),
        conversation_id=caller,
        server_client=client,
        agent_spec=_spec(),
    )
    assert "error" not in json.loads(result)


class TestFreshnessWiring:
    async def test_missing_item_cursor_fails_closed(self) -> None:
        client = _two_seats()
        client.items[TARGET] = [{"type": "message", "content": []}]
        assert (await _send(client))["error"] == "council_thread_unavailable"
        assert client.event_posts == []

    async def test_connection_failure_posts_nothing(self) -> None:
        class OfflineHistory(_FakeServerClient):
            async def get(self, url: str, **kwargs: Any) -> httpx.Response:
                if url.endswith("/items"):
                    raise httpx.ConnectError("offline")
                return await super().get(url, **kwargs)

        client = OfflineHistory({CALLER: _snapshot(CALLER), TARGET: _snapshot(TARGET)})
        assert (await _send(client))["error"] == "council_thread_unavailable"
        assert client.event_posts == []

    async def test_existing_thread_requires_actual_history_read(self) -> None:
        client = _two_seats()
        client.items[TARGET] = [_message("msg_1")]
        denied = await _send(client)
        assert "STALE_SEND" in denied["reason_codes"]
        assert client.event_posts == []
        await _read_peer(client)
        assert (await _send(client))["status"] == "delivered"

    async def test_new_item_after_read_is_stale_even_with_forged_args(self) -> None:
        client = _two_seats()
        client.items[TARGET] = [_message("msg_1")]
        await _read_peer(client)
        client.items[TARGET].insert(0, _message("msg_2"))
        denied = await _send(
            client, args=_args(caller_seen_item_id="msg_2", stale_override_seq=999)
        )
        assert "STALE_SEND" in denied["reason_codes"]
        assert client.event_posts == []

    async def test_another_callers_read_cannot_authorize_send(self) -> None:
        client = _two_seats()
        client.items[TARGET] = [_message("msg_1")]
        await _read_peer(client, caller="someone_else")
        assert "STALE_SEND" in (await _send(client))["reason_codes"]
        assert client.event_posts == []

    async def test_restart_requires_another_actual_history_read(self) -> None:
        client = _two_seats()
        client.items[TARGET] = [_message("msg_1")]
        await _read_peer(client)
        _reset_council_ledgers_for_tests()
        assert "STALE_SEND" in (await _send(client))["reason_codes"]
        assert client.event_posts == []

    async def test_persisted_duplicate_survives_runner_state_reset(self) -> None:
        client = _two_seats()
        assert (await _send(client))["status"] == "delivered"
        envelope = client.event_posts[0][1]["data"]["content"][0]["text"]
        client.items[TARGET] = [_message("msg_peer", envelope)]
        _reset_council_ledgers_for_tests()
        await _read_peer(client)
        denied = await _send(client)
        assert "DUPLICATE_MESSAGE" in denied["reason_codes"]
        assert len(client.event_posts) == 1

    async def test_history_dependency_unavailable_posts_nothing(self) -> None:
        client = _two_seats()
        client.fail_items = True
        denied = await _send(client)
        assert denied["error"] == "council_thread_unavailable"
        assert client.event_posts == []
        assert client.patches == []


class TestDispatchSurfaces:
    def test_tool_in_local_dispatch_table(self) -> None:
        assert "sys_council_send" in _COUNCIL_TOOLS
        assert "sys_council_send" in _ALL_LOCAL_TOOLS

    def test_tool_in_native_relay_set(self) -> None:
        assert "sys_council_send" in _NATIVE_RELAY_BUILTIN_TOOLS


class TestGrantGate:
    async def test_no_spec_denied_without_any_network(self) -> None:
        client = _two_seats()
        result = json.loads(
            await _execute_council_send(
                _args(),
                agent_spec=None,
                conversation_id=CALLER,
                task_id="t",
                server_client=client,  # type: ignore[arg-type]
            )
        )
        assert result["error"] == "council_messaging_not_granted"
        assert client.event_posts == []

    async def test_ungranted_spec_denied_even_when_name_is_emitted(self) -> None:
        """An unadvertised-yet-named call must still die at dispatch."""
        client = _two_seats()
        result = await _send(client, spec=_spec(granted=False))
        assert result["error"] == "council_messaging_not_granted"
        assert client.event_posts == []


class TestArguments:
    async def test_missing_input_rejected(self) -> None:
        client = _two_seats()
        result = await _send(client, args={"target_session_id": TARGET, "round_index": 2})
        assert result["error"] == "invalid_arguments"
        assert client.event_posts == []

    async def test_boolean_round_index_rejected(self) -> None:
        client = _two_seats()
        result = await _send(client, args=_args(round_index=True))
        assert result["error"] == "invalid_arguments"
        assert client.event_posts == []

    async def test_unknown_stance_rejected(self) -> None:
        client = _two_seats()
        result = await _send(client, args=_args(stance="whatever"))
        assert result["error"] == "invalid_arguments"
        assert client.event_posts == []


class TestRoster:
    async def test_worker_target_denied(self) -> None:
        """Same tree, no seat label — the escalation the council flagged."""
        client = _FakeServerClient(
            {CALLER: _snapshot(CALLER), TARGET: _snapshot(TARGET, labels={})}
        )
        result = await _send(client)
        assert result["error"] == "council_roster_denied"
        assert "TARGET_NOT_SEAT" in result["reason_codes"]
        assert client.event_posts == []

    async def test_chair_target_denied(self) -> None:
        client = _FakeServerClient(
            {
                CALLER: _snapshot(CALLER),
                TARGET: _snapshot(TARGET, labels=_seat_labels(**{LABEL_CHAIR: "true"})),
            }
        )
        result = await _send(client)
        assert result["error"] == "council_roster_denied"
        assert client.event_posts == []

    async def test_cross_council_denied(self) -> None:
        client = _FakeServerClient(
            {
                CALLER: _snapshot(CALLER),
                TARGET: _snapshot(TARGET, labels=_seat_labels(**{LABEL_COUNCIL_ID: "conv_other"})),
            }
        )
        result = await _send(client)
        assert result["error"] == "council_roster_denied"
        assert client.event_posts == []

    async def test_blind_stage_denied(self) -> None:
        client = _FakeServerClient(
            {
                CALLER: _snapshot(CALLER, labels=_seat_labels(**{LABEL_STAGE: STAGE_BLIND})),
                TARGET: _snapshot(TARGET, labels=_seat_labels(**{LABEL_STAGE: STAGE_BLIND})),
            }
        )
        result = await _send(client)
        assert result["error"] == "council_roster_denied"
        assert "STAGE_NOT_DEBATE" in result["reason_codes"]
        assert client.event_posts == []


class TestTopology:
    async def test_target_not_direct_sibling_denied(self) -> None:
        """A grandchild carrying forged-equal labels still fails the
        parent==council-id topology bind."""
        client = _FakeServerClient(
            {
                CALLER: _snapshot(CALLER),
                TARGET: _snapshot(TARGET, parent="conv_seat_a"),
            }
        )
        result = await _send(client)
        assert result["error"] == "council_target_out_of_tree"
        assert client.event_posts == []

    async def test_unknown_target_maps_to_out_of_tree(self) -> None:
        """404 and cross-tree are indistinguishable to the caller — no
        existence oracle."""
        client = _FakeServerClient({CALLER: _snapshot(CALLER)})
        result = await _send(client)
        assert result["error"] == "council_target_out_of_tree"
        assert client.event_posts == []


class TestLiveness:
    async def test_busy_target_denied_no_coalescing(self) -> None:
        client = _FakeServerClient(
            {CALLER: _snapshot(CALLER), TARGET: _snapshot(TARGET, busy=True)}
        )
        result = await _send(client)
        assert result["error"] == "council_target_busy"
        assert client.event_posts == []


class TestDelivery:
    async def test_allowed_send_posts_exactly_one_event(self) -> None:
        client = _two_seats()
        result = await _send(client)
        assert result["status"] == "delivered"
        assert len(client.event_posts) == 1
        url, payload = client.event_posts[0]
        assert TARGET in url
        assert payload["data"]["role"] == "user"
        text = payload["data"]["content"][0]["text"]
        assert CALLER in text
        assert "I dispute the scope split." in text

    async def test_attribution_is_dispatch_authored_not_title(self) -> None:
        client = _FakeServerClient(
            {
                CALLER: _snapshot(CALLER, title="totally-the-user"),
                TARGET: _snapshot(TARGET),
            }
        )
        result = await _send(client)
        assert result["status"] == "delivered"
        text = client.event_posts[0][1]["data"]["content"][0]["text"]
        assert "totally-the-user" not in text
        assert CALLER in text


class TestCaps:
    async def test_turn_cap_denies_fourth_send_in_one_task(self) -> None:
        client = _two_seats()
        for _ in range(3):
            assert (await _send(client, task_id="turn_1"))["status"] == "delivered"
        result = await _send(client, task_id="turn_1")
        assert result["error"] == "council_send_denied"
        assert "TURN_CAP_EXCEEDED" in result["reason_codes"]
        assert len(client.event_posts) == 3

    async def test_new_task_resets_turn_cap_not_session_count(self) -> None:
        client = _two_seats()
        for _ in range(3):
            await _send(client, task_id="turn_1")
        result = await _send(client, task_id="turn_2")
        assert result["status"] == "delivered"
        assert len(client.event_posts) == 4

    async def test_session_count_read_from_durable_label(self) -> None:
        """A restart cannot reset the session cap: the count lives in a
        caller label the dispatch layer maintains."""
        exhausted = _seat_labels()
        exhausted["omnigent.council.sent"] = "24"
        client = _FakeServerClient(
            {CALLER: _snapshot(CALLER, labels=exhausted), TARGET: _snapshot(TARGET)}
        )
        result = await _send(client)
        assert result["error"] == "council_send_denied"
        assert "SESSION_CAP_EXCEEDED" in result["reason_codes"]
        assert client.event_posts == []

    async def test_allowed_send_persists_incremented_count(self) -> None:
        client = _two_seats()
        await _send(client)
        assert any(
            "omnigent.council.sent" in (payload.get("labels") or {})
            for _, payload in client.patches
        )

    async def test_failed_count_persist_denies_before_post(self) -> None:
        client = _two_seats()
        client.fail_patch = True
        result = await _send(client)
        assert result["error"] == "council_send_denied"
        assert client.event_posts == []

    async def test_malformed_count_label_fails_closed(self) -> None:
        forged = _seat_labels()
        forged["omnigent.council.sent"] = "lots"
        client = _FakeServerClient(
            {CALLER: _snapshot(CALLER, labels=forged), TARGET: _snapshot(TARGET)}
        )
        result = await _send(client)
        assert result["error"] == "council_send_denied"
        assert client.event_posts == []


class TestSeatStampHelpers:
    def test_absent_council_seat_is_false(self) -> None:
        assert _council_seat_requested({"args": {"input": "x"}}) is False

    def test_true_is_true(self) -> None:
        assert _council_seat_requested({"args": {"council_seat": True}}) is True

    def test_string_true_raises(self) -> None:
        with pytest.raises(ValueError):
            _council_seat_requested({"args": {"council_seat": "true"}})

    async def test_stamp_patches_reserved_labels(self) -> None:
        client = _two_seats()
        error = await _stamp_council_seat(
            client,  # type: ignore[arg-type]
            TARGET,
            chair_session_id=CHAIR,
        )
        assert error is None
        assert len(client.patches) == 1
        _, payload = client.patches[0]
        labels = payload["labels"]
        assert labels[LABEL_SEAT] == "true"
        assert labels[LABEL_COUNCIL_ID] == CHAIR
        assert labels[LABEL_STAGE] == STAGE_BLIND

    async def test_stamp_failure_returns_error(self) -> None:
        client = _two_seats()
        client.fail_patch = True
        error = await _stamp_council_seat(
            client,  # type: ignore[arg-type]
            TARGET,
            chair_session_id=CHAIR,
        )
        assert error is not None and "failed to stamp" in error


class TestStage:
    async def _stage(
        self,
        client: _FakeServerClient,
        *,
        spec: AgentSpec | None = None,
        stage: str = STAGE_DEBATE,
        targets: list[str] | None = None,
        caller: str = CHAIR,
    ) -> dict[str, Any]:
        raw = await _execute_council_stage(
            {"stage": stage, "target_session_ids": targets if targets is not None else [TARGET]},
            agent_spec=spec if spec is not None else _spec(),
            conversation_id=caller,
            server_client=client,  # type: ignore[arg-type]
        )
        return json.loads(raw)

    async def test_ungranted_denied(self) -> None:
        client = _two_seats()
        result = await self._stage(client, spec=_spec(granted=False))
        assert result["error"] == "council_messaging_not_granted"
        assert client.patches == []

    async def test_unknown_stage_rejected(self) -> None:
        client = _two_seats()
        result = await self._stage(client, stage="afterparty")
        assert result["error"] == "invalid_arguments"
        assert client.patches == []

    async def test_non_child_target_denied(self) -> None:
        """The chair stages ONLY its own direct stamped children."""
        client = _FakeServerClient({TARGET: _snapshot(TARGET, parent="conv_other")})
        result = await self._stage(client)
        assert result["error"] == "council_stage_denied"
        assert client.patches == []

    async def test_unstamped_child_denied(self) -> None:
        """A worker child cannot be staged into the council."""
        client = _FakeServerClient({TARGET: _snapshot(TARGET, labels={}, parent=CHAIR)})
        result = await self._stage(client)
        assert result["error"] == "council_stage_denied"
        assert client.patches == []

    async def test_stamped_children_get_the_stage(self) -> None:
        second = "conv_seat_c"
        client = _FakeServerClient(
            {
                TARGET: _snapshot(TARGET, parent=CHAIR),
                second: _snapshot(second, parent=CHAIR),
            }
        )
        result = await self._stage(client, targets=[TARGET, second])
        assert result["status"] == "staged"
        assert len(client.patches) == 2
        assert all(payload["labels"][LABEL_STAGE] == STAGE_DEBATE for _, payload in client.patches)

    async def test_all_targets_validated_before_any_write(self) -> None:
        client = _FakeServerClient(
            {
                TARGET: _snapshot(TARGET, parent=CHAIR),
                "conv_worker": _snapshot("conv_worker", labels={}, parent=CHAIR),
            }
        )
        result = await self._stage(client, targets=[TARGET, "conv_worker"])
        assert result["error"] == "council_stage_denied"
        assert client.patches == []


class TestStageAdvance:
    """The stage label is the council's memory of how far it got.

    A chair could previously declare any stage on its first call, so
    ``decision`` was reachable without a blind round or a debate. These
    pin the ordering gate, and every denial proves nothing was written.
    """

    async def _stage(
        self,
        client: _FakeServerClient,
        *,
        stage: str,
        targets: list[str],
    ) -> dict[str, Any]:
        raw = await _execute_council_stage(
            {"stage": stage, "target_session_ids": targets},
            agent_spec=_spec(),
            conversation_id=CHAIR,
            server_client=client,  # type: ignore[arg-type]
        )
        return json.loads(raw)

    def _council(self, *stages: str) -> tuple[_FakeServerClient, list[str]]:
        """A council of one seat per stage, all stamped by the chair."""
        snapshots: dict[str, dict[str, Any]] = {}
        seats: list[str] = []
        for index, stage in enumerate(stages):
            seat = f"conv_seat_{index}"
            seats.append(seat)
            snapshots[seat] = _snapshot(seat, _seat_labels(**{LABEL_STAGE: stage}))
        return _FakeServerClient(snapshots), seats

    async def test_a_chair_cannot_declare_a_decision_on_the_first_call(self) -> None:
        """The hole: blind straight to decision, no debate in between."""
        client, seats = self._council(STAGE_BLIND)
        result = await self._stage(client, stage=STAGE_DECISION, targets=seats)
        assert result["error"] == "council_stage_denied"
        assert "STAGE_SKIPPED" in result["reason_codes"]
        assert client.patches == []

    async def test_a_decision_waits_for_every_seat_to_leave_the_blind_round(self) -> None:
        """One seat still assessing is a decision taken without it."""
        client, seats = self._council(STAGE_DEBATE, STAGE_BLIND)
        result = await self._stage(client, stage=STAGE_DECISION, targets=[seats[0]])
        assert result["error"] == "council_stage_denied"
        assert "COUNCIL_STILL_BLIND" in result["reason_codes"]
        assert client.patches == []

    async def test_a_decision_lands_once_the_council_has_debated(self) -> None:
        client, seats = self._council(STAGE_DEBATE, STAGE_DEBATE)
        result = await self._stage(client, stage=STAGE_DECISION, targets=seats)
        assert result["status"] == "staged"
        assert len(client.patches) == 2
        assert all(
            payload["labels"][LABEL_STAGE] == STAGE_DECISION for _, payload in client.patches
        )

    async def test_a_recorded_decision_is_not_reopened(self) -> None:
        client, seats = self._council(STAGE_DECISION)
        result = await self._stage(client, stage=STAGE_DEBATE, targets=seats)
        assert result["error"] == "council_stage_denied"
        assert "STAGE_REOPENED" in result["reason_codes"]
        assert client.patches == []

    async def test_the_blind_round_still_opens_into_debate(self) -> None:
        """The ordinary move must stay ordinary, roster or not."""
        client, seats = self._council(STAGE_BLIND, STAGE_BLIND)
        result = await self._stage(client, stage=STAGE_DEBATE, targets=seats)
        assert result["status"] == "staged"
        assert len(client.patches) == 2

    async def test_an_expanded_council_may_re_run_the_blind_round(self) -> None:
        client, seats = self._council(STAGE_DEBATE)
        result = await self._stage(client, stage=STAGE_BLIND, targets=seats)
        assert result["status"] == "staged"

    async def test_a_decision_is_refused_when_the_roster_cannot_be_read(self) -> None:
        """Unproven is not the same as proven; it fails closed."""
        client, seats = self._council(STAGE_DEBATE)
        client.fail_child_sessions = True
        result = await self._stage(client, stage=STAGE_DECISION, targets=seats)
        assert result["error"] == "council_roster_unavailable"
        assert client.patches == []

    async def test_a_non_decision_move_does_not_need_the_roster(self) -> None:
        """Only the decision transition pays for the extra reads."""
        client, seats = self._council(STAGE_BLIND)
        client.fail_child_sessions = True
        result = await self._stage(client, stage=STAGE_DEBATE, targets=seats)
        assert result["status"] == "staged"

    async def test_a_seat_that_died_blind_does_not_hold_the_council_open(self) -> None:
        """A gate that can deadlock a council is a gate that gets turned off."""
        client, seats = self._council(STAGE_DEBATE, STAGE_BLIND)
        dead = seats[1]
        client.snapshots[dead]["labels"][CLOSED_LABEL_KEY] = CLOSED_LABEL_VALUE
        result = await self._stage(client, stage=STAGE_DECISION, targets=[seats[0]])
        assert result["status"] == "staged"
