"""
Message normalization and stable failure fingerprints.

A durable failure record in this platform carries only
``{source, code, message}`` (see :mod:`omnigent.failure_ledger.sources`),
so the message text *is* the signal. Deduplicating on it raw does not
work: the single most frequent real failure on this host is

    inner executor error: You've hit your session limit · resets 6:10pm (UTC)

and it appears with a different reset clock every time. Raw text
dedupe turns one recurring quota wall into two dozen unrelated
one-off failures, which is exactly backwards — the count is the
finding.

So the fingerprint is taken over a *normalized* message: volatile spans
are replaced by stable placeholders before hashing.

Which spans are normalized is deliberately narrow and grounded in
messages actually observed in this platform's own conversation stores,
never in a general "scrub everything numeric" rule. That distinction
matters: the Codex native failures carry ``{'code': -32600, ...}``, and
``-32600`` is a JSON-RPC error code — a signal, not noise. Blanket
integer scrubbing would merge distinct protocol faults into one entry
and destroy the very thing a reader needs. Only the classes below are
touched, and each one names the observation it came from.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

#: Cap for the normalized form. Long messages embed payload tails that
#: differ per call; the head carries the identity.
MAX_NORMALIZED_CHARS = 240

# Domain separator: bumping it is a deliberate, breaking change to
# fingerprint identity (every entry re-keys).
_FINGERPRINT_DOMAIN = "omnigent.failure_ledger.fingerprint.v1"


@dataclass(frozen=True, slots=True)
class _Rule:
    """One normalization rule and the observation that justifies it."""

    name: str
    pattern: re.Pattern[str]
    replacement: str
    grounded_in: str


#: Ordered normalization rules. Order matters: the more specific span
#: must be consumed before a broader rule can eat part of it.
_RULES: tuple[_Rule, ...] = (
    _Rule(
        name="iso_timestamp",
        pattern=re.compile(
            r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
        ),
        replacement="<timestamp>",
        grounded_in="run/receipt references stamped with an absolute time",
    ),
    _Rule(
        name="clock_time",
        pattern=re.compile(r"\b\d{1,2}:\d{2}\s*(?:[ap]m)?\b", re.IGNORECASE),
        replacement="<time>",
        grounded_in=(
            '"You\'ve hit your session limit · resets 6:10pm (UTC)" — 25 of 59 observed '
            "failures differ only here"
        ),
    ),
    _Rule(
        name="hex_digest",
        pattern=re.compile(r"\b[0-9a-f]{16,64}\b", re.IGNORECASE),
        replacement="<digest>",
        grounded_in="candidate/target digests and git SHAs quoted in harness errors",
    ),
    _Rule(
        name="uuid",
        pattern=re.compile(
            r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE
        ),
        replacement="<uuid>",
        grounded_in="session ids quoted in dispatch failures",
    ),
    _Rule(
        name="prefixed_id",
        pattern=re.compile(r"\b(?:resp|conv|ses|run|task|msg)_[0-9a-zA-Z]{6,}\b"),
        replacement="<id>",
        grounded_in="response ids such as resp_fbedee9942eb41bf90cf26d3",
    ),
    _Rule(
        name="selected_model",
        pattern=re.compile(r"(selected model )\([^)]{1,80}\)", re.IGNORECASE),
        replacement=r"\1(<model>)",
        grounded_in=(
            '"There\'s an issue with the selected model (<a coding model>)" — three observed '
            "failures differ only in the model id, so raw text split one misconfiguration "
            "into three classes; the concrete ids survive in sample_message and origins"
        ),
    ),
    _Rule(
        name="windows_path",
        pattern=re.compile(r"\b[A-Za-z]:\\[^\s'\"]+"),
        replacement="<path>",
        grounded_in="worktree paths quoted in tool failures on this Windows host",
    ),
    _Rule(
        name="posix_path",
        pattern=re.compile(r"(?<![\w<])/(?:home|mnt|tmp|root|usr|var)/[^\s'\"]+"),
        replacement="<path>",
        grounded_in="/home/user/fs-server and /mnt/c/... paths quoted in WSL-side failures",
    ),
)


def normalize_message(message: str) -> str:
    """Reduce a failure message to its stable identity.

    Applies the grounded rules in order, collapses whitespace, and caps
    the result at :data:`MAX_NORMALIZED_CHARS`. Pure and deterministic:
    equal input always yields equal output.

    :param message: The raw ``message`` field of a failure record.
    :returns: The normalized form. Empty input yields an empty string.
    """
    if not isinstance(message, str):
        raise TypeError("message is not a str")
    text = message
    for rule in _RULES:
        text = rule.pattern.sub(rule.replacement, text)
    text = " ".join(text.split())
    if len(text) > MAX_NORMALIZED_CHARS:
        text = text[:MAX_NORMALIZED_CHARS]
    return text


def failure_fingerprint(*, source: str, code: str, normalized_message: str) -> str:
    """Derive the stable identity of one failure class.

    The fingerprint spans ``source``, ``code`` and the *normalized*
    message, so the same wall hit twice folds into one ledger entry
    while two different protocol faults stay apart.

    :param source: The record's ``source`` field, e.g. ``"execution"``.
    :param code: The record's ``code`` field, e.g. ``"RuntimeError"``.
    :param normalized_message: Output of :func:`normalize_message`.
    :returns: 64-char lowercase hex sha256 digest.
    """
    for value in (source, code, normalized_message):
        if not isinstance(value, str):
            raise TypeError("fingerprint component is not a str")
    payload = "\x1f".join((_FINGERPRINT_DOMAIN, source, code, normalized_message))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def normalization_rules() -> tuple[tuple[str, str], tuple[tuple[str, str], ...]]:
    """Return the rule inventory for documentation and review.

    Exposed so a reviewer can see, without reading the regexes, which
    spans this module claims are volatile and what observation each
    claim rests on.

    :returns: ``(("domain", <fingerprint domain>), ((name, grounded_in), ...))``
    """
    return (
        ("domain", _FINGERPRINT_DOMAIN),
        tuple((rule.name, rule.grounded_in) for rule in _RULES),
    )
