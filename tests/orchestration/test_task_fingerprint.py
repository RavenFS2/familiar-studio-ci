"""Tests for the deterministic task fingerprint → orchestration tier mapping."""

from __future__ import annotations

import dataclasses

import pytest

from omnigent.orchestration.task_fingerprint import (
    INTENT_ADVISE,
    INTENT_CREATE,
    INTENT_EXECUTE,
    INTENT_TALK,
    INVALID,
    LEVEL_HIGH,
    LEVEL_LOW,
    LEVEL_MEDIUM,
    RISK_CRITICAL,
    RISK_HIGH,
    RISK_LOW,
    RISK_MEDIUM,
    TIER_ADVISORY_COUNCIL,
    TIER_ORCHESTRATED_PROJECT,
    TIER_SOLO,
    UNKNOWN_COMPLEXITY,
    UNKNOWN_INTENT,
    UNKNOWN_NOVELTY,
    UNKNOWN_RISK,
    VALID,
    TaskFingerprint,
    derive_orchestration_tier,
)


def _fingerprint(**overrides: object) -> TaskFingerprint:
    base: dict[str, object] = {
        "intent": INTENT_TALK,
        "complexity": LEVEL_LOW,
        "risk": RISK_LOW,
        "novelty": LEVEL_LOW,
        "requires_mutation": False,
        "external_effects": False,
        "parallelizable": False,
        "expected_artifacts": (),
    }
    base.update(overrides)
    return TaskFingerprint(**base)  # type: ignore[arg-type]


class TestTierSelection:
    def test_simple_talk_is_solo(self) -> None:
        decision = derive_orchestration_tier(_fingerprint())
        assert decision.outcome == VALID
        assert decision.reason_codes == ()
        assert decision.tier == TIER_SOLO

    def test_solo_governance_core_is_one_agent(self) -> None:
        decision = derive_orchestration_tier(_fingerprint())
        core = decision.governance_core
        assert core is not None
        assert (core.leads, core.architects) == (1, 0)

    def test_medium_complexity_advice_is_advisory_council(self) -> None:
        decision = derive_orchestration_tier(
            _fingerprint(intent=INTENT_ADVISE, complexity=LEVEL_MEDIUM)
        )
        assert decision.outcome == VALID
        assert decision.tier == TIER_ADVISORY_COUNCIL

    def test_advisory_council_core_is_one_plus_one_expandable_to_two_plus_two(self) -> None:
        decision = derive_orchestration_tier(
            _fingerprint(intent=INTENT_ADVISE, complexity=LEVEL_MEDIUM)
        )
        core = decision.governance_core
        assert core is not None
        assert (core.leads, core.architects) == (1, 1)
        assert (core.max_leads, core.max_architects) == (2, 2)

    def test_external_effects_never_solo(self) -> None:
        decision = derive_orchestration_tier(_fingerprint(external_effects=True))
        assert decision.tier != TIER_SOLO

    def test_medium_risk_never_solo(self) -> None:
        decision = derive_orchestration_tier(_fingerprint(risk=RISK_MEDIUM))
        assert decision.tier != TIER_SOLO

    def test_mutating_medium_complexity_work_is_orchestrated(self) -> None:
        decision = derive_orchestration_tier(
            _fingerprint(
                intent=INTENT_EXECUTE,
                complexity=LEVEL_MEDIUM,
                requires_mutation=True,
            )
        )
        assert decision.tier == TIER_ORCHESTRATED_PROJECT

    def test_high_risk_is_orchestrated_even_when_simple(self) -> None:
        decision = derive_orchestration_tier(_fingerprint(risk=RISK_HIGH))
        assert decision.tier == TIER_ORCHESTRATED_PROJECT

    def test_critical_risk_is_orchestrated(self) -> None:
        decision = derive_orchestration_tier(_fingerprint(risk=RISK_CRITICAL))
        assert decision.tier == TIER_ORCHESTRATED_PROJECT

    def test_high_complexity_is_orchestrated(self) -> None:
        decision = derive_orchestration_tier(
            _fingerprint(intent=INTENT_CREATE, complexity=LEVEL_HIGH)
        )
        assert decision.tier == TIER_ORCHESTRATED_PROJECT

    def test_orchestrated_core_is_two_plus_two_expandable_to_three_plus_three(self) -> None:
        decision = derive_orchestration_tier(_fingerprint(risk=RISK_HIGH))
        core = decision.governance_core
        assert core is not None
        assert (core.leads, core.architects) == (2, 2)
        assert (core.max_leads, core.max_architects) == (3, 3)


class TestFailClosed:
    def test_unknown_intent_is_invalid(self) -> None:
        decision = derive_orchestration_tier(_fingerprint(intent="conquer"))
        assert decision.outcome == INVALID
        assert UNKNOWN_INTENT in decision.reason_codes
        assert decision.tier is None
        assert decision.governance_core is None

    def test_unknown_complexity_is_invalid(self) -> None:
        decision = derive_orchestration_tier(_fingerprint(complexity="extreme"))
        assert decision.outcome == INVALID
        assert UNKNOWN_COMPLEXITY in decision.reason_codes

    def test_unknown_risk_is_invalid(self) -> None:
        decision = derive_orchestration_tier(_fingerprint(risk="none"))
        assert decision.outcome == INVALID
        assert UNKNOWN_RISK in decision.reason_codes

    def test_unknown_novelty_is_invalid(self) -> None:
        decision = derive_orchestration_tier(_fingerprint(novelty="unprecedented"))
        assert decision.outcome == INVALID
        assert UNKNOWN_NOVELTY in decision.reason_codes

    def test_multiple_unknown_axes_report_in_canonical_order(self) -> None:
        decision = derive_orchestration_tier(_fingerprint(risk="none", intent="conquer"))
        assert decision.reason_codes == (UNKNOWN_INTENT, UNKNOWN_RISK)

    def test_malformed_input_object_fails_closed(self) -> None:
        decision = derive_orchestration_tier(None)  # type: ignore[arg-type]
        assert decision.outcome == INVALID
        assert decision.tier is None

    def test_non_bool_axis_never_shrinks_the_tier(self) -> None:
        """`requires_mutation=None` must not be coerced falsy into solo."""
        decision = derive_orchestration_tier(
            _fingerprint(requires_mutation=None)  # type: ignore[arg-type]
        )
        assert decision.outcome == INVALID
        assert decision.tier is None


class TestDeterminismAndImmutability:
    def test_equal_inputs_equal_decisions(self) -> None:
        fingerprint = _fingerprint(risk=RISK_HIGH)
        assert derive_orchestration_tier(fingerprint) == derive_orchestration_tier(fingerprint)

    def test_fingerprint_is_frozen(self) -> None:
        fingerprint = _fingerprint()
        with pytest.raises(dataclasses.FrozenInstanceError):
            fingerprint.intent = INTENT_CREATE  # type: ignore[misc]

    def test_expected_artifacts_normalized_to_tuple(self) -> None:
        fingerprint = _fingerprint(expected_artifacts=["a", "b"])
        assert fingerprint.expected_artifacts == ("a", "b")
