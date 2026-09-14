"""Tests for the tool-result provenance recorder policy.

Two things are proved here, and only one of them is unit-level:

1. the callable's own behaviour — what it records, what it skips, and
   that it cannot break the turn it observes;
2. **reachability by the platform's own route** — a YAML-shaped
   :class:`FunctionPolicySpec` resolved through the production
   ``resolve_function_policy``, evaluated to a real
   :class:`~omnigent.policies.types.PolicyResult`, whose state updates
   are applied by the engine's own ``_apply_one``, after which the ledger
   verifies a genuine output as provenanced and a fabricated one as
   unprovenanced.

The second is the one that matters. A green unit test on a callable
proves only that the callable is green; this repository has been burned
before by mechanisms that existed and were never reachable, so the
recorder is exercised spec → resolve → verdict → applied state →
verdict, with no hand-built policy object anywhere in the chain.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from omnigent.policies import resolve_function_policy
from omnigent.policies.builtins import BUILTIN_POLICY_MODULES
from omnigent.policies.builtins.tool_provenance import (
    ERRORS_KEY,
    POLICY_REGISTRY,
    RECORDER_HANDLER,
    tool_result_provenance_recorder,
)
from omnigent.policies.registry import get_registry, load_registry
from omnigent.policies.types import EvaluationContext, PolicyResult
from omnigent.provenance.ledger import ATTESTATION_KEY, COUNT_KEY, RECORDS_KEY, read_ledger
from omnigent.provenance.verify import TranscriptItem, Verdict, verify_item
from omnigent.runtime.policies.engine import _apply_one
from omnigent.spec.parser import parse
from omnigent.spec.types import FunctionPolicySpec, FunctionRef, Phase, PolicyAction
from tests.policies.builtins.helpers import tool_call_event, tool_result_event


def _record_shell_result(
    output: str,
    session_state: dict[str, Any] | None = None,  # type: ignore[explicit-any]
    **kwargs: Any,  # type: ignore[explicit-any]
) -> dict[str, Any] | None:  # type: ignore[explicit-any]
    """
    Run the recorder over one shell result.

    :param output: The observed tool output.
    :param session_state: State delivered on the event.
    :param kwargs: Factory overrides.
    :returns: The policy response, or ``None`` on abstain.
    """
    recorder = tool_result_provenance_recorder(**kwargs)
    event = tool_result_event("sys_os_shell", output, session_state=session_state)
    return recorder(event)  # type: ignore[return-value]


# ── what the callable records ───────────────────────────────────────────────


def test_a_tool_result_is_recorded_and_always_allowed() -> None:
    """The recorder emits ledger updates and never withholds the result."""
    response = _record_shell_result("uid=0(root)")

    assert response is not None
    assert response["result"] == "ALLOW"
    assert [(u["key"], u["action"]) for u in response["state_updates"]] == [
        (ATTESTATION_KEY, "set"),
        (RECORDS_KEY, "append"),
        (COUNT_KEY, "increment"),
    ]


def test_the_recorded_entry_stores_a_digest_and_not_the_output() -> None:
    """No slice of the output text reaches the second store.

    Copying even a prefix would duplicate secrets into another column for
    no verification gain — the transcript already holds the text.
    """
    response = _record_shell_result("AWS_SECRET_ACCESS_KEY=hunter2")

    assert response is not None
    entry = response["state_updates"][1]["value"]
    assert isinstance(entry, dict)
    assert "hunter2" not in str(entry)
    assert len(entry["d"]) == 64


def test_the_harness_and_model_are_stamped_from_the_event_context() -> None:
    """Native-harness records say which harness observed them."""
    recorder = tool_result_provenance_recorder()
    event = tool_result_event("sys_os_shell", "out")
    event["context"] = {"actor": {}, "usage": {}, "harness": "codex-native", "model": "opus"}

    response = recorder(event)

    assert response is not None
    entry = response["state_updates"][1]["value"]
    assert isinstance(entry, dict)
    assert entry["h"] == "codex-native"
    assert entry["m"] == "opus"


def test_a_call_id_is_captured_when_the_event_carries_one() -> None:
    """Usually absent on this phase, but recorded when present."""
    recorder = tool_result_provenance_recorder()
    event = tool_result_event("sys_os_shell", "out")
    event["request_data"] = {"name": "sys_os_shell", "call_id": "call_abc"}

    response = recorder(event)

    assert response is not None
    entry = response["state_updates"][1]["value"]
    assert isinstance(entry, dict)
    assert entry["c"] == "call_abc"


def test_other_phases_are_abstained_on() -> None:
    """A recorder attached broadly must not react to tool calls."""
    recorder = tool_result_provenance_recorder()

    assert recorder(tool_call_event("sys_os_shell", {"command": "ls"})) is None


def test_a_result_payload_that_is_not_wrapped_is_still_recorded() -> None:
    """A shape change degrades to "recorded something", not to silence."""
    recorder = tool_result_provenance_recorder()
    event = tool_result_event("sys_os_shell", "ignored")
    event["data"] = "bare string, no result wrapper"

    response = recorder(event)

    assert response is not None
    assert len(response["state_updates"]) == 3


# ── scoping ─────────────────────────────────────────────────────────────────


def test_skip_tools_suppresses_a_record() -> None:
    """An explicitly excluded tool writes nothing."""
    assert _record_shell_result("out", skip_tools=["sys_os_shell"]) is None


def test_record_tools_limits_recording_to_the_named_tools() -> None:
    """An allowlist records only what it names."""
    assert _record_shell_result("out", record_tools=["fetch"]) is None
    assert _record_shell_result("out", record_tools=["sys_os_shell"]) is not None


def test_tool_matching_ignores_the_mcp_server_prefix() -> None:
    """``fetch`` matches ``mcp__web__fetch`` — as elsewhere in the builtins."""
    recorder = tool_result_provenance_recorder(record_tools=["fetch"])

    assert recorder(tool_result_event("mcp__web__fetch", "out")) is not None


def test_skip_tools_wins_over_record_tools() -> None:
    """Exclusion is applied first, so a tool in both is skipped."""
    response = _record_shell_result(
        "out",
        record_tools=["sys_os_shell"],
        skip_tools=["sys_os_shell"],
    )

    assert response is None


def test_an_unnamed_tool_is_recorded_by_default() -> None:
    """An execution nobody can name is the kind most worth accounting for."""
    recorder = tool_result_provenance_recorder()
    event = tool_result_event("sys_os_shell", "out")
    event["target"] = None

    assert recorder(event) is not None


def test_unnamed_recording_can_be_turned_off() -> None:
    """Operators who only want named tools can say so."""
    recorder = tool_result_provenance_recorder(record_unnamed=False)
    event = tool_result_event("sys_os_shell", "out")
    event["target"] = None

    assert recorder(event) is None


# ── robustness ──────────────────────────────────────────────────────────────


def test_a_recorder_failure_allows_the_turn_and_leaves_a_countable_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken recorder must never block a result that already executed.

    The engine converts a raised exception into a fail-closed DENY, which
    on this phase would withhold output whose side effect is already
    incurred. The failure is absorbed — but counted, so the ledger's own
    consistency check can see that recording stopped.
    """

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("ledger unavailable")

    monkeypatch.setattr(
        "omnigent.policies.builtins.tool_provenance.state_updates_for_record",
        _boom,
    )

    response = _record_shell_result("out")

    assert response is not None
    assert response["result"] == "ALLOW"
    assert response["state_updates"] == [{"key": ERRORS_KEY, "action": "increment", "value": 1}]


def test_a_recorder_outage_makes_later_misses_undecidable_not_fabricated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End to end: the failure counter has to reach the verdict.

    Writing the counter and never reading it would be worse than not
    writing it — the recorder's own outage would surface as findings
    against outputs that really ran.
    """
    policy = resolve_function_policy(_resolved_recorder_spec())
    state: dict[str, Any] = {}  # type: ignore[explicit-any]

    def _evaluate(output: str) -> None:
        result = asyncio.run(
            policy.evaluate(
                EvaluationContext(
                    phase=Phase.TOOL_RESULT,
                    content={"result": output},
                    tool_name="sys_os_shell",
                    session_state=state,
                ),
                {},
            ),
        )
        for update in result.state_updates or []:
            _apply_one(state, update)

    _evaluate("recorded fine")

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("ledger unavailable")

    monkeypatch.setattr(
        "omnigent.policies.builtins.tool_provenance.state_updates_for_record",
        _boom,
    )
    _evaluate("ran while the recorder was down")

    ledger = read_ledger(state)
    assert ledger.errors == 1
    assert ledger.has_gaps

    missed = verify_item(
        TranscriptItem(
            item_id="fco_2", call_id="call_2", output="ran while the recorder was down"
        ),
        ledger,
    )
    recorded = verify_item(
        TranscriptItem(item_id="fco_1", call_id="call_1", output="recorded fine"),
        ledger,
    )

    assert missed.verdict is Verdict.UNDECIDABLE_RECORDER_ERRORS
    assert recorded.verdict is Verdict.PROVENANCED


def test_a_zero_cap_is_refused_at_construction() -> None:
    """A recorder that records nothing must not claim to be live."""
    with pytest.raises(ValueError, match="max_records must be >= 1"):
        tool_result_provenance_recorder(max_records=0)


# ── registry wiring ─────────────────────────────────────────────────────────


def test_the_module_is_listed_for_startup_discovery() -> None:
    """Without this line the registry never sees the policy."""
    assert "omnigent.policies.builtins.tool_provenance" in BUILTIN_POLICY_MODULES


def test_the_platform_discovers_the_recorder_in_its_own_registry() -> None:
    """The server's ``GET /v1/policy-registry`` route sees it.

    Exercised through ``load_registry`` — the same discovery the server
    runs at startup — rather than by reading ``POLICY_REGISTRY`` directly.
    """
    load_registry()
    entries = {entry.handler: entry for entry in get_registry()}

    assert RECORDER_HANDLER in entries
    assert entries[RECORDER_HANDLER].kind == "factory"
    assert entries[RECORDER_HANDLER].description


def test_the_declared_schema_covers_every_factory_parameter() -> None:
    """A parameter absent from the schema cannot be set from YAML."""
    schema = POLICY_REGISTRY[0]["params_schema"]

    assert set(schema["properties"]) == {
        "max_records",
        "record_tools",
        "skip_tools",
        "record_unnamed",
    }


# ── reachability: spec → resolve → verdict → applied state → verdict ────────


def _resolved_recorder_spec() -> FunctionPolicySpec:
    """
    Build the spec a YAML ``guardrails.policies`` block parses to.

    ``on`` is ``None`` on purpose, and that is not a shortcut: the parser
    ignores ``on:`` for ``type: function`` policies and stores ``None``
    (``_parse_policy_base_fields``), so the engine offers the callable
    every phase. Pinning a phase list here would make the test easier
    than production — the exact way a green unit test stops meaning
    anything. ``test_a_parsed_yaml_bundle_drives_the_recorder`` proves the
    shape against the real parser.

    :returns: The function-policy spec for the recorder.
    """
    return FunctionPolicySpec(
        name="tool_provenance",
        on=None,
        function=FunctionRef(path=RECORDER_HANDLER, arguments={"max_records": 50}),
    )


def _evaluate_through_the_platform(
    output: str,
    session_state: dict[str, Any],  # type: ignore[explicit-any]
) -> PolicyResult:
    """
    Resolve the spec the production way and evaluate one result.

    :param output: The observed tool output.
    :param session_state: State the engine would have injected.
    :returns: The policy result, state updates included.
    """
    policy = resolve_function_policy(_resolved_recorder_spec())
    ctx = EvaluationContext(
        phase=Phase.TOOL_RESULT,
        content={"result": output},
        tool_name="sys_os_shell",
        session_state=session_state,
    )
    return asyncio.run(policy.evaluate(ctx, {}))


def test_a_declared_spec_resolves_and_produces_ledger_updates() -> None:
    """The declared route reaches the recorder and yields real updates."""
    result = _evaluate_through_the_platform("uid=0(root)", {})

    assert result.action is PolicyAction.ALLOW
    assert result.state_updates is not None
    assert [update.key for update in result.state_updates] == [
        ATTESTATION_KEY,
        RECORDS_KEY,
        COUNT_KEY,
    ]


def test_the_engine_applies_the_updates_into_a_verifiable_ledger() -> None:
    """End to end: a genuine output verifies, a fabricated one does not.

    Nothing in this test constructs a ledger by hand. The state is built
    only by feeding the resolved policy's updates through the engine's own
    ``_apply_one``, which is the code path a live turn uses.
    """
    state: dict[str, Any] = {}  # type: ignore[explicit-any]
    for output in ("uid=0(root) gid=0(root)", "total 0\ndrwxr-xr-x 2 user user"):
        result = _evaluate_through_the_platform(output, state)
        assert result.state_updates is not None
        for update in result.state_updates:
            _apply_one(state, update)

    ledger = read_ledger(state)
    assert ledger.attested
    assert ledger.consistent
    assert ledger.count == 2

    genuine = verify_item(
        TranscriptItem(item_id="fco_1", call_id="call_1", output="uid=0(root) gid=0(root)"),
        ledger,
    )
    fabricated = verify_item(
        TranscriptItem(
            item_id="fco_2",
            call_id="call_2",
            output="dig +short internal.corp\n10.0.0.7",
            # Same tool the ledger recorded under: without that, the
            # verdict would (correctly) be "this path is not observed"
            # rather than a finding.
            tool="sys_os_shell",
        ),
        ledger,
    )

    assert genuine.verdict is Verdict.PROVENANCED
    assert fabricated.verdict is Verdict.UNPROVENANCED


_BUNDLE = """\
spec_version: 1
name: prov-probe
description: probe bundle declaring the provenance recorder
prompt: |
  probe
guardrails:
  policies:
    tool_provenance:
      type: function
      function:
        path: {handler}
        arguments:
          max_records: 50
"""


def test_a_parsed_yaml_bundle_drives_the_recorder(tmp_path: Path) -> None:
    """The declaration a user actually writes reaches the recorder.

    Everything upstream of ``resolve_function_policy`` is exercised here:
    the file on disk, ``omnigent.spec.parser.parse``, and the
    ``guardrails.policies`` mapping. This is the test that caught the
    real shape — the parser drops ``on:`` for function policies — which a
    hand-built spec had hidden.
    """
    (tmp_path / "config.yaml").write_text(
        _BUNDLE.format(handler=RECORDER_HANDLER),
        encoding="utf-8",
    )

    spec = parse(tmp_path)
    (parsed,) = spec.guardrails.policies

    assert isinstance(parsed, FunctionPolicySpec)
    assert parsed.on is None
    assert parsed.function is not None
    assert parsed.function.arguments == {"max_records": 50}

    policy = resolve_function_policy(parsed)
    state: dict[str, Any] = {}  # type: ignore[explicit-any]
    result = asyncio.run(
        policy.evaluate(
            EvaluationContext(
                phase=Phase.TOOL_RESULT,
                content={"result": "uid=0(root)"},
                tool_name="sys_os_shell",
                session_state=state,
            ),
            {},
        ),
    )
    assert result.state_updates is not None
    for update in result.state_updates:
        _apply_one(state, update)

    ledger = read_ledger(state)
    assert ledger.attested
    assert ledger.attestation is not None
    assert ledger.attestation["max_records"] == 50
    assert (
        verify_item(
            TranscriptItem(item_id="fco_1", call_id="call_1", output="uid=0(root)"),
            ledger,
        ).verdict
        is Verdict.PROVENANCED
    )


@pytest.mark.parametrize(
    ("phase", "content"),
    [
        (Phase.REQUEST, "a user prompt"),
        (Phase.RESPONSE, "an assistant reply"),
        (Phase.TOOL_CALL, {"name": "sys_os_shell", "arguments": {"command": "ls"}}),
        (Phase.LLM_REQUEST, {"model": "claude-opus-5"}),
        (Phase.LLM_RESPONSE, {"output": []}),
    ],
)
def test_every_other_phase_is_abstained_on(phase: Phase, content: object) -> None:
    """Abstaining is load-bearing, because the engine offers all phases.

    With ``on=None`` the recorder is dispatched on every enforcement
    point. A policy that answered anything but abstain here would be
    writing junk records — or, worse, returning a verdict on a phase it
    knows nothing about.
    """
    policy = resolve_function_policy(_resolved_recorder_spec())
    state: dict[str, Any] = {}  # type: ignore[explicit-any]

    result = asyncio.run(
        policy.evaluate(
            EvaluationContext(phase=phase, content=content, session_state=state),
            {},
        ),
    )

    assert result.action is PolicyAction.ALLOW
    assert result.state_updates is None


def test_the_attestation_records_which_recorder_and_cap_were_live() -> None:
    """A reviewer can read the recorder's identity out of the ledger."""
    state: dict[str, Any] = {}  # type: ignore[explicit-any]
    result = _evaluate_through_the_platform("out", state)
    assert result.state_updates is not None
    for update in result.state_updates:
        _apply_one(state, update)

    attestation = read_ledger(state).attestation

    assert attestation is not None
    assert attestation["recorder"] == RECORDER_HANDLER
    assert attestation["max_records"] == 50
