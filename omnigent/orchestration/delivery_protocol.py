"""
FS-DELIVERY-PROTOCOL-01 — the pure production-protocol kernel.

The measured failure
--------------------

A project built the thing it was asked for and then could not ship it:
there was no deploy command, and nobody on the team had access to the
server. Both facts existed from the first minute and surfaced in the
last one, because nothing had ever asked for them. The project passport
carries eight text fields — goal, outcome, scopes, acceptance, tools,
environment, first milestone — every one of them free prose validated
only as non-empty, and ``project_preflight`` checks model routes rather
than delivery. So "we will deploy it" passed as an environment, and the
first time the claim was tested was after the work was done.

The rule this kernel states
---------------------------

A project that intends to reach production says *how* before it starts:
which repository and branch, which domain, the exact command to deploy,
to check status, to read logs and to roll back, whether a staging
environment exists, the scenario that proves it works, and who owns the
infrastructure. Ten answers, none of them research — whoever has the
authority to ask for production has them or can get them in a minute,
and a project that cannot answer them is not ready to start, it is
ready to ask.

The commands are the point. A protocol that says "deploy via CI" is the
same free text that failed; a literal ``make deploy`` is checkable,
reviewable, and can be handed to the seat that will run it. The kernel
does not execute or parse them — it requires that they are literal,
single-line, bounded strings and not unfilled placeholders, which is
exactly the class of defect that reached the end of that project.

Deliberate non-goals
--------------------

- **Verifying the commands work.** That needs the host and the
  credentials; a preflight or the delivery itself proves it. Here a
  protocol is *stated*, not confirmed.
- **Holding credentials.** Nothing in this record is a secret: a
  repository URL, a domain, commands and an owner's name. Secrets stay
  where they already live, and a protocol carrying an unexpected field
  is refused rather than stored.
- **Deciding whether production is wanted.** The passport says that;
  this kernel judges the answer, not the question.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

#: Every answer a production delivery needs before development starts.
PROTOCOL_FIELDS: tuple[str, ...] = (
    "repository",
    "branch",
    "domain",
    "deploy_command",
    "status_command",
    "logs_command",
    "rollback_command",
    "staging",
    "acceptance_scenario",
    "infrastructure_owner",
)

#: Fields that must be runnable command lines rather than description.
COMMAND_FIELDS = frozenset(
    {"deploy_command", "status_command", "logs_command", "rollback_command"}
)

#: The three honest answers about a staging environment.
STAGING_ANSWERS = ("available", "canary", "none")

#: Longest accepted command. Generous: real deploy lines carry flags.
COMMAND_LIMIT = 2000
#: Longest accepted value for the descriptive fields.
TEXT_LIMIT = 4000

# ── Reason codes (canonical priority order) ──────────────────────

#: The protocol was not a mapping at all. Reported alone.
MALFORMED_PROTOCOL_INPUT = "MALFORMED_PROTOCOL_INPUT"
#: One or more required answers are absent; ``details["missing"]``.
PROTOCOL_FIELD_MISSING = "PROTOCOL_FIELD_MISSING"
#: A value is not a bounded single-line string; ``details["invalid"]``.
PROTOCOL_FIELD_NOT_TEXT = "PROTOCOL_FIELD_NOT_TEXT"
#: A command exceeds :data:`COMMAND_LIMIT`.
PROTOCOL_COMMAND_TOO_LONG = "PROTOCOL_COMMAND_TOO_LONG"
#: A command is an unfilled placeholder such as ``TODO``.
PROTOCOL_COMMAND_IS_A_PLACEHOLDER = "PROTOCOL_COMMAND_IS_A_PLACEHOLDER"
#: ``staging`` is not one of :data:`STAGING_ANSWERS`.
PROTOCOL_STAGING_UNKNOWN = "PROTOCOL_STAGING_UNKNOWN"
#: A field nobody declared; ``details["unknown"]``.
UNKNOWN_PROTOCOL_FIELD = "UNKNOWN_PROTOCOL_FIELD"

_REASON_CODE_ORDER: tuple[str, ...] = (
    MALFORMED_PROTOCOL_INPUT,
    PROTOCOL_FIELD_MISSING,
    PROTOCOL_FIELD_NOT_TEXT,
    PROTOCOL_COMMAND_TOO_LONG,
    PROTOCOL_COMMAND_IS_A_PLACEHOLDER,
    PROTOCOL_STAGING_UNKNOWN,
    UNKNOWN_PROTOCOL_FIELD,
)

#: Values that mean "not filled in yet" and never mean a command.
_PLACEHOLDERS = frozenset({"todo", "tbd", "n/a", "na", "none", "?", "-", "unknown", "xxx"})
_PLACEHOLDER_SHAPE = re.compile(r"^<[^>]*>$")

#: Whole words that name production, in the languages this platform is
#: operated in. Whole words only: "reproduction" is not production.
_PRODUCTION_WORDS = frozenset({"production", "prod", "live", "продакшн", "прод", "боевой"})
_WORD = re.compile(r"[^\W_]+", re.UNICODE)


def _is_placeholder(value: str) -> bool:
    stripped = value.strip().casefold()
    return stripped in _PLACEHOLDERS or bool(_PLACEHOLDER_SHAPE.match(stripped))


def validate_delivery_protocol(
    mapping: Any,
) -> tuple[bool, tuple[str, ...], dict[str, list[str]]]:
    """
    Decide whether a delivery protocol answers every production question.

    Pure and total: never raises. A non-mapping fails closed to
    :data:`MALFORMED_PROTOCOL_INPUT` alone.

    Every violation is reported together, because a caller fixing a
    protocol wants the whole list rather than one round trip per field.

    :param mapping: The ``delivery_protocol`` object from a passport.
    :returns: ``(ok, reason_codes, details)`` where ``details`` carries
        ``missing``, ``invalid`` and ``unknown`` field names, each
        sorted, and is empty when the protocol is accepted.
    """
    if not isinstance(mapping, Mapping):
        return False, (MALFORMED_PROTOCOL_INPUT,), {}

    codes: set[str] = set()
    missing: list[str] = []
    invalid: list[str] = []
    unknown = sorted(str(key) for key in mapping if key not in PROTOCOL_FIELDS)
    if unknown:
        codes.add(UNKNOWN_PROTOCOL_FIELD)

    for field in PROTOCOL_FIELDS:
        if field not in mapping:
            missing.append(field)
            continue
        value = mapping[field]
        limit = COMMAND_LIMIT if field in COMMAND_FIELDS else TEXT_LIMIT
        if not isinstance(value, str) or not value.strip() or "\n" in value or "\x00" in value:
            invalid.append(field)
            codes.add(PROTOCOL_FIELD_NOT_TEXT)
            continue
        if len(value) > limit:
            invalid.append(field)
            codes.add(PROTOCOL_COMMAND_TOO_LONG)
            continue
        if field in COMMAND_FIELDS and _is_placeholder(value):
            invalid.append(field)
            codes.add(PROTOCOL_COMMAND_IS_A_PLACEHOLDER)
            continue
        if field == "staging" and value not in STAGING_ANSWERS:
            invalid.append(field)
            codes.add(PROTOCOL_STAGING_UNKNOWN)

    if missing:
        codes.add(PROTOCOL_FIELD_MISSING)
    if not codes:
        return True, (), {}
    details = {
        key: value
        for key, value in (
            ("missing", sorted(missing)),
            ("invalid", sorted(invalid)),
            ("unknown", unknown),
        )
        if value
    }
    return False, tuple(code for code in _REASON_CODE_ORDER if code in codes), details


def names_production(environment: Any) -> bool:
    """Return whether an environment description names production.

    Whole words only, so ``"reproduction of a bug"`` is not a production
    delivery. Matching text rather than an enum is deliberate: the
    contract field is prose the planner writes, and the cost of a false
    positive is one extra protocol, while the cost of a false negative
    is the failure this kernel exists to prevent.
    """
    if not isinstance(environment, str):
        return False
    return any(word.casefold() in _PRODUCTION_WORDS for word in _WORD.findall(environment))


def protocol_failure_detail(reason_codes: tuple[str, ...], details: Mapping[str, Any]) -> str:
    """One sentence naming what the protocol still needs."""
    parts = [
        f"{label} {', '.join(details[key])}"
        for key, label in (("missing", "missing"), ("invalid", "invalid"), ("unknown", "unknown"))
        if details.get(key)
    ]
    return "; ".join(parts) or ", ".join(reason_codes)


__all__ = [
    "COMMAND_FIELDS",
    "COMMAND_LIMIT",
    "MALFORMED_PROTOCOL_INPUT",
    "PROTOCOL_COMMAND_IS_A_PLACEHOLDER",
    "PROTOCOL_COMMAND_TOO_LONG",
    "PROTOCOL_FIELDS",
    "PROTOCOL_FIELD_MISSING",
    "PROTOCOL_FIELD_NOT_TEXT",
    "PROTOCOL_STAGING_UNKNOWN",
    "STAGING_ANSWERS",
    "TEXT_LIMIT",
    "UNKNOWN_PROTOCOL_FIELD",
    "names_production",
    "protocol_failure_detail",
    "validate_delivery_protocol",
]
