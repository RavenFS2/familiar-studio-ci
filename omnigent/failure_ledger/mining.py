"""
Pure failure mining: raw records in, deduplicated digest out.

This is the arithmetic half of the ledger — no filesystem, no database,
no clock of its own. It turns a stream of raw failure records into
observations (each carrying both the classifier's verdict and the
pattern layer's read) and folds those into one entry per failure class,
with a count, a first/last seen window, and a confidence tier.

The count is the product. A single failure is an anecdote; the same
normalized failure twenty-five times is a standing defect with an owner.
Everything here exists to make that difference legible.

Time is passed in, never read: :func:`digest` and :func:`prune` take
``now`` as an argument so the same inputs always produce the same
output and tests need no clock patching.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace

from omnigent.failure_ledger.normalization import failure_fingerprint, normalize_message
from omnigent.failure_ledger.patterns import PatternMatch, match_pattern
from omnigent.runtime.failure_classification import FailureNature, classify_failure

# ── Confidence tiers ─────────────────────────────────────────────

#: Seen once. Could be a one-off; not yet evidence of anything.
CONFIDENCE_SINGLE = "single"
#: Seen a few times. A pattern is forming but the sample is thin.
CONFIDENCE_EMERGING = "emerging"
#: Seen enough times that recurrence is the expectation, not the
#: surprise. This is the tier a self-improvement proposal may cite.
CONFIDENCE_ESTABLISHED = "established"

#: Lower bound (inclusive) for :data:`CONFIDENCE_EMERGING`.
EMERGING_AT = 2
#: Lower bound (inclusive) for :data:`CONFIDENCE_ESTABLISHED`.
ESTABLISHED_AT = 5

#: How many distinct origins to keep per entry. The origin is provenance
#: for a human going back to the transcript; the full list would grow
#: without bound and add nothing after the first few.
MAX_ORIGIN_SAMPLES = 5


def confidence_for(count: int) -> str:
    """Map an occurrence count to its confidence tier.

    :param count: Number of observations folded into one entry; must be
        a positive non-bool int.
    :returns: One of the ``CONFIDENCE_*`` constants.
    """
    if isinstance(count, bool) or not isinstance(count, int):
        raise TypeError("count is not an int")
    if count < 1:
        raise ValueError("count is below one")
    if count >= ESTABLISHED_AT:
        return CONFIDENCE_ESTABLISHED
    if count >= EMERGING_AT:
        return CONFIDENCE_EMERGING
    return CONFIDENCE_SINGLE


# ── Records ──────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class RawFailure:
    """One failure record as a source yields it.

    :param source: The record's ``source`` field, e.g. ``"execution"``.
    :param code: The record's ``code`` field. For conversation-store
        records this is an exception class name (``"RuntimeError"``),
        not an ``ErrorCode`` — see :mod:`omnigent.failure_ledger.sources`.
    :param message: The raw human-readable message.
    :param occurred_at: Unix timestamp in seconds.
    :param origin: Where this record came from, for provenance, e.g.
        ``"chat.db:resp_1a2b"`` or ``"junit:tests/x.py::test_y"``.
    """

    source: str
    code: str
    message: str
    occurred_at: int
    origin: str


@dataclass(frozen=True, slots=True)
class Observation:
    """One mined failure, with both verdicts recorded side by side.

    :param fingerprint: Stable identity of the failure class.
    :param classified_nature: What
        :func:`~omnigent.runtime.failure_classification.classify_failure`
        said, given only what survived into storage. Frequently
        ``"unknown"`` — that is a measurement of the durable record's
        poverty, not a defect of this module.
    :param pattern_key: Matching grounded pattern, ``""`` if none.
    :param surface: Attributed surface, or ``"unattributed"``.
    :param retry: Retry disposition from the pattern layer.
    :param nature_hint: The pattern layer's nature, when one of the
        four buckets honestly fits; ``None`` otherwise. Never replaces
        ``classified_nature``.
    """

    fingerprint: str
    source: str
    code: str
    normalized_message: str
    sample_message: str
    occurred_at: int
    origin: str
    classified_nature: str
    pattern_key: str
    surface: str
    retry: str
    nature_hint: str | None


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    """One failure class, folded across every observation of it.

    :param count: How many observations folded in.
    :param first_seen: Earliest ``occurred_at``.
    :param last_seen: Latest ``occurred_at``.
    :param confidence: Tier derived from ``count``.
    :param classified_natures: ``(nature, count)`` pairs, descending by
        count then name. Kept as a distribution rather than a single
        value because one failure class can reach storage through more
        than one path.
    :param origins: Up to :data:`MAX_ORIGIN_SAMPLES` provenance
        pointers, oldest first.
    """

    fingerprint: str
    source: str
    code: str
    normalized_message: str
    sample_message: str
    count: int
    first_seen: int
    last_seen: int
    confidence: str
    pattern_key: str
    surface: str
    retry: str
    nature_hint: str | None
    classified_natures: tuple[tuple[str, int], ...] = ()
    origins: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "classified_natures", tuple(self.classified_natures))
        object.__setattr__(self, "origins", tuple(self.origins))


@dataclass(frozen=True, slots=True)
class LedgerDigest:
    """The folded view over a set of observations.

    :param entries: One per failure class, ordered by count descending,
        then by ``last_seen`` descending, then fingerprint — so the
        loudest standing problem is first and the order is total.
    :param observation_count: Observations folded in.
    :param window_start: Earliest ``occurred_at``, ``None`` when empty.
    :param window_end: Latest ``occurred_at``, ``None`` when empty.
    :param unattributed_count: Observations no grounded pattern matched.
        A rising number here means the pattern set has fallen behind
        reality and needs a new entry, not that the failures are benign.
    :param classifier_unknown_count: Observations the in-process
        classifier could not name. Reported on purpose: it is the size
        of the gap between what the runtime knows and what storage keeps.
    """

    entries: tuple[LedgerEntry, ...] = ()
    observation_count: int = 0
    window_start: int | None = None
    window_end: int | None = None
    unattributed_count: int = 0
    classifier_unknown_count: int = 0
    natures: tuple[tuple[str, int], ...] = field(default_factory=tuple)
    surfaces: tuple[tuple[str, int], ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        object.__setattr__(self, "entries", tuple(self.entries))
        object.__setattr__(self, "natures", tuple(self.natures))
        object.__setattr__(self, "surfaces", tuple(self.surfaces))


# ── Mining ───────────────────────────────────────────────────────


def disambiguate_origins(raws: Sequence[RawFailure]) -> tuple[RawFailure, ...]:
    """Make each record in one source read distinguishable.

    An observation's identity spans its failure class, the second it
    happened and its origin, so two genuine occurrences that agree on
    all three would dedupe down to one and be undercounted. A source
    that can yield such a pair — several error items under one response
    id, two identical assertions in one test case — hands its records
    here and the repeats get an ``#n`` suffix on the origin.

    The first occurrence is left untouched, so ids already written to a
    ledger keep their value and a re-mine still appends nothing.

    :param raws: One source's records, in the order the source yields
        them. That order must be stable across reads, or a re-mine would
        number the repeats differently.
    :returns: The same records, repeats renamed.
    """
    seen: Counter[tuple[str, str, str, int, str]] = Counter()
    disambiguated: list[RawFailure] = []
    for raw in raws:
        key = (raw.source, raw.code, raw.message, raw.occurred_at, raw.origin)
        seen[key] += 1
        occurrence = seen[key]
        if occurrence == 1:
            disambiguated.append(raw)
            continue
        disambiguated.append(replace(raw, origin=f"{raw.origin}#{occurrence}"))
    return tuple(disambiguated)


def observe(raw: RawFailure) -> Observation:
    """Mine one raw record into an observation.

    Calls the platform's own
    :func:`~omnigent.runtime.failure_classification.classify_failure`
    with exactly what survived into storage — the error code and a
    context carrying the record's source — and records its verdict
    verbatim. No signal is invented to make the classifier look better:
    if the durable record cannot support a classification, the
    observation says ``unknown``.

    :param raw: The source-yielded record.
    :returns: The mined :class:`Observation`.
    """
    if not isinstance(raw.occurred_at, int) or isinstance(raw.occurred_at, bool):
        raise TypeError("occurred_at is not an int")
    normalized = normalize_message(raw.message)
    nature: FailureNature = classify_failure(
        error_code=raw.code or None,
        exception=None,
        context={"source": raw.source},
    )
    matched: PatternMatch = match_pattern(normalized)
    return Observation(
        fingerprint=failure_fingerprint(
            source=raw.source, code=raw.code, normalized_message=normalized
        ),
        source=raw.source,
        code=raw.code,
        normalized_message=normalized,
        sample_message=raw.message,
        occurred_at=raw.occurred_at,
        origin=raw.origin,
        classified_nature=nature.value,
        pattern_key=matched.key,
        surface=matched.surface,
        retry=matched.retry,
        nature_hint=None if matched.nature_hint is None else matched.nature_hint.value,
    )


def fold(observations: Iterable[Observation]) -> tuple[LedgerEntry, ...]:
    """Fold observations into one entry per failure class.

    :param observations: Any iterable of observations, in any order.
    :returns: Entries ordered by count descending, then ``last_seen``
        descending, then fingerprint — a total order, so two runs over
        the same data produce byte-identical reports.
    """
    grouped: dict[str, list[Observation]] = {}
    for item in observations:
        grouped.setdefault(item.fingerprint, []).append(item)

    entries: list[LedgerEntry] = []
    for fingerprint, group in grouped.items():
        ordered = sorted(group, key=lambda obs: (obs.occurred_at, obs.origin))
        natures = Counter(obs.classified_nature for obs in ordered)
        first = ordered[0]
        entries.append(
            LedgerEntry(
                fingerprint=fingerprint,
                source=first.source,
                code=first.code,
                normalized_message=first.normalized_message,
                # The oldest raw message is the sample: it is the one a
                # reader can still find in the transcript.
                sample_message=first.sample_message,
                count=len(ordered),
                first_seen=ordered[0].occurred_at,
                last_seen=ordered[-1].occurred_at,
                confidence=confidence_for(len(ordered)),
                pattern_key=first.pattern_key,
                surface=first.surface,
                retry=first.retry,
                nature_hint=first.nature_hint,
                classified_natures=tuple(
                    sorted(natures.items(), key=lambda pair: (-pair[1], pair[0]))
                ),
                origins=tuple(obs.origin for obs in ordered[:MAX_ORIGIN_SAMPLES]),
            )
        )
    entries.sort(key=lambda entry: (-entry.count, -entry.last_seen, entry.fingerprint))
    return tuple(entries)


def digest(observations: Sequence[Observation]) -> LedgerDigest:
    """Fold observations and summarize them.

    :param observations: The observations to summarize.
    :returns: A :class:`LedgerDigest`. An empty input yields an empty
        digest with ``None`` window bounds rather than a fabricated
        zero-width window.
    """
    entries = fold(observations)
    if not observations:
        return LedgerDigest()
    natures = Counter(obs.classified_nature for obs in observations)
    surfaces = Counter(obs.surface for obs in observations)
    return LedgerDigest(
        entries=entries,
        observation_count=len(observations),
        window_start=min(obs.occurred_at for obs in observations),
        window_end=max(obs.occurred_at for obs in observations),
        unattributed_count=sum(1 for obs in observations if not obs.pattern_key),
        classifier_unknown_count=natures.get(FailureNature.UNKNOWN.value, 0),
        natures=tuple(sorted(natures.items(), key=lambda pair: (-pair[1], pair[0]))),
        surfaces=tuple(sorted(surfaces.items(), key=lambda pair: (-pair[1], pair[0]))),
    )


def prune(
    entries: Sequence[LedgerEntry],
    *,
    now: int,
    max_age_seconds: int | None = None,
    min_count: int = 1,
) -> tuple[LedgerEntry, ...]:
    """Filter a folded view for reporting.

    Pruning is a *reporting* filter, never a deletion: the observation
    log this view was folded from is append-only and untouched by this
    call. A pruned entry can come back the moment it recurs, which is
    the behaviour you want — an old failure that returns is news.

    Age is measured from ``last_seen``, not ``first_seen``: a failure
    class first seen months ago but still firing today is current.

    :param entries: A folded view.
    :param now: Reference timestamp in seconds, supplied by the caller.
    :param max_age_seconds: Drop entries whose ``last_seen`` is older
        than this. ``None`` keeps every age.
    :param min_count: Drop entries seen fewer times than this.
    :returns: The surviving entries, order preserved.
    """
    if isinstance(now, bool) or not isinstance(now, int):
        raise TypeError("now is not an int")
    if isinstance(min_count, bool) or not isinstance(min_count, int):
        raise TypeError("min_count is not an int")
    if min_count < 1:
        raise ValueError("min_count is below one")
    if max_age_seconds is not None:
        if isinstance(max_age_seconds, bool) or not isinstance(max_age_seconds, int):
            raise TypeError("max_age_seconds is not an int")
        if max_age_seconds < 0:
            raise ValueError("max_age_seconds is negative")

    kept: list[LedgerEntry] = []
    for entry in entries:
        if entry.count < min_count:
            continue
        if max_age_seconds is not None and (now - entry.last_seen) > max_age_seconds:
            continue
        kept.append(entry)
    return tuple(kept)
