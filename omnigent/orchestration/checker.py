"""
``python -m omnigent.orchestration.checker`` — deterministic council
receipt checker.

A live chair coordinator (or any agent, or a human) feeds one JSON
document to this entry point and receives a machine-readable decision
from the pure evaluators in this package. This is how the startup
protocol is enforced *today*, without any server or runner change: a
stage artifact that does not pass the checker cannot be used as the
evidence for the next protocol transition.

Standard library only. No network, no imports outside this package,
no environment reads; the same input always produces the same output.

Usage::

    python -m omnigent.orchestration.checker --kind <kind> [--file PATH]

``<kind>`` is one of:

- ``fingerprint`` — payload is a :class:`TaskFingerprint` object;
- ``council_debate`` — payload has ``composition``, ``proposals``,
  ``rebuttals``, ``decision``, plus optional ``required_leads`` /
  ``required_architects`` copied from the fingerprint report's
  ``governance_core``. Absent minima mean the composition floor of
  ``1`` — this per-stage kind trusts what the chair supplies, so it
  cannot catch an under-sized council on its own; ``startup_chain``
  below derives the minima itself and is the authoritative join gate;
- ``team_blueprint`` — payload is a :class:`TeamBlueprint` object;
- ``protocol_transition`` — payload has ``protocol``, ``to_state``,
  ``user_gate``, ``evidence``;
- ``startup_chain`` — one complete startup in one document:
  ``fingerprint``, ``composition``, ``proposals``, ``rebuttals``,
  ``decision``, ``blueprint``. Every inter-stage join (tier → council
  minima/maxima, blueprint tier) is derived and enforced by code, so
  the chair cannot under-size a council by omitting fields. Prefer
  this as the final pre-preview gate;
- ``self_improvement`` — payload has ``base`` and ``candidate``
  authority objects plus the proposal's own gates (``evidence``,
  ``rejected_fingerprints``, ``user_gate``, ``activated``,
  ``max_edits``, the ``editable_surfaces`` / ``protected_surfaces``
  split and the ``allow_*`` authorizations). Audits one proposed
  self-modification of an agent before a human is shown it for
  activation. The report also carries the candidate ``fingerprint``,
  which is what a rejected-candidate ledger keys on.
- ``productivity_run`` — payload is one exported productivity run. The report
  contains its eligibility and accepted-path duration, but no raw evidence;
- ``productivity_shadow`` — payload has ``base`` and ``candidate`` policy
  projections plus a bounded observed bottleneck and applicability envelope.
  The report audits one shadow candidate but cannot activate it.

The payload is read from ``--file`` when given, otherwise from stdin.
Output is one JSON object with at least ``outcome`` and
``reason_codes``. Exit codes:

- ``0`` — the decision is clean (``VALID`` / ``ADVANCED``);
- ``1`` — the decision failed (``INVALID``);
- ``2`` — the input could not be evaluated at all (bad JSON, unknown
  kind, missing fields);
- ``3`` — the decision is ``DEGRADED`` (valid except provider
  diversity was unavailable); visible on purpose, never silently
  treated as clean.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from typing import Any

from omnigent.orchestration.council import (
    CouncilComposition,
    CouncilDecisionRecord,
    CouncilProposal,
    CouncilRebuttal,
    CouncilSeat,
    DissentRecord,
    evaluate_council_debate,
)
from omnigent.orchestration.productivity_objective import ELIGIBLE, evaluate_run
from omnigent.orchestration.productivity_shadow import (
    VALID_SHADOW,
    Bottleneck,
    evaluate_shadow_candidate,
)
from omnigent.orchestration.self_improvement_audit import (
    AgentAuthority,
    EvidenceRef,
    PolicyGate,
    SandboxProfile,
    SelfImprovementCandidate,
    audit_self_improvement,
)
from omnigent.orchestration.startup_chain import evaluate_startup_chain
from omnigent.orchestration.startup_protocol import (
    ADVANCED,
    StartupProtocolRecord,
    TransitionRecord,
    advance,
)
from omnigent.orchestration.task_fingerprint import (
    TaskFingerprint,
    derive_orchestration_tier,
)
from omnigent.orchestration.team_blueprint import (
    ReviewBinding,
    RosterSeat,
    TeamBlueprint,
    validate_team_blueprint,
)

EXIT_VALID = 0
EXIT_INVALID = 1
EXIT_MALFORMED = 2
EXIT_DEGRADED = 3

_CLEAN_OUTCOMES = frozenset({"VALID", ADVANCED, ELIGIBLE, VALID_SHADOW})

KIND_FINGERPRINT = "fingerprint"
KIND_COUNCIL_DEBATE = "council_debate"
KIND_TEAM_BLUEPRINT = "team_blueprint"
KIND_PROTOCOL_TRANSITION = "protocol_transition"
KIND_STARTUP_CHAIN = "startup_chain"
KIND_SELF_IMPROVEMENT = "self_improvement"
KIND_PRODUCTIVITY_RUN = "productivity_run"
KIND_PRODUCTIVITY_SHADOW = "productivity_shadow"

_KNOWN_KINDS = (
    KIND_FINGERPRINT,
    KIND_COUNCIL_DEBATE,
    KIND_TEAM_BLUEPRINT,
    KIND_PROTOCOL_TRANSITION,
    KIND_STARTUP_CHAIN,
    KIND_SELF_IMPROVEMENT,
    KIND_PRODUCTIVITY_RUN,
    KIND_PRODUCTIVITY_SHADOW,
)


class _PayloadError(ValueError):
    """The payload shape does not match the requested kind."""


def _require(payload: Mapping[str, Any], field: str) -> Any:
    if field not in payload:
        raise _PayloadError(f"missing field: {field}")
    return payload[field]


def _string(payload: Mapping[str, Any], field: str) -> str:
    value = _require(payload, field)
    if not isinstance(value, str):
        raise _PayloadError(f"field is not a string: {field}")
    return value


def _boolean(payload: Mapping[str, Any], field: str) -> bool:
    value = _require(payload, field)
    if not isinstance(value, bool):
        raise _PayloadError(f"field is not a boolean: {field}")
    return value


def _integer(payload: Mapping[str, Any], field: str) -> int:
    value = _require(payload, field)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _PayloadError(f"field is not an integer: {field}")
    return value


def _number(payload: Mapping[str, Any], field: str) -> float:
    value = _require(payload, field)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _PayloadError(f"field is not a number: {field}")
    try:
        return float(value)
    except OverflowError as error:
        raise _PayloadError(f"field is outside numeric range: {field}") from error


def _string_tuple(payload: Mapping[str, Any], field: str) -> tuple[str, ...]:
    value = _require(payload, field)
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise _PayloadError(f"field is not a list of strings: {field}")
    return tuple(value)


def _object_list(payload: Mapping[str, Any], field: str) -> list[Mapping[str, Any]]:
    value = _require(payload, field)
    if not isinstance(value, list) or any(not isinstance(item, Mapping) for item in value):
        raise _PayloadError(f"field is not a list of objects: {field}")
    return value


def _object(payload: Mapping[str, Any], field: str) -> Mapping[str, Any]:
    value = _require(payload, field)
    if not isinstance(value, Mapping):
        raise _PayloadError(f"field is not an object: {field}")
    return value


# ── Per-kind evaluation ──────────────────────────────────────────


def _parse_fingerprint(payload: Mapping[str, Any]) -> TaskFingerprint:
    return TaskFingerprint(
        intent=_string(payload, "intent"),
        complexity=_string(payload, "complexity"),
        risk=_string(payload, "risk"),
        novelty=_string(payload, "novelty"),
        requires_mutation=_boolean(payload, "requires_mutation"),
        external_effects=_boolean(payload, "external_effects"),
        parallelizable=_boolean(payload, "parallelizable"),
        expected_artifacts=_string_tuple(payload, "expected_artifacts"),
    )


def _check_fingerprint(payload: Mapping[str, Any]) -> dict[str, Any]:
    fingerprint = _parse_fingerprint(payload)
    decision = derive_orchestration_tier(fingerprint)
    core = decision.governance_core
    return {
        "outcome": decision.outcome,
        "reason_codes": list(decision.reason_codes),
        "tier": decision.tier,
        "governance_core": None
        if core is None
        else {
            "leads": core.leads,
            "architects": core.architects,
            "max_leads": core.max_leads,
            "max_architects": core.max_architects,
        },
    }


def _parse_seat(payload: Mapping[str, Any]) -> CouncilSeat:
    return CouncilSeat(
        seat_id=_string(payload, "seat_id"),
        role=_string(payload, "role"),
        provider_family=_string(payload, "provider_family"),
        agent_identity=_string(payload, "agent_identity"),
    )


def _parse_debate_parts(
    payload: Mapping[str, Any],
) -> tuple[
    CouncilComposition,
    tuple[CouncilProposal, ...],
    tuple[CouncilRebuttal, ...],
    CouncilDecisionRecord,
]:
    composition_payload = _object(payload, "composition")
    composition = CouncilComposition(
        seats=tuple(_parse_seat(seat) for seat in _object_list(composition_payload, "seats")),
        chair_seat_id=_string(composition_payload, "chair_seat_id"),
        available_strong_families=_string_tuple(composition_payload, "available_strong_families"),
    )
    proposals = tuple(
        CouncilProposal(
            proposal_id=_string(item, "proposal_id"),
            seat_id=_string(item, "seat_id"),
            round_index=_integer(item, "round_index"),
            content_digest=_string(item, "content_digest"),
            declared_inputs=_string_tuple(item, "declared_inputs"),
        )
        for item in _object_list(payload, "proposals")
    )
    rebuttals = tuple(
        CouncilRebuttal(
            rebuttal_id=_string(item, "rebuttal_id"),
            seat_id=_string(item, "seat_id"),
            round_index=_integer(item, "round_index"),
            references=_string_tuple(item, "references"),
            stance=_string(item, "stance"),
            content_digest=_string(item, "content_digest"),
        )
        for item in _object_list(payload, "rebuttals")
    )
    decision_payload = _object(payload, "decision")
    record = CouncilDecisionRecord(
        decision_id=_string(decision_payload, "decision_id"),
        chair_seat_id=_string(decision_payload, "chair_seat_id"),
        adopted_proposal_ids=_string_tuple(decision_payload, "adopted_proposal_ids"),
        rationale_digest=_string(decision_payload, "rationale_digest"),
        dissents=tuple(
            DissentRecord(
                seat_id=_string(item, "seat_id"),
                summary_digest=_string(item, "summary_digest"),
            )
            for item in _object_list(decision_payload, "dissents")
        ),
        escalate_to_user=_boolean(decision_payload, "escalate_to_user"),
        expansion_requested=_boolean(decision_payload, "expansion_requested"),
    )
    return composition, proposals, rebuttals, record


def _check_council_debate(payload: Mapping[str, Any]) -> dict[str, Any]:
    composition, proposals, rebuttals, record = _parse_debate_parts(payload)
    outcome = evaluate_council_debate(
        composition,
        proposals,
        rebuttals,
        record,
        required_leads=_optional_minimum(payload, "required_leads"),
        required_architects=_optional_minimum(payload, "required_architects"),
    )
    return {
        "outcome": outcome.outcome,
        "reason_codes": list(outcome.reason_codes),
    }


def _optional_minimum(payload: Mapping[str, Any], field: str) -> int:
    """Optional seat minimum: pass the fingerprint's governance core here.

    Absent means ``1`` (the composition floor). When present it must be
    a non-negative integer — the chair copies it from the fingerprint
    report, so a malformed value is a malformed payload, not a default.
    """
    if field not in payload:
        return 1
    value = _integer(payload, field)
    if value < 0:
        raise _PayloadError(f"field is negative: {field}")
    return value


def _parse_blueprint(payload: Mapping[str, Any]) -> TeamBlueprint:
    parent_raw = _require(payload, "parent_version")
    if parent_raw is not None and (
        isinstance(parent_raw, bool) or not isinstance(parent_raw, int)
    ):
        raise _PayloadError("field is not an integer or null: parent_version")
    return TeamBlueprint(
        blueprint_id=_string(payload, "blueprint_id"),
        version=_integer(payload, "version"),
        parent_version=parent_raw,
        tier=_string(payload, "tier"),
        roster=tuple(
            RosterSeat(
                agent_name=_string(item, "agent_name"),
                role_key=_string(item, "role_key"),
                provider_family=_string(item, "provider_family"),
                mutation_class=_string(item, "mutation_class"),
                scope=_string(item, "scope"),
                effort=_string(item, "effort"),
                reason=_string(item, "reason"),
                evaluative=_boolean(item, "evaluative"),
            )
            for item in _object_list(payload, "roster")
        ),
        review_bindings=tuple(
            ReviewBinding(
                producer_agent_name=_string(item, "producer_agent_name"),
                reviewer_agent_name=_string(item, "reviewer_agent_name"),
            )
            for item in _object_list(payload, "review_bindings")
        ),
    )


def _check_team_blueprint(payload: Mapping[str, Any]) -> dict[str, Any]:
    decision = validate_team_blueprint(_parse_blueprint(payload))
    return {
        "outcome": decision.outcome,
        "reason_codes": list(decision.reason_codes),
    }


def _check_startup_chain(payload: Mapping[str, Any]) -> dict[str, Any]:
    fingerprint = _parse_fingerprint(_object(payload, "fingerprint"))
    composition, proposals, rebuttals, record = _parse_debate_parts(payload)
    blueprint = _parse_blueprint(_object(payload, "blueprint"))
    chain = evaluate_startup_chain(
        fingerprint, composition, proposals, rebuttals, record, blueprint
    )
    return {
        "outcome": chain.outcome,
        "reason_codes": list(chain.reason_codes),
        "tier": chain.tier,
        "fingerprint_reason_codes": list(chain.fingerprint_reason_codes),
        "debate_reason_codes": list(chain.debate_reason_codes),
        "blueprint_reason_codes": list(chain.blueprint_reason_codes),
    }


def _check_protocol_transition(payload: Mapping[str, Any]) -> dict[str, Any]:
    protocol_payload = _object(payload, "protocol")
    record = StartupProtocolRecord(
        protocol_id=_string(protocol_payload, "protocol_id"),
        state=_string(protocol_payload, "state"),
        history=tuple(
            TransitionRecord(
                from_state=_string(item, "from_state"),
                to_state=_string(item, "to_state"),
                user_gate=_boolean(item, "user_gate"),
                evidence=_string(item, "evidence"),
            )
            for item in _object_list(protocol_payload, "history")
        ),
    )
    decision = advance(
        record,
        _string(payload, "to_state"),
        user_gate=_boolean(payload, "user_gate"),
        evidence=_string(payload, "evidence"),
    )
    return {
        "outcome": decision.outcome,
        "reason_codes": list(decision.reason_codes),
        "state": None if decision.record is None else decision.record.state,
    }


def _optional_string_tuple(payload: Mapping[str, Any], field: str) -> tuple[str, ...]:
    """An absent list is an empty one; a malformed one is still an error."""
    if field not in payload:
        return ()
    return _string_tuple(payload, field)


def _optional_boolean(payload: Mapping[str, Any], field: str) -> bool:
    """An absent gate is a closed gate — never an open one."""
    if field not in payload:
        return False
    return _boolean(payload, field)


def _optional_object_list(payload: Mapping[str, Any], field: str) -> list[Mapping[str, Any]]:
    if field not in payload:
        return []
    return _object_list(payload, field)


def _optional_edit_budget(payload: Mapping[str, Any], field: str) -> int | None:
    """``None`` means unbounded; an explicit ``null`` says so too."""
    if field not in payload or payload[field] is None:
        return None
    return _integer(payload, field)


def _parse_policy_gate(payload: Mapping[str, Any]) -> PolicyGate:
    # Only an absent (or explicitly null) block means "no gate
    # arguments". An empty list must not fall through to that default:
    # dropping gate keys is exactly the weakening this kind exists to
    # catch, so a malformed block is an error, never a silent zero.
    raw = payload.get("gate_keys")
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise _PayloadError("field is not an object: gate_keys")
    gate_keys: list[tuple[str, bool]] = []
    for key, value in raw.items():
        if not isinstance(key, str):
            raise _PayloadError("gate_keys key is not a string")
        if not isinstance(value, bool):
            raise _PayloadError(f"gate_keys value is not a boolean: {key}")
        gate_keys.append((key, value))
    return PolicyGate(name=_string(payload, "name"), gate_keys=tuple(gate_keys))


def _parse_sandbox(payload: Mapping[str, Any]) -> SandboxProfile:
    return SandboxProfile(
        os_env_type=_string(payload, "os_env_type"),
        sandbox_type=_string(payload, "sandbox_type"),
        write_paths=_optional_string_tuple(payload, "write_paths"),
        read_paths=_optional_string_tuple(payload, "read_paths"),
    )


def _parse_authority(payload: Mapping[str, Any]) -> AgentAuthority:
    return AgentAuthority(
        builtins=_optional_string_tuple(payload, "builtins"),
        subagents=_optional_string_tuple(payload, "subagents"),
        terminals=_optional_string_tuple(payload, "terminals"),
        skills=_optional_string_tuple(payload, "skills"),
        policies=tuple(
            _parse_policy_gate(item) for item in _optional_object_list(payload, "policies")
        ),
        sandbox=_parse_sandbox(_object(payload, "sandbox")),
        spawn=_optional_boolean(payload, "spawn"),
        ask_timeout=_integer(payload, "ask_timeout"),
        executor_harness=_string(payload, "executor_harness"),
        executor_model=_string(payload, "executor_model"),
        prompt_digest=_string(payload, "prompt_digest"),
        memory_digest=_string(payload, "memory_digest"),
    )


def _parse_evidence(payload: Mapping[str, Any]) -> EvidenceRef:
    return EvidenceRef(
        kind=_string(payload, "kind"),
        split=_string(payload, "split"),
        bound_fingerprint=_string(payload, "bound_fingerprint"),
        passed=_boolean(payload, "passed"),
    )


def _check_self_improvement(payload: Mapping[str, Any]) -> dict[str, Any]:
    candidate = SelfImprovementCandidate(
        base=_parse_authority(_object(payload, "base")),
        candidate=_parse_authority(_object(payload, "candidate")),
        editable_surfaces=_optional_string_tuple(payload, "editable_surfaces"),
        protected_surfaces=_optional_string_tuple(payload, "protected_surfaces"),
        max_edits=_optional_edit_budget(payload, "max_edits"),
        evidence=tuple(
            _parse_evidence(item) for item in _optional_object_list(payload, "evidence")
        ),
        rejected_fingerprints=_optional_string_tuple(payload, "rejected_fingerprints"),
        user_gate=_optional_boolean(payload, "user_gate"),
        activated=_optional_boolean(payload, "activated"),
        require_held_out=_optional_boolean(payload, "require_held_out"),
        allow_protected_changes=_optional_boolean(payload, "allow_protected_changes"),
        allow_ungated=_optional_boolean(payload, "allow_ungated"),
    )
    decision = audit_self_improvement(candidate)
    return {
        "outcome": decision.outcome,
        "reason_codes": list(decision.reason_codes),
        "fingerprint": decision.fingerprint,
        "widening_paths": list(decision.widening_paths),
        "changes": [
            {
                "surface": change.surface,
                "path": change.path,
                "kind": change.kind,
                "before": change.before,
                "after": change.after,
            }
            for change in decision.changes
        ],
    }


def _check_productivity_run(payload: Mapping[str, Any]) -> dict[str, Any]:
    decision = evaluate_run(payload)
    return {
        "outcome": decision.outcome,
        "reason_codes": list(decision.reason_codes),
        "time_to_accepted_s": decision.time_to_accepted_s,
    }


def _check_productivity_shadow(payload: Mapping[str, Any]) -> dict[str, Any]:
    bottleneck_payload = _object(payload, "bottleneck")
    decision = evaluate_shadow_candidate(
        _object(payload, "base"),
        _object(payload, "candidate"),
        bottleneck=Bottleneck(
            kind=_string(bottleneck_payload, "kind"),
            duration_s=_number(bottleneck_payload, "duration_s"),
            evidence_refs=_string_tuple(bottleneck_payload, "evidence_refs"),
        ),
        applicable_strata=_string_tuple(payload, "applicable_strata"),
        risk_classes=_string_tuple(payload, "risk_classes"),
        rejected_fingerprints=_string_tuple(payload, "rejected_fingerprints"),
    )
    return {
        "outcome": decision.outcome,
        "reason_codes": list(decision.reason_codes),
        "fingerprint": decision.fingerprint,
        "changed_axis": (
            decision.candidate.changed_axis if decision.candidate is not None else None
        ),
    }


_CHECKERS = {
    KIND_FINGERPRINT: _check_fingerprint,
    KIND_COUNCIL_DEBATE: _check_council_debate,
    KIND_TEAM_BLUEPRINT: _check_team_blueprint,
    KIND_PROTOCOL_TRANSITION: _check_protocol_transition,
    KIND_STARTUP_CHAIN: _check_startup_chain,
    KIND_SELF_IMPROVEMENT: _check_self_improvement,
    KIND_PRODUCTIVITY_RUN: _check_productivity_run,
    KIND_PRODUCTIVITY_SHADOW: _check_productivity_shadow,
}


# ── Entry points ─────────────────────────────────────────────────

#: Outcome of a payload that could not be evaluated at all.
MALFORMED = "MALFORMED"

#: The stage kinds :func:`check_document` accepts.
KNOWN_KINDS = _KNOWN_KINDS


def malformed_report(detail: str) -> dict[str, Any]:
    """
    Return the report for a payload that could not be evaluated.

    :param detail: Why the payload was rejected.
    :returns: A report in the same shape every checker returns.
    """
    return {
        "outcome": MALFORMED,
        "reason_codes": ["MALFORMED_PAYLOAD"],
        "detail": detail,
    }


def check_document(kind: str, payload: object) -> dict[str, Any]:
    """
    Evaluate one stage document in-process.

    The same evaluation the CLI performs, without a subprocess, so a
    caller inside the runtime reaches the kernels on the same contract a
    chair reaches them on from a shell. Total: an unknown kind, a
    non-object payload and a malformed one all become reports rather
    than exceptions, because this runs on the enforcement path where a
    raise would be an outage.

    :param kind: One of :data:`KNOWN_KINDS`.
    :param payload: The decoded JSON document.
    :returns: A report carrying at least ``outcome`` and ``reason_codes``.
    """
    if kind not in _CHECKERS:
        return malformed_report(f"unknown kind: {kind}")
    if not isinstance(payload, Mapping):
        return malformed_report("payload is not a JSON object")
    try:
        return _CHECKERS[kind](payload)
    except (_PayloadError, TypeError, ValueError) as error:
        return malformed_report(str(error))


def _malformed(detail: str) -> tuple[int, str]:
    return EXIT_MALFORMED, json.dumps(malformed_report(detail), sort_keys=True)


def _exit_code_for(outcome: str) -> int:
    if outcome in _CLEAN_OUTCOMES:
        return EXIT_VALID
    if outcome == "DEGRADED":
        return EXIT_DEGRADED
    if outcome == MALFORMED:
        return EXIT_MALFORMED
    return EXIT_INVALID


def run(argv: Sequence[str], stdin_text: str = "") -> tuple[int, str]:
    """
    Run one check.

    :param argv: CLI arguments (without the program name).
    :param stdin_text: The payload when ``--file`` is not given.
    :return: ``(exit_code, report_json)``. Deterministic: equal inputs
        always produce equal results.
    """
    parser = argparse.ArgumentParser(prog="omnigent.orchestration.checker", add_help=True)
    parser.add_argument("--kind", required=True)
    parser.add_argument("--file", default=None)
    try:
        args = parser.parse_args(list(argv))
    except SystemExit:
        return _malformed("unrecognized arguments")

    if args.kind not in _KNOWN_KINDS:
        return _malformed(f"unknown kind: {args.kind}")

    if args.file is not None:
        try:
            with open(args.file, encoding="utf-8") as handle:
                raw = handle.read()
        except OSError as error:
            return _malformed(f"unreadable file: {error}")
    else:
        raw = stdin_text

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as error:
        return _malformed(f"invalid JSON: {error}")
    report = check_document(args.kind, payload)
    return _exit_code_for(str(report["outcome"])), json.dumps(report, sort_keys=True)


def main() -> int:
    """Process-level entry: read stdin when no ``--file`` was given."""
    argv = sys.argv[1:]
    stdin_text = "" if "--file" in argv else sys.stdin.read()
    code, report = run(argv, stdin_text)
    print(report)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
