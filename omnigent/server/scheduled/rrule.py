"""RRULE (RFC 5545) next-fire computation and interval validator.

A thin wrapper over :mod:`dateutil.rrule` for the scheduled-task scheduler.
A trigger is an RFC 5545 recurrence rule string — e.g. ``"FREQ=HOURLY"`` or
``"FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=9;BYMINUTE=0"`` — evaluated in a
caller-supplied IANA timezone so a preset such as "Daily at 9:00 AM" fires at
09:00 local wall-clock.

The rule is anchored at midnight of a stable reference day (localized to the
task timezone), so occurrence phase is deterministic: an hourly rule fires on
the hour, a daily rule at its ``BYHOUR``/``BYMINUTE``, and ``INTERVAL>1``
rules retain the same phase across timer re-arms and restarts. :func:`validate_rrule`
additionally enforces a minimum interval (:data:`MIN_INTERVAL_SECONDS`) and
rejects rules that never fire or fire only once within the search window — each
fire spawns a real agent session, so a runaway cadence is expensive.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol, cast
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr  # type: ignore[import-untyped]

# Reject anything more frequent than this. Each fire spawns a real agent
# session, so a tight cadence gets expensive fast. One hour is the tightest
# cadence we allow: hourly is a useful ceiling with a hard bound on runaway cost.
MIN_INTERVAL_SECONDS = 60 * 60

_UTC = ZoneInfo("UTC")

# Fixed anchor for the interval check. Using a constant UTC instant (rather
# than ``datetime.now``) makes validation deterministic — the same rule always
# passes or fails regardless of when it runs. UTC has no DST, so folds can't
# perturb the sampled gaps. The anchor is a leap year (Jan 1, 2016) so a rule
# pinned to Feb 29 still reaches an occurrence within the search horizon.
_INTERVAL_ANCHOR = datetime(2016, 1, 1, tzinfo=_UTC)

# How far past the anchor to sample consecutive fires when measuring the
# minimum interval. A sub-floor gap can only occur between minute- or
# hour-adjacent fires, both of which recur within an hour, so a 25-hour span is
# guaranteed to contain any tight pair a sub-hourly cadence can produce.
_INTERVAL_WINDOW = timedelta(hours=25)

# Hard cap on how many occurrences the validator pulls from the (lazily
# generated) rule. ``dateutil`` generates on demand, so the window bound
# normally stops the walk first; this backstops the minute-cadence case, where
# 25 hours is ~1500 occurrences, against an unbounded pull.
_MAX_SAMPLE_OCCURRENCES = 2000


class RRuleValidationError(ValueError):
    """Raised when an RRULE string is malformed or violates a scheduler rule."""


class _ParsedRRule(Protocol):
    def after(self, dt: datetime, inc: bool = False) -> datetime | None:
        raise NotImplementedError

    def before(self, dt: datetime, inc: bool = False) -> datetime | None:
        raise NotImplementedError

    def __iter__(self) -> Iterator[datetime]:
        raise NotImplementedError


def _anchor_dtstart(reference: datetime, tz: ZoneInfo) -> datetime:
    """Localize ``reference`` to ``tz`` and return midnight of that local day.

    Anchoring at midnight gives occurrences a deterministic phase regardless of
    the instant we happen to query at: an hourly rule lands on the hour and a
    daily rule at its ``BYHOUR``/``BYMINUTE``.

    ``INTERVAL>1`` recurrences count active periods relative to ``dtstart``.
    Callers that repeatedly query one persisted schedule must therefore pass
    the same stable reference (the scheduler uses the task's ``created_at``),
    rather than re-anchoring at each query or lookback boundary.
    """
    local = reference.astimezone(tz)
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


def _recent_phase_equivalent_anchor(
    rule_str: str,
    schedule_anchor: datetime,
    toward: datetime,
    tz: ZoneInfo,
) -> datetime:
    """Advance an old unbounded anchor near ``toward`` without changing phase.

    ``dateutil.rrule.before`` and ``after`` enumerate from ``dtstart``. Walking
    an hourly task from a years-old creation time makes startup proportional to
    task age. For second-through-week recurrences, shifting ``dtstart`` by a
    whole multiple of ``INTERVAL`` preserves the recurrence phase while making
    the subsequent walk bounded. Bounded ``COUNT``/``UNTIL`` rules retain their
    original anchor because shifting it would change exhaustion semantics;
    monthly/yearly rules are already cheap and have calendar edge cases that
    are safer left to dateutil.
    """
    original = _anchor_dtstart(schedule_anchor, tz)
    target = toward.astimezone(tz)
    if target <= original:
        return original

    normalized = rule_str.strip().upper()
    if "\n" in normalized or "\r" in normalized:
        return original
    if normalized.startswith("RRULE:"):
        normalized = normalized.removeprefix("RRULE:")
    try:
        parts = dict(segment.split("=", 1) for segment in normalized.split(";"))
        if "COUNT" in parts or "UNTIL" in parts:
            return original
        interval = int(parts.get("INTERVAL", "1"))
        seconds_per_period = {
            "SECONDLY": 1,
            "MINUTELY": 60,
            "HOURLY": 60 * 60,
            "DAILY": 24 * 60 * 60,
            "WEEKLY": 7 * 24 * 60 * 60,
        }.get(parts["FREQ"])
        if interval <= 0 or seconds_per_period is None:
            return original
    except (KeyError, TypeError, ValueError):
        return original

    # Compare local wall times so DST offset changes do not shift an hourly or
    # daily rule's phase. ZoneInfo arithmetic on the anchored result then keeps
    # the task timezone attached to the recent equivalent dtstart.
    wall_elapsed = target.replace(tzinfo=None) - original.replace(tzinfo=None)
    elapsed_periods = int(wall_elapsed.total_seconds() // seconds_per_period)
    intervals = elapsed_periods // interval
    if intervals <= 0:
        return original
    return original + timedelta(seconds=intervals * interval * seconds_per_period)


def get_next_fire_time(
    rule_str: str,
    after: datetime,
    tz: ZoneInfo,
    *,
    schedule_anchor: datetime | None = None,
) -> datetime | None:
    """Compute the next fire strictly after ``after``, evaluated in ``tz``.

    The rule is anchored at midnight of ``schedule_anchor``'s local day when
    supplied, otherwise at ``after``'s local day for backwards compatibility.
    Persisted schedules must supply the same anchor on every query so interval
    rules retain their phase. The returned datetime is timezone-aware in
    ``tz``. Returns ``None`` when the rule is exhausted.

    :param rule_str: An RFC 5545 recurrence rule, e.g. ``"FREQ=DAILY;BYHOUR=9"``.
    :param after: The instant to search after (any tz-aware datetime).
    :param tz: The IANA timezone occurrences are evaluated in.
    :param schedule_anchor: Stable reference instant for the recurrence phase.
    :returns: The next fire as a tz-aware datetime, or ``None`` if the rule has
        no further occurrences.
    :raises RRuleValidationError: If ``rule_str`` is malformed.
    """
    dtstart = _recent_phase_equivalent_anchor(
        rule_str,
        schedule_anchor or after,
        after,
        tz,
    )
    rule = _parse(rule_str, dtstart)
    # `rule.after` compares in dtstart's timezone, so localize `after` too. A
    # spring-forward "imaginary" wall time maps to some instant via zoneinfo and
    # a fall-back duplicated time picks the earlier of the two; both are
    # acceptable at an hourly floor — the schedule slips by at most an hour
    # across a DST edge.
    return rule.after(after.astimezone(tz), inc=False)


def get_previous_fire_time(
    rule_str: str,
    at_or_before: datetime,
    tz: ZoneInfo,
    *,
    lookback: timedelta,
) -> datetime | None:
    """Compute the most recent fire at or before ``at_or_before``.

    The search is bounded: the rule is anchored at midnight of the local day
    of ``at_or_before - lookback``, so occurrences earlier than that midnight
    do not exist for this query (the effective window is ``lookback`` rounded
    down to a local midnight). Used by the scheduler's boot-time catch-up and
    by the API's missed-fire visibility — both only care about the recent
    past, and the bound keeps a sparse rule from walking years of occurrences.

    Inclusive on the instant: a fire scheduled exactly at ``at_or_before``
    counts (a slot that never dispatched is still a missed slot).

    :param rule_str: An RFC 5545 recurrence rule, e.g. ``"FREQ=DAILY;BYHOUR=9"``.
    :param at_or_before: The instant to search at-or-before (tz-aware).
    :param tz: The IANA timezone occurrences are evaluated in.
    :param lookback: How far back the search window extends.
    :returns: The most recent fire inside the window as a tz-aware datetime,
        or ``None`` when the window holds no occurrence.
    :raises RRuleValidationError: If ``rule_str`` is malformed.
    """
    dtstart = _anchor_dtstart(at_or_before - lookback, tz)
    rule = _parse(rule_str, dtstart)
    return rule.before(at_or_before.astimezone(tz), inc=True)


@dataclass(frozen=True)
class RRuleTrigger:
    """A validated RRULE string that can compute its next fire."""

    rule: str

    def next_fire_after(
        self,
        after: datetime,
        tz: ZoneInfo,
        *,
        schedule_anchor: datetime | None = None,
    ) -> datetime | None:
        """Return the next fire strictly after ``after`` in ``tz``.

        :param after: The instant to search after (tz-aware).
        :param tz: The timezone occurrences are evaluated in.
        :param schedule_anchor: Stable reference instant for recurrence phase.
        :returns: The next fire, or ``None`` if the rule is exhausted.
        """
        return get_next_fire_time(self.rule, after, tz, schedule_anchor=schedule_anchor)

    def previous_fire_at_or_before(
        self,
        at_or_before: datetime,
        tz: ZoneInfo,
        *,
        lookback: timedelta,
        schedule_anchor: datetime | None = None,
    ) -> datetime | None:
        """Return the latest occurrence inside a bounded recent window.

        ``schedule_anchor`` must match the anchor used for forward lookup;
        otherwise an ``INTERVAL>1`` rule can fabricate a different phase.
        """
        dtstart = _recent_phase_equivalent_anchor(
            self.rule,
            schedule_anchor or at_or_before - lookback,
            at_or_before - lookback,
            tz,
        )
        rule = _parse(self.rule, dtstart)
        return rule.before(at_or_before.astimezone(tz), inc=True)


def _parse(rule_str: str, dtstart: datetime) -> _ParsedRRule:
    """Parse an RRULE string anchored at ``dtstart``, normalizing errors.

    :raises RRuleValidationError: On any malformed input ``dateutil`` rejects.
    """
    try:
        return cast(_ParsedRRule, rrulestr(rule_str, dtstart=dtstart))
    except (ValueError, TypeError) as exc:
        raise RRuleValidationError(f"Invalid RRULE {rule_str!r}: {exc}") from exc


def validate_rrule(rule_str: str, tz: ZoneInfo | None = None) -> RRuleTrigger:  # noqa: ARG001
    """Parse and validate an RRULE string for use as a recurring trigger.

    Beyond syntax, enforces that the rule (a) fires at least twice within the
    search window and (b) has a minimum gap of at least
    :data:`MIN_INTERVAL_SECONDS` between *any* two consecutive fires.

    The interval check samples fires from a fixed UTC anchor, so the verdict is
    deterministic (independent of the wall-clock instant it runs at) and immune
    to DST folds.

    :param rule_str: The RFC 5545 recurrence rule string.
    :param tz: Accepted for API compatibility but not used by the interval
        check, which is timezone-agnostic for the cadences we allow.
    :returns: An :class:`RRuleTrigger`.
    :raises RRuleValidationError: On bad syntax, never-fires, fires-once, or a
        sub-minimum interval.
    """
    rule = _parse(rule_str, _INTERVAL_ANCHOR)

    # Pull consecutive occurrences from the fixed anchor, bounded by the sample
    # window (and a hard count cap) so a lazily-generated rule can't walk
    # forever. Track the tightest gap across every consecutive pair, not just
    # the first: an irregular cadence can hide its sub-floor pair mid-window.
    prev: datetime | None = None
    window_end: datetime | None = None
    min_gap = float("inf")
    count = 0
    for occ in rule:
        count += 1
        if prev is None:
            window_end = occ + _INTERVAL_WINDOW
            prev = occ
            continue
        min_gap = min(min_gap, (occ - prev).total_seconds())
        prev = occ
        assert window_end is not None
        if occ >= window_end or count >= _MAX_SAMPLE_OCCURRENCES:
            break

    if count == 0:
        raise RRuleValidationError("RRULE never fires")
    if count == 1:
        raise RRuleValidationError("RRULE fires only once")
    if min_gap < MIN_INTERVAL_SECONDS:
        raise RRuleValidationError(
            f"Minimum interval is {MIN_INTERVAL_SECONDS // 60} minutes "
            f"(this rule fires every {int(min_gap)}s)"
        )
    return RRuleTrigger(rule=rule_str)
