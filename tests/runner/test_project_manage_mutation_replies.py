"""``project_manage`` mutations reply with their own change, not the portfolio.

Measured in the live store on 2026-09-15: ``propose``/``discuss``/``decide``/
``release``/``abandon``/``remember`` echoed the entire governance state back
into the caller's context — p90 35 KB, max 137 KB per call — while ``read``
had been bounded since ``b7342a518``. A council member submitting a 6000-
character proposal received every other proposal, the whole discussion, the
passport and every reservation in return, and paid for them on every later
turn. The reply now carries the bounded overview plus the fields this action
changed; the sections stay one ``read`` away.
"""

from __future__ import annotations

import json

import httpx
import pytest

from omnigent.runner.project_governance import execute_manage


def _state(**overrides):
    state = {
        "root_session_id": "root",
        "revision": 7,
        "phase": "debate",
        "server_time": 1789480000.0,
        "timing": {"started_at": 1789470000.0},
        "limits": {"max_active": 2, "max_dispatches": 20, "hidden_internal": 1},
        "passport": {"goal": "g" * 3000, "outcome": "o" * 2000, "scope_in": "src"},
        "members": [
            {
                "id": "product",
                "role": "product",
                "route": "claude",
                "provider_family": "anthropic",
                "harness": "claude-sdk",
                "supervisor_id": None,
                "scope": ".",
                "charter": "c" * 4000,
                "memory": ["m1", "m2"],
                "session_id": "member",
            },
            {
                "id": "backend",
                "role": "worker",
                "route": "codex",
                "provider_family": "openai",
                "harness": "codex",
                "supervisor_id": "product",
                "scope": "src",
                "charter": "d" * 4000,
                "memory": [],
                "session_id": None,
            },
        ],
        "proposals": {"product": "p" * 6000, "technical": "t" * 6000, "delivery": "d" * 6000},
        "discussion": [
            {
                "id": "discussion-product",
                "member_id": "product",
                "text": "x" * 5000,
                "objection": True,
            }
        ],
        "decision": None,
        "reservations": {
            "res-1": {
                "member_id": "backend",
                "actor_session_id": "root",
                "status": "released",
                "session_id": "child",
                "bound_after_item_id": "item-9",
                "release_outcome": "abandoned",
                "release_reason": "runner lost",
            }
        },
        "member_runtime": {},
    }
    state.update(overrides)
    return state


async def _manage(action, payload, state):
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=state)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        raw = await execute_manage(
            {"action": action, "payload": payload, "expected_revision": 6},
            server_client=client,
            conversation_id="member",
        )
    return json.loads(raw), raw, seen


@pytest.mark.parametrize(
    "action,payload",
    [
        ("propose", {"text": "plan"}),
        ("discuss", {"text": "objection", "objection": True}),
        ("decide", {"summary": "s", "resolutions": {}}),
        ("remember", {"text": "lesson"}),
        ("release", {"reservation_id": "res-1"}),
        ("abandon", {"reservation_id": "res-1", "reason": "runner lost"}),
    ],
)
async def test_mutation_reply_is_bounded_and_never_the_full_state(action, payload):
    reply, raw, seen = await _manage(action, payload, _state())
    assert seen[0]["action"] == action and seen[0]["expected_revision"] == 6
    assert reply["action"] == action
    assert reply["applied"] is True
    assert reply["revision"] == 7 and reply["phase"] == "debate"
    assert reply["counts"] == {"members": 2, "proposals": 3, "discussion": 1, "reservations": 1}
    assert reply["actor"] == {"id": "product", "role": "product"}
    # The portfolio stays behind ``read``: no proposal text, charter or passport body.
    assert "p" * 100 not in raw and "c" * 100 not in raw and "g" * 100 not in raw
    assert "proposals" not in reply and "members" not in reply and "passport" not in reply
    assert len(raw) < 2500, len(raw)


async def test_propose_reports_the_recorded_proposal():
    reply, _, _ = await _manage("propose", {"text": "plan"}, _state())
    assert reply["proposal"] == {"member_id": "product", "chars": 6000}


async def test_discuss_reports_the_recorded_entry():
    reply, _, _ = await _manage("discuss", {"text": "x", "objection": True}, _state())
    assert reply["discussion_entry"] == {
        "id": "discussion-product",
        "member_id": "product",
        "objection": True,
        "chars": 5000,
    }


async def test_decide_reports_the_bounded_decision():
    decision = {"summary": "s" * 7000, "resolutions": {"discussion-product": "r" * 100}}
    reply, _, _ = await _manage(
        "decide", {"summary": "s", "resolutions": {}}, _state(decision=decision, phase="ready")
    )
    assert reply["phase"] == "ready"
    assert reply["decision"]["resolution_ids"] == ["discussion-product"]
    assert len(reply["decision"]["summary"]) < 7000
    assert reply["truncated"] == {"decision.summary": 7000}


async def test_remember_reports_the_memory_count():
    reply, _, _ = await _manage("remember", {"text": "lesson"}, _state())
    assert reply["memory_count"] == 2


@pytest.mark.parametrize("action", ["release", "abandon"])
async def test_release_reports_the_reservation_it_changed(action):
    reply, _, _ = await _manage(action, {"reservation_id": "res-1", "reason": "r"}, _state())
    assert reply["reservation"] == {
        "reservation_id": "res-1",
        "member_id": "backend",
        "actor_session_id": "root",
        "status": "released",
        "session_id": "child",
        "bound_after_item_id": "item-9",
        "release_outcome": "abandoned",
        "release_reason": "runner lost",
    }


async def test_start_reports_the_roster_without_charters():
    reply, raw, _ = await _manage("start", {"passport": {}, "members": []}, _state(phase="blind"))
    assert reply["action"] == "start"
    assert [m["id"] for m in reply["members"]] == ["product", "backend"]
    assert reply["members"][1] == {
        "id": "backend",
        "role": "worker",
        "route": "codex",
        "provider_family": "openai",
        "harness": "codex",
        "supervisor_id": "product",
        "scope": "src",
        "session_id": None,
    }
    assert reply["passport_fields"]["goal"] == {"chars": 3000, "type": "str"}
    assert "c" * 100 not in raw and "g" * 100 not in raw


async def test_minimal_server_body_still_yields_the_revision():
    """A store that returns only ``{"revision": n}`` (older servers, tests)
    must not break the reply; the revision is what the next call needs."""
    reply, _, _ = await _manage("propose", {"text": "plan"}, {"revision": 2})
    assert reply["revision"] == 2 and reply["applied"] is True
