"""A repeated operation must name the cause it is answering.

The incident
------------

A deploy check failed with a 404 on the external route. The agent changed
the container's `HEALTHCHECK` and ran the deploy again. The cause was
between the container and the route, so the second attempt returned the
same 404 — a full deploy, a full acceptance run and one of two attempts
spent on a change that could not possibly have addressed what was
observed. Nothing in the lifecycle asked the one question that would have
stopped it: *which failure is this fix for?*

The rule
--------

A failed acceptance check gets a **signature**: a stable fingerprint of
what failed, computed from the facts the platform observed rather than
from the log text that changes on every run. Numbers, hex, paths,
durations and timestamps are normalized away, so "exit 1 on
`pytest -q`, environment, `ModuleNotFoundError`" is the same signature on
Tuesday and on Friday, while a different module or a different exit code
is a different signature.

The next check on that task must then name that signature: the caller
passes ``detail.cause_fix = {"addresses": "<signature>", "change":
"<what was changed>"}``. Without it the platform refuses *before running
anything* — no deploy, no command, no attempt spent — and the refusal
quotes the signature and what was seen, so the answer fits in one turn.
With it, the work proceeds; and if the very same signature comes back,
the linkage was wrong and the repair loop stops instead of grinding
through the budget.

What this deliberately does not do: judge whether the described change
*really* addresses the cause. No checker can. It requires that a human
or agent state the connection explicitly and then holds them to the
observable outcome — which is exactly what did not happen above.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

#: The caller did not say which failure its repeat is answering.
CAUSE_LINKAGE_MISSING = "CAUSE_LINKAGE_MISSING"
#: The caller named a different failure than the one on record.
CAUSE_LINKAGE_MISMATCH = "CAUSE_LINKAGE_MISMATCH"
#: The same signature came back; the stated fix did not address it.
CAUSE_UNCHANGED_AFTER_FIX = "CAUSE_UNCHANGED_AFTER_FIX"

#: Longest ``change`` text kept. It is a pointer, not a report.
MAX_CHANGE_CHARS = 1000

_NORMALIZERS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b[0-9a-f]{7,64}\b", re.I), "<hex>"),
    (re.compile(r"\b\d+(?:\.\d+)?(?:ms|s|m|h)\b", re.I), "<duration>"),
    (re.compile(r"[A-Za-z]:[\\/][^\s\"']+"), "<path>"),
    (re.compile(r"(?<![\w.])/[^\s\"':]+"), "<path>"),
    (re.compile(r"\b\d+\b"), "<n>"),
    (re.compile(r"\s+"), " "),
)

#: Detail fields that identify *what* failed, in the order they are read.
_IDENTITY_FIELDS: tuple[str, ...] = ("command", "path", "step", "url")


def _normalize(text: str) -> str:
    """Strip the parts of a message that change between identical failures."""
    for pattern, replacement in _NORMALIZERS:
        text = pattern.sub(replacement, text)
    return text.strip().casefold()[:400]


def signature_of(detail: Mapping[str, Any] | None) -> str | None:
    """Fingerprint one failed observation.

    Built from the failure class, the criterion's identity (the command,
    artifact path, deployment step or URL) and the normalized first-order
    reason. Two runs of the same broken thing share a signature; a
    different cause does not.

    :param detail: The observation's ``detail``, or ``None``.
    :returns: A 16-character hex signature, or ``None`` when the detail
        carries nothing identifying — an unfingerprintable failure must
        not collide with every other one.
    """
    if not isinstance(detail, Mapping):
        return None
    recorded = detail.get("failure_class")
    failure_class = recorded.get("class") if isinstance(recorded, Mapping) else None
    identity = next(
        (str(detail[field]) for field in _IDENTITY_FIELDS if isinstance(detail.get(field), str)),
        None,
    )
    reason = detail.get("reason")
    exit_code = detail.get("exit_code")
    parts = [
        str(failure_class or ""),
        _normalize(identity or ""),
        _normalize(str(reason)) if isinstance(reason, str) else "",
        str(exit_code) if isinstance(exit_code, int) and not isinstance(exit_code, bool) else "",
    ]
    if not any(parts):
        return None
    return hashlib.sha256("␟".join(parts).encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class CauseLinkage:
    """The caller's statement about which failure a repeat answers.

    :param addresses: The signature the change is aimed at.
    :param change: What was changed, in the caller's own words.
    """

    addresses: str
    change: str


def parse_cause_linkage(detail: Mapping[str, Any] | None) -> CauseLinkage | None:
    """Read ``detail.cause_fix``.

    :param detail: The caller's ``detail`` argument to ``task_check``.
    :returns: The linkage, or ``None`` when absent or malformed. A
        malformed linkage is treated as absent rather than as an error of
        its own: the refusal below already says exactly what is needed.
    """
    if not isinstance(detail, Mapping):
        return None
    claim = detail.get("cause_fix")
    if not isinstance(claim, Mapping):
        return None
    addresses = claim.get("addresses")
    change = claim.get("change")
    if not isinstance(addresses, str) or not addresses.strip():
        return None
    if not isinstance(change, str) or not change.strip():
        return None
    return CauseLinkage(addresses.strip(), change.strip()[:MAX_CHANGE_CHARS])


@dataclass(frozen=True, slots=True)
class RepeatVerdict:
    """Whether this repeated check may proceed.

    :param allowed: ``True`` when the check may run.
    :param reason_code: Why not, when refused.
    :param message: What the caller must do, quoting the failure.
    :param signature: The signature on record.
    """

    allowed: bool
    reason_code: str | None = None
    message: str | None = None
    signature: str | None = None


def evaluate_repeat(
    *,
    previous_signature: str | None,
    previous_summary: str | None,
    detail: Mapping[str, Any] | None,
) -> RepeatVerdict:
    """Decide whether a repeat may run, given what failed last time.

    :param previous_signature: Signature of the last failed check on an
        earlier attempt, or ``None`` when there is none — a first attempt
        answers to nothing and always proceeds.
    :param previous_summary: That failure's one-line summary, quoted back
        so the caller can answer without another read.
    :param detail: The caller's ``detail`` argument.
    :returns: The verdict.
    """
    if not previous_signature:
        return RepeatVerdict(allowed=True)
    linkage = parse_cause_linkage(detail)
    quoted = f" The recorded failure was: {previous_summary}." if previous_summary else ""
    if linkage is None:
        return RepeatVerdict(
            allowed=False,
            reason_code=CAUSE_LINKAGE_MISSING,
            signature=previous_signature,
            message=(
                f"This attempt already failed with cause `{previous_signature}`.{quoted} "
                "Before re-running, say which cause this change answers: pass "
                'detail.cause_fix = {"addresses": "'
                f"{previous_signature}"
                '", "change": "<what you changed and why it addresses that cause>"}. '
                "Nothing has been run and no attempt has been spent."
            ),
        )
    if linkage.addresses != previous_signature:
        return RepeatVerdict(
            allowed=False,
            reason_code=CAUSE_LINKAGE_MISMATCH,
            signature=previous_signature,
            message=(
                f"cause_fix.addresses names `{linkage.addresses}`, but the failure on record "
                f"is `{previous_signature}`.{quoted} Address the recorded cause, or say why "
                "the recorded one no longer applies. Nothing has been run."
            ),
        )
    return RepeatVerdict(allowed=True, signature=previous_signature)


def failed_signatures(checks: Sequence[Mapping[str, Any]], *, before_attempt: int) -> list[str]:
    """Signatures of failed checks recorded on attempts before *before_attempt*.

    :param checks: Recorded checks, as the tasks API returns them.
    :param before_attempt: The attempt now running.
    :returns: Signatures, oldest first, skipping checks that cannot be
        fingerprinted.
    """
    signatures: list[str] = []
    for check in checks:
        attempt = check.get("attempt")
        if not isinstance(attempt, int) or attempt >= before_attempt:
            continue
        if check.get("outcome") != "failed":
            continue
        signature = signature_of(check.get("detail"))
        if signature is not None:
            signatures.append(signature)
    return signatures


__all__ = [
    "CAUSE_LINKAGE_MISMATCH",
    "CAUSE_LINKAGE_MISSING",
    "CAUSE_UNCHANGED_AFTER_FIX",
    "MAX_CHANGE_CHARS",
    "CauseLinkage",
    "RepeatVerdict",
    "evaluate_repeat",
    "failed_signatures",
    "parse_cause_linkage",
    "signature_of",
]
