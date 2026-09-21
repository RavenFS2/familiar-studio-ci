"""
FS-TASK-METRIC-03 — what the task record can honestly say about completion.

Until FS-TASK-ENTITY-01 there was nothing here to compute. The
conversation store carries no completion signal — every item in a live
store holds the same status value — so "what fraction of the work
succeeded?" had no answer, and the project's earlier numbers counted
turns and sessions instead. Tasks close with a verdict, so the question
became answerable.

The number this module exists for is not the completion rate. It is the
split underneath it: **how much of what succeeded was verified, and how
much was asserted.** Every acceptance check records the tier that
produced it, and an agent's own checks are stamped ``agent_reported`` by
the runner rather than chosen. So a success closed on the agent's word
is countable apart from one closed on an observation the platform made
or a verdict a person gave.

That split is the whole point. A completion rate with no provenance
behind it is a self-assessment wearing a percentage sign, and this
platform has already been burned once by a metric that measured
something other than what it claimed. Pure functions, no I/O: the store
supplies :class:`~omnigent.entities.task.TaskOutcome` rows and this
module only counts them.

FS-TASK-STALL-01 adds the second question a reader needs: **how much of
what is open is nobody moving?** A task whose runner was lost goes back
to ``ready`` with its attempt budget intact, and the only edge out of
``ready`` is the agent's next ``task_check`` — so a task whose session
died is parked until a person or an orchestrator picks it up. Nothing
counted that before: six such tasks sat in the live store on 2026-09-11,
two of them carrying a ``host_reported_unknown`` interruption from the
night before, and the report called all six simply "open".

The third question is the one a percentage cannot answer at all: **how
far up the delivery does any of this reach?** A completion rate is about
closed tasks, not about merged, deployed or exercised software, and on
2026-09-15 a slice of this platform was reported at 92-95% complete while
the riskiest production gate had not run once. So the report now also
carries per-rung counts from
:mod:`omnigent.orchestration.readiness_ladder`, and the rungs a task
record cannot speak to — ``in_main``, ``deployed``,
``scenario_verified`` — are printed as having no evidence rather than
left for ``completion_rate`` to imply. ``completion_rate`` and
``verified_rate`` keep their exact meanings; they simply stop being the
only numbers on the page.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass, field

from omnigent.entities.task import TaskOutcome
from omnigent.orchestration.readiness_ladder import (
    AUTHORED_CHANGE,
    CHECK_RUN,
    REVIEW_VERDICT,
    RUNGS,
    LadderSummary,
    ReadinessEvidence,
    summarize,
)
from omnigent.orchestration.task_acceptance import (
    ABANDONED,
    DRAFT,
    FAILED,
    PROVENANCE_AGENT_REPORTED,
    PROVENANCE_HUMAN_ATTESTED,
    PROVENANCE_PLATFORM_OBSERVED,
    READY,
    SUCCEEDED,
    TERMINAL_STATES,
)

#: Tiers that mean somebody other than the agent stands behind the
#: outcome. A success closed on one of these is verified in the only
#: sense this platform can currently prove.
_INDEPENDENT_TIERS = frozenset({PROVENANCE_PLATFORM_OBSERVED, PROVENANCE_HUMAN_ATTESTED})

#: Terminal-reason prefixes the store writes when a task fails because its
#: runner was lost, not because its acceptance was refused. Measured on the
#: live store on 2026-09-10: 36 of 65 failed tasks carried one of these.
RUNNER_LOSS_REASON_PREFIXES: tuple[str, ...] = (
    "runner_exited",
    "host_reported_dead",
    "host_reported_unknown",
)

#: Failure-cause keys.
FAILED_BY_RUNNER_LOSS = "runner_loss"
FAILED_BY_ACCEPTANCE = "acceptance"

#: How long an open task may go untouched before the report calls it
#: stalled. Deliberately generous: ``updated_at`` moves on state changes,
#: not on progress, so a single long attempt reads as idle while it is
#: working. Six hours clears a working session and still catches work
#: parked overnight.
DEFAULT_STALLED_AFTER_S: int = 6 * 3600


#: States in which no work has been done yet, so not even the ``written``
#: rung stands. Derived from the two pre-attempt states rather than from a
#: hardcoded list of the others: a task that is paused waiting on a person
#: or an external system is open work that HAS been written.
_UNSTARTED_STATES = frozenset({DRAFT, READY})


def readiness_evidence(outcome: TaskOutcome) -> tuple[ReadinessEvidence, ...]:
    """Say what one task record can honestly establish on the ladder.

    Deliberately short, and the shortness is the finding: a task record
    proves that work was attempted and how its closing check was graded,
    and nothing whatsoever about a merge, a deployment or a user
    scenario. Those rungs therefore stay empty here, which is exactly why
    :func:`build_report` can no longer let ``completion_rate`` read as
    readiness.

    :param outcome: One task outcome row.
    :returns: The evidence the row supports, possibly empty.
    """
    if outcome.state in _UNSTARTED_STATES:
        return ()
    items = [
        ReadinessEvidence(
            kind=AUTHORED_CHANGE,
            provenance=PROVENANCE_AGENT_REPORTED,
            artifact=outcome.task_id,
        )
    ]
    tier = outcome.closing_provenance or ""
    if outcome.state == SUCCEEDED and tier in _INDEPENDENT_TIERS:
        items.append(ReadinessEvidence(kind=CHECK_RUN, provenance=tier, artifact=outcome.task_id))
        if tier == PROVENANCE_HUMAN_ATTESTED:
            # A person's verdict on the acceptance check IS a review; the
            # platform's own run is not, however green it came back.
            items.append(
                ReadinessEvidence(kind=REVIEW_VERDICT, provenance=tier, artifact=outcome.task_id)
            )
    return tuple(items)


def failure_cause(terminal_reason: str | None) -> str:
    """Classify a failed task's terminal reason.

    :param terminal_reason: The reason recorded at close.
    :returns: :data:`FAILED_BY_RUNNER_LOSS` when the store's reconciliation
        wrote it (the platform lost the runner), else
        :data:`FAILED_BY_ACCEPTANCE`.
    """
    reason = terminal_reason or ""
    if reason.startswith(RUNNER_LOSS_REASON_PREFIXES):
        return FAILED_BY_RUNNER_LOSS
    return FAILED_BY_ACCEPTANCE


@dataclass(frozen=True, slots=True)
class TaskCompletionReport:
    """Completion over a window of declared tasks.

    :param declared: Tasks declared in the window.
    :param open_by_state: Counts for tasks still open, keyed by state.
    :param closed_by_state: Counts for closed tasks, keyed by state.
    :param completion_rate: ``succeeded / closed``, or ``None`` when
        nothing closed. Deliberately not ``succeeded / declared``: work
        still running is not yet a failure, and counting it as one makes
        the number move whenever a window is cut mid-flight.
    :param succeeded_by_provenance: How each success was closed, keyed by
        the provenance tier of the check that closed it. A success with
        no recorded closing tier appears under ``"unrecorded"`` — it can
        only arise from a task closed outside the normal path, and
        hiding it would be the exact dishonesty this report exists to
        prevent.
    :param verified_successes: Successes closed on a platform-observed or
        human-attested check.
    :param asserted_successes: Successes closed on the agent's own word.
    :param verified_rate: ``verified_successes / succeeded``, or ``None``
        when nothing succeeded. **This is the number to read.** A high
        completion rate with a low verified rate describes a system that
        agrees with itself.
    :param manual_closed: Closed tasks whose criterion only a human could
        decide. Reported separately so the honest-but-unautomatable share
        of the work stays visible instead of being blamed on the machine.
    :param machine_checkable_closed: Closed tasks whose criterion a
        machine could in principle decide.
    :param failed_by_cause: Failed tasks split into those the platform
        caused (``runner_loss``) and those the work earned
        (``acceptance``). A failure rate that mixes the two blames the
        agent for the platform's outages.
    :param failed_by_class: The same failures split by whose failure the
        closing check actually recorded — ``product`` / ``environment`` /
        ``harness`` / ``external`` / ``unknown``, plus ``unclassified``
        for checks written before the taxonomy existed. ``acceptance``
        above says only "not a lost runner"; this says whether the work
        was wrong at all. A missing interpreter and a failing test land
        in one bucket there and must never land in one bucket here.
    :param stalled_open: Open tasks nothing has touched for longer than
        ``stalled_after_s``. Not a failure and not a verdict on the work
        — a count of work that is waiting for somebody to resume it.
    :param stalled_by_state: Those same tasks keyed by state. ``ready``
        and ``draft`` entries mean nobody is driving the task at all; a
        ``running`` entry means only that its state has not changed, so
        read it as "one long attempt or a runner nobody has asked about
        yet", never as "dead".
    :param oldest_open_idle_s: Seconds since the least recently touched
        open task changed, or ``None`` when nothing is open or the store
        recorded no timestamps. The number that says how long the oldest
        parked item has been waiting.
    :param stalled_after_s: The threshold the counts above used, echoed
        so a receipt can be recomputed from the same rows later.
    :param readiness_by_rung: Tasks keyed by the highest
        :mod:`~omnigent.orchestration.readiness_ladder` rung their record
        establishes. Six counts, so no single one of them can be read as
        "how done is this".
    :param readiness_established: Per rung, how many tasks reached at
        least that far. ``deployed`` and ``scenario_verified`` sit at
        ``0`` because a task record carries no such evidence at all —
        that zero is a statement about the platform's instrumentation,
        not about the work.
    :param readiness_rate: Deliberately ``None`` while the top rungs have
        no evidence. Never a substitute for ``completion_rate``, and
        never invented from the rungs below it.
    :param readiness_reason_codes: Why ``readiness_rate`` was withheld.
    """

    declared: int
    open_by_state: dict[str, int] = field(default_factory=dict)
    closed_by_state: dict[str, int] = field(default_factory=dict)
    completion_rate: float | None = None
    succeeded_by_provenance: dict[str, int] = field(default_factory=dict)
    verified_successes: int = 0
    asserted_successes: int = 0
    verified_rate: float | None = None
    manual_closed: int = 0
    machine_checkable_closed: int = 0
    failed_by_cause: dict[str, int] = field(default_factory=dict)
    failed_by_class: dict[str, int] = field(default_factory=dict)
    stalled_open: int = 0
    stalled_by_state: dict[str, int] = field(default_factory=dict)
    oldest_open_idle_s: int | None = None
    stalled_after_s: int = DEFAULT_STALLED_AFTER_S
    readiness_by_rung: dict[str, int] = field(default_factory=dict)
    readiness_established: dict[str, int] = field(default_factory=dict)
    readiness_rate: float | None = None
    readiness_reason_codes: tuple[str, ...] = ()

    @property
    def closed(self) -> int:
        """
        :returns: Total closed tasks in the window.
        """
        return sum(self.closed_by_state.values())

    @property
    def open(self) -> int:
        """
        :returns: Total tasks still open in the window.
        """
        return sum(self.open_by_state.values())


#: Key used when a succeeded task has no closing provenance on record.
UNRECORDED_PROVENANCE = "unrecorded"

#: Key used when a failed task's closing check carries no failure class —
#: every check written before the taxonomy existed. Kept separate from
#: ``unknown``: "nobody asked" and "asked and could not tell" are
#: different answers, and folding them together would make the taxonomy
#: look better the older the data is.
UNCLASSIFIED_FAILURE = "unclassified"


def build_report(
    outcomes: Sequence[TaskOutcome],
    *,
    now: int | None = None,
    stalled_after_s: int = DEFAULT_STALLED_AFTER_S,
) -> TaskCompletionReport:
    """Count a window of task outcomes.

    Pure apart from the clock, and that only when the caller omits it:
    pass ``now`` and the same rows always produce the same report, so a
    number in a receipt can be recomputed from the same query later.

    :param outcomes: Task outcomes, as read from the store.
    :param now: Wall clock in seconds used for the idle counts, or
        ``None`` to read it once here.
    :param stalled_after_s: Idle seconds after which an open task counts
        as stalled.
    :returns: The :class:`TaskCompletionReport` for those rows.
    """
    now = int(time.time()) if now is None else now
    open_by_state: dict[str, int] = {}
    closed_by_state: dict[str, int] = {}
    by_provenance: dict[str, int] = {}
    verified = 0
    asserted = 0
    manual_closed = 0
    machine_closed = 0
    failed_by_cause: dict[str, int] = {}
    failed_by_class: dict[str, int] = {}
    stalled_by_state: dict[str, int] = {}
    stalled_open = 0
    oldest_open_idle_s: int | None = None

    for outcome in outcomes:
        if outcome.state in TERMINAL_STATES:
            closed_by_state[outcome.state] = closed_by_state.get(outcome.state, 0) + 1
            if outcome.machine_checkable:
                machine_closed += 1
            else:
                manual_closed += 1
            if outcome.state == FAILED:
                cause = failure_cause(outcome.terminal_reason)
                failed_by_cause[cause] = failed_by_cause.get(cause, 0) + 1
                failure_class = outcome.failure_class or UNCLASSIFIED_FAILURE
                failed_by_class[failure_class] = failed_by_class.get(failure_class, 0) + 1
        else:
            open_by_state[outcome.state] = open_by_state.get(outcome.state, 0) + 1
            # A store that records no timestamp cannot be called idle: an
            # unknown age is left out of both counts rather than guessed
            # at zero, which would silently under-report parked work.
            touched = outcome.updated_at or outcome.created_at
            if touched:
                idle = max(0, now - touched)
                if oldest_open_idle_s is None or idle > oldest_open_idle_s:
                    oldest_open_idle_s = idle
                if idle >= stalled_after_s:
                    stalled_open += 1
                    stalled_by_state[outcome.state] = stalled_by_state.get(outcome.state, 0) + 1

        if outcome.state != SUCCEEDED:
            continue
        tier = outcome.closing_provenance or UNRECORDED_PROVENANCE
        by_provenance[tier] = by_provenance.get(tier, 0) + 1
        if tier in _INDEPENDENT_TIERS:
            verified += 1
        elif tier == PROVENANCE_AGENT_REPORTED:
            asserted += 1

    succeeded = closed_by_state.get(SUCCEEDED, 0)
    closed = sum(closed_by_state.values())
    ladder: LadderSummary = summarize([readiness_evidence(outcome) for outcome in outcomes])
    return TaskCompletionReport(
        declared=len(outcomes),
        open_by_state=open_by_state,
        closed_by_state=closed_by_state,
        completion_rate=(succeeded / closed) if closed else None,
        succeeded_by_provenance=by_provenance,
        verified_successes=verified,
        asserted_successes=asserted,
        verified_rate=(verified / succeeded) if succeeded else None,
        manual_closed=manual_closed,
        machine_checkable_closed=machine_closed,
        failed_by_cause=failed_by_cause,
        failed_by_class=failed_by_class,
        stalled_open=stalled_open,
        stalled_by_state=stalled_by_state,
        oldest_open_idle_s=oldest_open_idle_s,
        stalled_after_s=stalled_after_s,
        readiness_by_rung=dict(ladder.by_highest_rung),
        readiness_established=dict(ladder.established_counts),
        readiness_rate=ladder.readiness_rate,
        readiness_reason_codes=ladder.reason_codes,
    )


def _percent(value: float | None) -> str:
    """Render a rate for humans, refusing to invent one.

    :param value: A rate in ``[0, 1]``, or ``None`` when undefined.
    :returns: ``"61.4%"``, or ``"n/a"`` when there was nothing to divide
        by. ``0%`` and "no data" are different answers and must not
        render the same.
    """
    return "n/a" if value is None else f"{value * 100:.1f}%"


def _age(seconds: int | None) -> str:
    """Render an idle age for humans, refusing to invent one.

    :param seconds: Idle seconds, or ``None`` when nothing is open.
    :returns: ``"48m"`` / ``"13h"`` / ``"2d 3h"``, or ``"n/a"``. "Nothing
        is open" and "everything is fresh" are different answers and must
        not render the same.
    """
    if seconds is None:
        return "n/a"
    days, hours = seconds // 86_400, seconds // 3600
    if days:
        return f"{days}d {hours - days * 24}h"
    return f"{hours}h" if hours else f"{seconds // 60}m"


def _rung_counts(established: dict[str, int]) -> str:
    """Render the per-rung counts in ladder order.

    :param established: Counts keyed by rung.
    :returns: ``"written=4 tests_passed=3 …"``, ladder order preserved so
        the shape of the drop-off is visible at a glance.
    """
    return " ".join(f"{rung}={established.get(rung, 0)}" for rung in RUNGS)


def _unevidenced_rungs(established: dict[str, int]) -> str:
    """Name the rungs nothing in the window speaks to at all.

    :param established: Counts keyed by rung.
    :returns: A plain sentence naming every rung at zero, or a statement
        that each rung has something behind it. Said out loud because a
        missing line reads as "fine" and a zero in a table reads as
        "failed"; neither is what an absent observation channel means.
    """
    empty = [rung for rung in RUNGS if not established.get(rung, 0)]
    if not empty:
        return "every rung has evidence behind it"
    return ", ".join(f"{rung}: no evidence" for rung in empty)


def render_text(report: TaskCompletionReport) -> str:
    """Render a report as plain text.

    :param report: The report to render.
    :returns: A short block naming the completion rate and, beneath it,
        what the successes actually rest on.
    """
    lines = [
        f"declared      {report.declared}",
        f"open          {report.open}  {dict(sorted(report.open_by_state.items()))}",
        f"closed        {report.closed}  {dict(sorted(report.closed_by_state.items()))}",
        f"completion    {_percent(report.completion_rate)}"
        f"  ({report.closed_by_state.get(SUCCEEDED, 0)} succeeded"
        f" / {report.closed_by_state.get(FAILED, 0)} failed"
        f" / {report.closed_by_state.get(ABANDONED, 0)} abandoned)",
        "",
        f"verified      {_percent(report.verified_rate)}"
        f"  ({report.verified_successes} of {report.closed_by_state.get(SUCCEEDED, 0)}"
        " successes rest on a platform observation or a human verdict)",
        f"asserted      {report.asserted_successes}  (closed on the agent's own report)",
        f"by tier       {dict(sorted(report.succeeded_by_provenance.items()))}",
        "",
        f"criterion     {report.machine_checkable_closed} closed machine-checkable,"
        f" {report.manual_closed} human-decided",
        f"failed by     {dict(sorted(report.failed_by_cause.items()))}"
        "  (runner_loss = the platform lost the runner; acceptance = the work)",
        f"failed class  {dict(sorted(report.failed_by_class.items()))}"
        "  (product = the work; environment/harness/external = not the work;"
        " unclassified = recorded before the taxonomy)",
        "",
        f"stalled       {report.stalled_open} of {report.open} open untouched for"
        f" {report.stalled_after_s // 3600}h+"
        f"  {dict(sorted(report.stalled_by_state.items()))}",
        f"oldest open   {_age(report.oldest_open_idle_s)} since its last change",
        "",
        f"readiness     {_rung_counts(report.readiness_established)}"
        "  (tasks whose record reaches at least that rung)",
        f"              {_unevidenced_rungs(report.readiness_established)}",
        f"readiness %   {_percent(report.readiness_rate)}"
        f"  {list(report.readiness_reason_codes)}"
        "  — completion above is not readiness",
    ]
    return "\n".join(lines)


def to_dict(report: TaskCompletionReport) -> dict[str, object]:
    """Render a report as a JSON-serializable mapping.

    :param report: The report to render.
    :returns: A mapping suitable for ``json.dumps``.
    """
    return {
        "declared": report.declared,
        "open": report.open,
        "open_by_state": dict(sorted(report.open_by_state.items())),
        "closed": report.closed,
        "closed_by_state": dict(sorted(report.closed_by_state.items())),
        "completion_rate": report.completion_rate,
        "succeeded_by_provenance": dict(sorted(report.succeeded_by_provenance.items())),
        "verified_successes": report.verified_successes,
        "platform_verified_successes": report.succeeded_by_provenance.get(
            PROVENANCE_PLATFORM_OBSERVED, 0
        ),
        "human_attested_successes": report.succeeded_by_provenance.get(
            PROVENANCE_HUMAN_ATTESTED, 0
        ),
        "platform_verified_rate": (
            report.succeeded_by_provenance.get(PROVENANCE_PLATFORM_OBSERVED, 0)
            / report.closed_by_state[SUCCEEDED]
            if report.closed_by_state.get(SUCCEEDED)
            else None
        ),
        "asserted_successes": report.asserted_successes,
        "verified_rate": report.verified_rate,
        "machine_checkable_closed": report.machine_checkable_closed,
        "manual_closed": report.manual_closed,
        "failed_by_cause": dict(sorted(report.failed_by_cause.items())),
        "stalled_open": report.stalled_open,
        "stalled_by_state": dict(sorted(report.stalled_by_state.items())),
        "oldest_open_idle_s": report.oldest_open_idle_s,
        "stalled_after_s": report.stalled_after_s,
        "readiness_by_rung": dict(report.readiness_by_rung),
        "readiness_established": dict(report.readiness_established),
        "readiness_rate": report.readiness_rate,
        "readiness_reason_codes": list(report.readiness_reason_codes),
    }
