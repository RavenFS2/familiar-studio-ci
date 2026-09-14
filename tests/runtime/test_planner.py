"""Tests for the runtime planner hook (omnigent/runtime/planner.py).

The unit scope is the helpers and the safety contract of ``plan_for_turn``:
it must return a plan on success and ``None`` on every operational failure
(empty input, client error, empty response, timeout) so the turn proceeds
unplanned. The real wire (Response text extraction, model routing) is covered
by the live proof, not here.
"""

from __future__ import annotations

import asyncio

import pytest

from omnigent.runtime import planner as planner_mod
from omnigent.runtime.planner import (
    compose_plan_instruction,
    extract_user_text,
    plan_for_turn,
)
from omnigent.spec.planner import PlannerSpec


class TestExtractUserText:
    def test_flat_block_list(self) -> None:
        # The real scheduled/single-message shape: content IS the block list.
        content = [{"type": "input_text", "text": "flat hi"}]
        assert extract_user_text(content) == "flat hi"

    def test_flat_skips_output_text(self) -> None:
        content = [
            {"type": "output_text", "text": "assistant"},
            {"type": "input_text", "text": "user"},
        ]
        assert extract_user_text(content) == "user"

    def test_input_text_block(self) -> None:
        content = [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]}
        ]
        assert extract_user_text(content) == "hi"

    def test_text_key_variant(self) -> None:
        content = [{"role": "user", "content": [{"text": "hello"}]}]
        assert extract_user_text(content) == "hello"

    def test_skips_assistant_role(self) -> None:
        content = [
            {"role": "assistant", "content": [{"type": "output_text", "text": "nope"}]},
            {"role": "user", "content": [{"type": "input_text", "text": "yes"}]},
        ]
        assert extract_user_text(content) == "yes"

    def test_joins_multiple(self) -> None:
        content = [
            {"role": "user", "content": [{"text": "a"}, {"text": "b"}]},
        ]
        assert extract_user_text(content) == "a\n\nb"

    def test_non_list_returns_empty(self) -> None:
        assert extract_user_text(None) == ""
        assert extract_user_text("x") == ""
        assert extract_user_text({}) == ""

    def test_empty_returns_empty(self) -> None:
        assert extract_user_text([]) == ""
        assert extract_user_text([{"role": "user", "content": []}]) == ""


class TestComposePlanInstruction:
    def test_appends_to_existing(self) -> None:
        out = compose_plan_instruction("do X", "step 1")
        assert out.startswith("do X")
        assert "step 1" in out
        assert "Plan for this turn" in out

    def test_none_base(self) -> None:
        out = compose_plan_instruction(None, "step 1")
        assert "step 1" in out
        assert out.startswith("## Plan")

    def test_empty_base(self) -> None:
        out = compose_plan_instruction("   ", "step 1")
        assert out.startswith("## Plan")


class TestTrustedProviderConfiguration:
    def test_runtime_has_no_bundle_secret_resolution_helper(self) -> None:
        assert not hasattr(planner_mod, "_build_connection_params")


class _FakeResponses:
    def __init__(self, behavior) -> None:  # type: ignore[no-untyped-def]
        self._behavior = behavior
        self.calls = 0

    async def create(self, **kwargs):  # type: ignore[no-untyped-def]
        self.calls += 1
        return await self._behavior(kwargs)


class _FakeClient:
    def __init__(self, behavior) -> None:  # type: ignore[no-untyped-def]
        self.responses = _FakeResponses(behavior)


def _install_client(monkeypatch: pytest.MonkeyPatch, behavior, extract_ret: str):  # type: ignore[no-untyped-def]
    client = _FakeClient(behavior)
    monkeypatch.setattr("omnigent.llms.Client", lambda: client)
    monkeypatch.setattr("omnigent.llms.summarize.extract_summary_text", lambda resp: extract_ret)
    return client


class TestPlanForTurn:
    async def test_success_returns_plan(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def ok(_kwargs):  # type: ignore[no-untyped-def]
            return object()

        _install_client(monkeypatch, ok, "THE PLAN")
        out = await plan_for_turn(PlannerSpec(model="a/b"), "do a thing", None)
        assert out == "THE PLAN"

    async def test_empty_user_text_skips_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def ok(_kwargs):  # type: ignore[no-untyped-def]
            return object()

        client = _install_client(monkeypatch, ok, "PLAN")
        out = await plan_for_turn(PlannerSpec(model="a/b"), "   ", None)
        assert out is None
        assert client.responses.calls == 0

    async def test_client_error_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def boom(_kwargs):  # type: ignore[no-untyped-def]
            raise RuntimeError("upstream 500")

        _install_client(monkeypatch, boom, "unused")
        out = await plan_for_turn(PlannerSpec(model="a/b"), "hi", None)
        assert out is None

    async def test_empty_response_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def ok(_kwargs):  # type: ignore[no-untyped-def]
            return object()

        _install_client(monkeypatch, ok, "   ")
        out = await plan_for_turn(PlannerSpec(model="a/b"), "hi", None)
        assert out is None

    async def test_timeout_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def slow(_kwargs):  # type: ignore[no-untyped-def]
            await asyncio.sleep(1.0)
            return object()

        _install_client(monkeypatch, slow, "late")
        out = await plan_for_turn(PlannerSpec(model="a/b"), "hi", None, timeout_s=0.05)
        assert out is None

    async def test_authored_context_passed_in_instructions(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: dict[str, object] = {}

        async def capture(kwargs):  # type: ignore[no-untyped-def]
            seen.update(kwargs)
            return object()

        _install_client(monkeypatch, capture, "PLAN")
        await plan_for_turn(PlannerSpec(model="a/b"), "hi", "AUTHORED PROMPT")
        assert "AUTHORED PROMPT" in str(seen.get("instructions"))
        assert seen.get("model") == "a/b"
