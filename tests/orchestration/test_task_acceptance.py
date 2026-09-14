"""Tests for the pure task-lifecycle evaluator (FS-TASK-ENTITY-01).

These cover the rules themselves, with no database in the way: what
counts as a usable acceptance criterion, and which state changes the
machine permits.
"""

from __future__ import annotations

import pytest

from omnigent.orchestration.task_acceptance import (
    ABANDONED,
    ACCEPTANCE_ARTIFACT,
    ACCEPTANCE_COMMAND,
    ACCEPTANCE_DIGEST_MALFORMED,
    ACCEPTANCE_FIELD_EMPTY,
    ACCEPTANCE_FIELD_MISSING,
    ACCEPTANCE_FIELD_RANGE,
    ACCEPTANCE_FIELD_TYPE,
    ACCEPTANCE_JUDGE,
    ACCEPTANCE_KIND_UNKNOWN,
    ACCEPTANCE_MANUAL,
    ACCEPTANCE_SPEC_NOT_MAPPING,
    CHECK_FAILED,
    CHECK_PASSED,
    DRAFT,
    FAILED,
    MAX_TIMEOUT_SECONDS,
    PROVENANCE_AGENT_REPORTED,
    PROVENANCE_HUMAN_ATTESTED,
    PROVENANCE_PLATFORM_OBSERVED,
    READY,
    REASON_CODE_ORDER,
    RUNNING,
    STATES,
    SUCCEEDED,
    TERMINAL_STATES,
    TRANSITION_ACCEPTANCE_INVALID,
    TRANSITION_ACCEPTANCE_NOT_PASSED,
    TRANSITION_ACCEPTANCE_STALE_ATTEMPT,
    TRANSITION_ATTEMPTS_EXHAUSTED,
    TRANSITION_MANUAL_NEEDS_HUMAN,
    TRANSITION_NOT_ALLOWED,
    TRANSITION_STATE_UNKNOWN,
    TRANSITION_TERMINAL_IMMUTABLE,
    TRANSITION_TERMINAL_REASON_MISSING,
    AcceptanceCheckFact,
    TaskTransitionRequest,
    evaluate_task_transition,
    validate_acceptance,
)

_COMMAND = {"command": "pytest -q", "expected_exit_code": 0}


def _passing(attempt: int, provenance: str = PROVENANCE_PLATFORM_OBSERVED) -> AcceptanceCheckFact:
    """Build a passing check fact.

    :param attempt: The attempt the check belongs to.
    :param provenance: The tier that produced it.
    :returns: An :class:`AcceptanceCheckFact`.
    """
    return AcceptanceCheckFact(attempt=attempt, outcome=CHECK_PASSED, provenance=provenance)


# ── acceptance criteria ──────────────────────────────────────────────


def test_missing_kind_is_not_machine_checkable() -> None:
    """An absent criterion is refused, and reported as uncheckable."""
    verdict = validate_acceptance(None, {})
    assert not verdict.valid
    assert verdict.reason_codes == (ACCEPTANCE_KIND_UNKNOWN,)
    assert not verdict.machine_checkable


def test_manual_is_valid_but_not_machine_checkable() -> None:
    """A human criterion is honest and countable, not a missing field."""
    verdict = validate_acceptance(ACCEPTANCE_MANUAL, {"instructions": "Watch the clip"})
    assert verdict.valid
    assert not verdict.machine_checkable


def test_command_criterion_shapes() -> None:
    """A command criterion needs a command, and sane bounds if given."""
    assert validate_acceptance(ACCEPTANCE_COMMAND, _COMMAND).valid
    assert ACCEPTANCE_FIELD_MISSING in validate_acceptance(ACCEPTANCE_COMMAND, {}).reason_codes
    assert (
        ACCEPTANCE_FIELD_EMPTY
        in validate_acceptance(ACCEPTANCE_COMMAND, {"command": "  "}).reason_codes
    )
    assert (
        ACCEPTANCE_FIELD_RANGE
        in validate_acceptance(
            ACCEPTANCE_COMMAND, {"command": "x", "expected_exit_code": 300}
        ).reason_codes
    )
    assert (
        ACCEPTANCE_FIELD_RANGE
        in validate_acceptance(
            ACCEPTANCE_COMMAND,
            {"command": "x", "timeout_seconds": MAX_TIMEOUT_SECONDS + 1},
        ).reason_codes
    )


def test_bool_is_not_an_exit_code() -> None:
    """``True`` is an int in Python; accepting it would hide a caller bug."""
    verdict = validate_acceptance(ACCEPTANCE_COMMAND, {"command": "x", "expected_exit_code": True})
    assert ACCEPTANCE_FIELD_TYPE in verdict.reason_codes


def test_artifact_criterion_digest_must_be_a_digest() -> None:
    """A malformed digest is reported as such, not as a type error."""
    assert validate_acceptance(ACCEPTANCE_ARTIFACT, {"path": "out.mp4"}).valid
    assert validate_acceptance(ACCEPTANCE_ARTIFACT, {"path": "out.mp4", "sha256": "a" * 64}).valid
    assert (
        ACCEPTANCE_DIGEST_MALFORMED
        in validate_acceptance(
            ACCEPTANCE_ARTIFACT, {"path": "out.mp4", "sha256": "nope"}
        ).reason_codes
    )


def test_judge_criterion_needs_a_question_and_a_verdict() -> None:
    """A judge with nothing to answer cannot decide anything."""
    assert validate_acceptance(
        ACCEPTANCE_JUDGE, {"question": "Does it cut on the beat?", "required_verdict": "APPROVE"}
    ).valid
    assert not validate_acceptance(ACCEPTANCE_JUDGE, {"question": "?"}).valid


def test_non_mapping_spec_is_refused() -> None:
    """A criterion that is not an object cannot be read at all."""
    verdict = validate_acceptance(ACCEPTANCE_COMMAND, None)
    assert verdict.reason_codes == (ACCEPTANCE_SPEC_NOT_MAPPING,)


def test_reason_codes_are_reported_in_canonical_order() -> None:
    """Stable ordering keeps refusals comparable across runs."""
    verdict = validate_acceptance(ACCEPTANCE_ARTIFACT, {"sha256": "nope", "min_size_bytes": -1})
    positions = [REASON_CODE_ORDER.index(code) for code in verdict.reason_codes]
    assert positions == sorted(positions)
    assert len(verdict.reason_codes) > 1


# ── transitions ──────────────────────────────────────────────────────


def test_draft_to_ready_requires_a_usable_criterion() -> None:
    """The refusal that makes "done" definable before work starts."""
    refused = evaluate_task_transition(
        TaskTransitionRequest(
            current_state=DRAFT,
            target_state=READY,
            acceptance_kind=ACCEPTANCE_COMMAND,
            acceptance_spec={},
        )
    )
    assert not refused.allowed
    assert TRANSITION_ACCEPTANCE_INVALID in refused.reason_codes

    allowed = evaluate_task_transition(
        TaskTransitionRequest(
            current_state=DRAFT,
            target_state=READY,
            acceptance_kind=ACCEPTANCE_COMMAND,
            acceptance_spec=_COMMAND,
        )
    )
    assert allowed.allowed


def test_a_refusal_names_the_field_it_is_about() -> None:
    """A reason code says what kind of problem; only a detail says where.

    The orchestrator re-sent the same malformed criterion 25 times in 36
    hours because "Reason codes: TRANSITION_ACCEPTANCE_INVALID" told it
    the one thing it already knew (2026-09-07).
    """
    missing = validate_acceptance(ACCEPTANCE_COMMAND, {})
    assert missing.details == ("command: required field is missing",)

    empty = validate_acceptance(ACCEPTANCE_COMMAND, {"command": "  "})
    assert empty.details == ("command: must not be empty",)

    wrong_type = validate_acceptance(ACCEPTANCE_COMMAND, {"command": ["pytest"]})
    assert wrong_type.details == ("command: must be a string, got list",)

    out_of_range = validate_acceptance(
        ACCEPTANCE_COMMAND, {"command": "x", "expected_exit_code": 300}
    )
    assert out_of_range.details == ("expected_exit_code: must be at most 255, got 300",)

    digest = validate_acceptance(ACCEPTANCE_ARTIFACT, {"path": "out.mp4", "sha256": "nope"})
    assert digest.details == ("sha256: must be 64 lowercase hex characters",)

    unknown = validate_acceptance("vibes", {})
    assert unknown.details and unknown.details[0].startswith("kind: must be one of ")
    assert "vibes" in unknown.details[0]

    not_a_mapping = validate_acceptance(ACCEPTANCE_COMMAND, None)
    assert not_a_mapping.details == ("spec: must be an object; got NoneType",)


def test_a_valid_criterion_carries_no_details() -> None:
    """Details exist to explain a refusal, not to narrate a success."""
    assert validate_acceptance(ACCEPTANCE_COMMAND, _COMMAND).details == ()


def test_the_transition_carries_the_validator_verdict_outward() -> None:
    """The umbrella code is kept, and the specific ones travel with it."""
    refused = evaluate_task_transition(
        TaskTransitionRequest(
            current_state=DRAFT,
            target_state=READY,
            acceptance_kind=ACCEPTANCE_COMMAND,
            acceptance_spec={"expected_exit_code": 300},
        )
    )

    assert not refused.allowed
    assert TRANSITION_ACCEPTANCE_INVALID in refused.reason_codes
    assert ACCEPTANCE_FIELD_MISSING in refused.reason_codes
    assert ACCEPTANCE_FIELD_RANGE in refused.reason_codes
    assert refused.details == (
        "command: required field is missing",
        "expected_exit_code: must be at most 255, got 300",
    )
    positions = [REASON_CODE_ORDER.index(code) for code in refused.reason_codes]
    assert positions == sorted(positions)


def test_a_refusal_that_is_not_about_the_criterion_has_no_details() -> None:
    """An exhausted budget needs no field name; its code says everything."""
    refused = evaluate_task_transition(
        TaskTransitionRequest(
            current_state=READY,
            target_state=RUNNING,
            acceptance_kind=ACCEPTANCE_COMMAND,
            acceptance_spec=_COMMAND,
            attempts=1,
            max_attempts=1,
        )
    )

    assert not refused.allowed
    assert refused.details == ()


def test_start_consumes_one_attempt() -> None:
    """The counter the budget is enforced against moves on start only."""
    decision = evaluate_task_transition(
        TaskTransitionRequest(
            current_state=READY, target_state=RUNNING, attempts=0, max_attempts=2
        )
    )
    assert decision.allowed
    assert decision.next_attempts == 1
    assert not decision.closes_task


def test_start_beyond_budget_is_refused() -> None:
    """An exhausted task cannot start another attempt."""
    decision = evaluate_task_transition(
        TaskTransitionRequest(
            current_state=READY, target_state=RUNNING, attempts=2, max_attempts=2
        )
    )
    assert TRANSITION_ATTEMPTS_EXHAUSTED in decision.reason_codes


def test_retry_edge_is_gated_on_the_same_budget() -> None:
    """Going back to ready is only useful if a start is still affordable."""
    exhausted = evaluate_task_transition(
        TaskTransitionRequest(
            current_state=RUNNING, target_state=READY, attempts=1, max_attempts=1
        )
    )
    assert TRANSITION_ATTEMPTS_EXHAUSTED in exhausted.reason_codes
    affordable = evaluate_task_transition(
        TaskTransitionRequest(
            current_state=RUNNING, target_state=READY, attempts=1, max_attempts=2
        )
    )
    assert affordable.allowed


def test_succeeded_requires_a_passing_check_on_this_attempt() -> None:
    """No check, a failed check, or a stale check all refuse the close."""
    base = {
        "current_state": RUNNING,
        "target_state": SUCCEEDED,
        "attempts": 2,
        "max_attempts": 3,
        "terminal_reason": "acceptance passed",
        "acceptance_kind": ACCEPTANCE_COMMAND,
        "acceptance_spec": _COMMAND,
    }
    none = evaluate_task_transition(TaskTransitionRequest(**base))
    assert TRANSITION_ACCEPTANCE_NOT_PASSED in none.reason_codes

    failed = evaluate_task_transition(
        TaskTransitionRequest(
            **base,
            latest_passing_check=AcceptanceCheckFact(
                attempt=2, outcome=CHECK_FAILED, provenance=PROVENANCE_PLATFORM_OBSERVED
            ),
        )
    )
    assert TRANSITION_ACCEPTANCE_NOT_PASSED in failed.reason_codes

    stale = evaluate_task_transition(
        TaskTransitionRequest(**base, latest_passing_check=_passing(1))
    )
    assert TRANSITION_ACCEPTANCE_STALE_ATTEMPT in stale.reason_codes

    current = evaluate_task_transition(
        TaskTransitionRequest(**base, latest_passing_check=_passing(2))
    )
    assert current.allowed
    assert current.closes_task


def test_manual_acceptance_needs_a_human_attested_check() -> None:
    """The machine cannot sign for a person."""
    base = {
        "current_state": RUNNING,
        "target_state": SUCCEEDED,
        "attempts": 1,
        "max_attempts": 1,
        "terminal_reason": "looks right",
        "acceptance_kind": ACCEPTANCE_MANUAL,
        "acceptance_spec": {"instructions": "Watch it"},
    }
    agent = evaluate_task_transition(
        TaskTransitionRequest(**base, latest_passing_check=_passing(1, PROVENANCE_AGENT_REPORTED))
    )
    assert TRANSITION_MANUAL_NEEDS_HUMAN in agent.reason_codes

    human = evaluate_task_transition(
        TaskTransitionRequest(**base, latest_passing_check=_passing(1, PROVENANCE_HUMAN_ATTESTED))
    )
    assert human.allowed


@pytest.mark.parametrize("target", TERMINAL_STATES)
def test_closing_without_a_reason_is_refused(target: str) -> None:
    """Every verdict carries why, or it is not a record.

    :param target: The terminal state under test.
    """
    decision = evaluate_task_transition(
        TaskTransitionRequest(
            current_state=RUNNING,
            target_state=target,
            attempts=1,
            max_attempts=1,
            latest_passing_check=_passing(1),
            acceptance_kind=ACCEPTANCE_COMMAND,
            acceptance_spec=_COMMAND,
        )
    )
    assert TRANSITION_TERMINAL_REASON_MISSING in decision.reason_codes


@pytest.mark.parametrize("current", TERMINAL_STATES)
@pytest.mark.parametrize("target", STATES)
def test_nothing_leaves_a_terminal_state(current: str, target: str) -> None:
    """A closed task is closed, including a re-close to the same state.

    :param current: The terminal state the task is in.
    :param target: The state a caller asks for.
    """
    decision = evaluate_task_transition(
        TaskTransitionRequest(
            current_state=current, target_state=target, terminal_reason="anything"
        )
    )
    assert decision.reason_codes == (TRANSITION_TERMINAL_IMMUTABLE,)


def test_unknown_states_are_reported_not_raised() -> None:
    """Bad input is a refusal with a code, never an exception."""
    decision = evaluate_task_transition(
        TaskTransitionRequest(current_state="wat", target_state=READY)
    )
    assert decision.reason_codes == (TRANSITION_STATE_UNKNOWN,)


def test_illegal_edges_are_refused() -> None:
    """Skipping the machine — draft straight to succeeded — is refused."""
    decision = evaluate_task_transition(
        TaskTransitionRequest(
            current_state=DRAFT, target_state=SUCCEEDED, terminal_reason="skipping ahead"
        )
    )
    assert TRANSITION_NOT_ALLOWED in decision.reason_codes


def test_abandon_is_available_from_every_open_state() -> None:
    """Work can always be dropped on the record, with a reason."""
    for state in (DRAFT, READY, RUNNING):
        decision = evaluate_task_transition(
            TaskTransitionRequest(
                current_state=state, target_state=ABANDONED, terminal_reason="descoped"
            )
        )
        assert decision.allowed, state
        assert decision.closes_task


def test_failed_is_reachable_from_running_only() -> None:
    """A task that never ran did not fail; it was abandoned."""
    assert evaluate_task_transition(
        TaskTransitionRequest(
            current_state=RUNNING, target_state=FAILED, terminal_reason="acceptance never passed"
        )
    ).allowed
    assert not evaluate_task_transition(
        TaskTransitionRequest(current_state=READY, target_state=FAILED, terminal_reason="nope")
    ).allowed
