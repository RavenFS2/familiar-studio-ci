"""Tests for the pure completion report (FS-TASK-METRIC-03).

The report exists to keep one distinction visible: a success closed on
something checked versus a success closed on the agent's own word. These
tests are mostly about that distinction surviving every shape of input.
"""

from __future__ import annotations

import pytest

from omnigent.entities.task import TaskOutcome
from omnigent.orchestration.readiness_ladder import (
    DEPLOYED,
    IN_MAIN,
    NO_TOP_RUNG_EVIDENCE,
    NOTHING_ESTABLISHED,
    REVIEW_ACCEPTED,
    SCENARIO_VERIFIED,
    TESTS_PASSED,
    WRITTEN,
)
from omnigent.orchestration.task_acceptance import (
    ABANDONED,
    ACCEPTANCE_COMMAND,
    ACCEPTANCE_MANUAL,
    DRAFT,
    FAILED,
    PROVENANCE_AGENT_REPORTED,
    PROVENANCE_HUMAN_ATTESTED,
    PROVENANCE_PLATFORM_OBSERVED,
    READY,
    RUNNING,
    SUCCEEDED,
)
from omnigent.task_metrics.report import (
    UNRECORDED_PROVENANCE,
    build_report,
    render_text,
    to_dict,
)


def _outcome(
    state: str,
    *,
    provenance: str | None = None,
    kind: str = ACCEPTANCE_COMMAND,
    machine_checkable: bool = True,
) -> TaskOutcome:
    """Build one outcome row.

    :param state: The task's state.
    :param provenance: Tier of the closing check, when succeeded.
    :param kind: The acceptance kind.
    :param machine_checkable: Whether a machine could decide the criterion.
    :returns: A :class:`TaskOutcome`.
    """
    return TaskOutcome(
        task_id="t" + state[:2] + (provenance or "x")[:3],
        state=state,
        acceptance_kind=kind,
        machine_checkable=machine_checkable,
        created_at=100,
        closed_at=200 if state in (SUCCEEDED, FAILED, ABANDONED) else None,
        closing_provenance=provenance,
    )


def test_an_empty_window_reports_no_rates_rather_than_zero() -> None:
    """ "Nothing happened" and "everything failed" must not look the same."""
    report = build_report([])
    assert report.declared == 0
    assert report.completion_rate is None
    assert report.verified_rate is None
    assert "n/a" in render_text(report)


def test_platform_verification_is_separate_from_human_attestation() -> None:
    report = to_dict(
        build_report(
            [
                _outcome(SUCCEEDED, provenance=PROVENANCE_PLATFORM_OBSERVED),
                _outcome(SUCCEEDED, provenance=PROVENANCE_HUMAN_ATTESTED),
                _outcome(SUCCEEDED, provenance=PROVENANCE_AGENT_REPORTED),
            ]
        )
    )
    assert report["verified_successes"] == 2
    assert report["platform_verified_successes"] == 1
    assert report["platform_verified_rate"] == pytest.approx(1 / 3)
    assert report["human_attested_successes"] == 1


def test_completion_is_measured_over_closed_work_only() -> None:
    """Work still running is not yet a failure."""
    report = build_report(
        [
            _outcome(SUCCEEDED, provenance=PROVENANCE_PLATFORM_OBSERVED),
            _outcome(FAILED),
            _outcome(RUNNING),
            _outcome(READY),
            _outcome(DRAFT),
        ]
    )
    assert report.declared == 5
    assert report.closed == 2
    assert report.open == 3
    assert report.completion_rate == pytest.approx(0.5)
    assert report.open_by_state == {DRAFT: 1, READY: 1, RUNNING: 1}
    assert report.closed_by_state == {SUCCEEDED: 1, FAILED: 1}


def test_verified_and_asserted_successes_are_counted_apart() -> None:
    """The number this module exists for."""
    report = build_report(
        [
            _outcome(SUCCEEDED, provenance=PROVENANCE_PLATFORM_OBSERVED),
            _outcome(SUCCEEDED, provenance=PROVENANCE_HUMAN_ATTESTED),
            _outcome(SUCCEEDED, provenance=PROVENANCE_AGENT_REPORTED),
            _outcome(SUCCEEDED, provenance=PROVENANCE_AGENT_REPORTED),
        ]
    )
    assert report.completion_rate == pytest.approx(1.0)
    assert report.verified_successes == 2
    assert report.asserted_successes == 2
    assert report.verified_rate == pytest.approx(0.5)


def test_a_wholly_self_reported_window_is_visible_as_such() -> None:
    """A perfect completion rate on nothing but the agent's word must show it."""
    report = build_report([_outcome(SUCCEEDED, provenance=PROVENANCE_AGENT_REPORTED)] * 3)
    assert report.completion_rate == pytest.approx(1.0)
    assert report.verified_rate == pytest.approx(0.0)
    text = render_text(report)
    assert "completion    100.0%" in text
    assert "verified      0.0%" in text


def test_a_success_without_a_closing_tier_is_reported_not_hidden() -> None:
    """A task closed outside the normal path must not read as verified."""
    report = build_report([_outcome(SUCCEEDED, provenance=None)])
    assert report.succeeded_by_provenance == {UNRECORDED_PROVENANCE: 1}
    assert report.verified_successes == 0
    assert report.asserted_successes == 0
    assert report.verified_rate == pytest.approx(0.0)


def test_failed_and_abandoned_carry_no_provenance_weight() -> None:
    """Only successes are asked what they rest on."""
    report = build_report([_outcome(FAILED), _outcome(ABANDONED)])
    assert report.succeeded_by_provenance == {}
    assert report.verified_rate is None
    assert report.closed_by_state == {FAILED: 1, ABANDONED: 1}


def test_human_decided_work_is_reported_separately() -> None:
    """The honest-but-unautomatable share stays visible."""
    report = build_report(
        [
            _outcome(
                SUCCEEDED,
                provenance=PROVENANCE_HUMAN_ATTESTED,
                kind=ACCEPTANCE_MANUAL,
                machine_checkable=False,
            ),
            _outcome(SUCCEEDED, provenance=PROVENANCE_PLATFORM_OBSERVED),
            _outcome(RUNNING, kind=ACCEPTANCE_MANUAL, machine_checkable=False),
        ]
    )
    assert report.manual_closed == 1
    assert report.machine_checkable_closed == 1


def test_json_shape_is_stable_and_complete() -> None:
    """A receipt quoting these numbers must be recomputable from the same keys."""
    payload = to_dict(build_report([_outcome(SUCCEEDED, provenance=PROVENANCE_AGENT_REPORTED)]))
    assert set(payload) == {
        "declared",
        "open",
        "open_by_state",
        "closed",
        "closed_by_state",
        "completion_rate",
        "succeeded_by_provenance",
        "verified_successes",
        "platform_verified_successes",
        "platform_verified_rate",
        "human_attested_successes",
        "asserted_successes",
        "verified_rate",
        "machine_checkable_closed",
        "manual_closed",
        "failed_by_cause",
        "stalled_open",
        "stalled_by_state",
        "oldest_open_idle_s",
        "stalled_after_s",
        "readiness_by_rung",
        "readiness_established",
        "readiness_rate",
        "readiness_reason_codes",
    }
    assert payload["asserted_successes"] == 1
    assert payload["verified_rate"] == 0.0


def test_failures_are_split_into_runner_loss_and_acceptance() -> None:
    """The platform losing a runner is not the work failing; the metric says which."""
    from dataclasses import replace

    from omnigent.task_metrics.report import (
        FAILED_BY_ACCEPTANCE,
        FAILED_BY_RUNNER_LOSS,
        failure_cause,
    )

    lost = replace(_outcome(FAILED), task_id="lost", terminal_reason="host_reported_unknown: r1")
    crashed = replace(_outcome(FAILED), task_id="crash", terminal_reason="runner_exited: r2")
    earned = replace(
        _outcome(FAILED), task_id="earned", terminal_reason="acceptance failed: exit 3"
    )
    report = build_report(
        [lost, crashed, earned, _outcome(SUCCEEDED, provenance="agent_reported")]
    )

    assert report.failed_by_cause == {FAILED_BY_RUNNER_LOSS: 2, FAILED_BY_ACCEPTANCE: 1}
    assert failure_cause(None) == FAILED_BY_ACCEPTANCE
    assert "failed by" in render_text(report)
    assert to_dict(report)["failed_by_cause"] == {"acceptance": 1, "runner_loss": 2}


def _open_outcome(state: str, *, updated_at: int | None, created_at: int = 100) -> TaskOutcome:
    """Build one open outcome with an explicit last-change stamp.

    :param state: The open state to report.
    :param updated_at: Last change in seconds, or ``None`` when the store
        recorded none.
    :param created_at: Declaration time, used as the fallback stamp.
    :returns: A :class:`TaskOutcome` that is not closed.
    """
    return TaskOutcome(
        task_id=f"t{state}{updated_at}",
        state=state,
        acceptance_kind=ACCEPTANCE_COMMAND,
        machine_checkable=True,
        created_at=created_at,
        updated_at=updated_at,
    )


def test_open_work_nobody_moved_is_counted_apart_from_open_work() -> None:
    """A parked task is visible as parked, not merely as open."""
    now = 1_000_000
    report = build_report(
        [
            _open_outcome(READY, updated_at=now - 90_000),
            _open_outcome(DRAFT, updated_at=now - 30_000),
            _open_outcome(RUNNING, updated_at=now - 60),
        ],
        now=now,
        stalled_after_s=6 * 3600,
    )
    assert report.open == 3
    assert report.stalled_open == 2
    assert report.stalled_by_state == {READY: 1, DRAFT: 1}
    assert report.oldest_open_idle_s == 90_000


def test_closed_work_is_never_called_stalled() -> None:
    """Staleness is a question about open work only."""
    now = 1_000_000
    report = build_report([_outcome(SUCCEEDED, provenance=PROVENANCE_AGENT_REPORTED)], now=now)
    assert report.stalled_open == 0
    assert report.oldest_open_idle_s is None


def test_an_open_task_with_no_stamp_is_dated_from_its_declaration() -> None:
    """An unknown last-change falls back to declaration, never to "fresh"."""
    now = 1_000_000
    report = build_report(
        [_open_outcome(READY, updated_at=None, created_at=now - 90_000)],
        now=now,
        stalled_after_s=6 * 3600,
    )
    assert report.stalled_open == 1
    assert report.oldest_open_idle_s == 90_000


def test_the_threshold_used_is_reported_with_the_counts() -> None:
    """A receipt quoting stalled_open can be recomputed from the same rows."""
    report = build_report([], now=1_000_000, stalled_after_s=1800)
    assert report.stalled_after_s == 1800
    assert to_dict(report)["stalled_after_s"] == 1800


def test_a_task_record_never_establishes_deployment_or_a_user_scenario() -> None:
    """The completion rate must not stand in for readiness.

    A window where everything succeeded on a platform-observed check is a
    window where nothing is known about deployment or user scenarios: the
    task record carries no such evidence, so those rungs stay at zero and
    no single readiness percentage is emitted.
    """
    report = build_report([_outcome(SUCCEEDED, provenance=PROVENANCE_PLATFORM_OBSERVED)] * 3)
    assert report.completion_rate == pytest.approx(1.0)
    assert report.readiness_by_rung == {TESTS_PASSED: 3}
    assert report.readiness_established[TESTS_PASSED] == 3
    assert report.readiness_established[IN_MAIN] == 0
    assert report.readiness_established[DEPLOYED] == 0
    assert report.readiness_established[SCENARIO_VERIFIED] == 0
    assert report.readiness_rate is None
    assert NO_TOP_RUNG_EVIDENCE in report.readiness_reason_codes


def test_a_human_verdict_climbs_one_rung_higher_than_a_framework_check() -> None:
    """Review accepted and tests passed are different rungs, not one."""
    report = build_report(
        [
            _outcome(SUCCEEDED, provenance=PROVENANCE_HUMAN_ATTESTED),
            _outcome(SUCCEEDED, provenance=PROVENANCE_PLATFORM_OBSERVED),
            _outcome(SUCCEEDED, provenance=PROVENANCE_AGENT_REPORTED),
            _outcome(FAILED),
        ]
    )
    assert report.readiness_by_rung == {REVIEW_ACCEPTED: 1, TESTS_PASSED: 1, WRITTEN: 2}


def test_undeclared_work_establishes_nothing_at_all() -> None:
    """A task nobody started has not even been written."""
    report = build_report([_outcome(DRAFT), _outcome(READY)])
    assert report.readiness_established[WRITTEN] == 0
    assert report.readiness_by_rung == {NOTHING_ESTABLISHED: 2}


def test_the_rendered_report_says_the_top_rungs_have_no_evidence() -> None:
    """A reader must not have to infer the gap from a missing line."""
    text = render_text(
        build_report([_outcome(SUCCEEDED, provenance=PROVENANCE_PLATFORM_OBSERVED)])
    )
    assert "readiness" in text
    assert DEPLOYED in text
    assert SCENARIO_VERIFIED in text
    assert "no evidence" in text
    assert NO_TOP_RUNG_EVIDENCE in text


def test_readiness_counts_reach_the_json_payload() -> None:
    payload = to_dict(build_report([_outcome(SUCCEEDED, provenance=PROVENANCE_PLATFORM_OBSERVED)]))
    assert payload["readiness_by_rung"] == {TESTS_PASSED: 1}
    assert payload["readiness_established"][DEPLOYED] == 0
    assert payload["readiness_rate"] is None
    assert NO_TOP_RUNG_EVIDENCE in payload["readiness_reason_codes"]
