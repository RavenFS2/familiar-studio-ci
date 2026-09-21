"""Bounded, expiring project permissions — the record a grant actually is.

What went wrong
---------------

A project whose human owner had already approved the work still stopped for
approval on every step of it: ``git status``, the project's own test command,
``git ls-remote``, and a deploy the owner had named in advance. The blast-radius
policy is right to ask about outward commands in general; it has no way to know
that *this* project, *these* repos and *these* commands were pre-approved, and
until when.

The answer is not a wider ``trusted_commands`` list. That is static bundle
configuration with no owner, no reason, no expiry and no repo, so it silently
becomes a standing waiver. A *grant* is the opposite of that:

- it names the repos it covers (``owner/repo``, parsed the same way the GitHub
  policy parses them, so a URL and its bare form are one thing);
- it names the command prefixes it covers, normalized through the very same
  :func:`~omnigent.policies.builtins.orchestration._normalize_trusted_commands`
  validator a bundle's ``trusted_commands`` passes, so a grant can never vouch
  for a shell, ``rm``, a command runner, a fetch-and-run launcher or a script
  language;
- it carries a mandatory ``expires_at`` bounded by :data:`MAX_GRANT_DAYS`, so a
  grant is a window and never a permanent widening;
- it records ``granted_by`` and a ``reason``, so the audit answers "who, and
  why" without reconstructing a conversation.

And the ceiling holds regardless: a command whose own severity is ``DENY`` — a
force-push, a remote-branch deletion, ``git reset --hard``, ``rm -rf /`` — can
neither be written into a grant (:func:`normalize_grant` refuses it) nor be
covered by one at evaluation time (:func:`grant_permits` re-checks the live
invocation's severity, not just the prefix it matched). A grant lifts an *ASK*;
it never lifts a *DENY*.

Where a grant lives
-------------------

Durably in the project's governance ``state["grants"]`` (see
:mod:`omnigent.orchestration.project_governance`), written only by the project
root through the ``grant_add`` / ``grant_revoke`` actions. The server mirrors
the active set onto the root conversation's policy ``session_state`` under
:data:`PROJECT_GRANTS_STATE_KEY`, which is how a policy evaluating a tool call
sees it (:func:`grants_from_event`) — policies receive project context through
the event and nowhere else.

This module is pure: no store, no clock of its own beyond an injectable *now*,
no I/O. It is the shared vocabulary between the governance kernel that writes
grants and the blast-radius policy that reads them.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

#: The longest life a single grant may be given. A pre-approval that outlives
#: the work it was given for is indistinguishable from turning the gate off, so
#: the ceiling is part of the record's validity rather than a policy setting.
MAX_GRANT_DAYS = 30

#: ``session_state`` key under which the server mirrors a project's active
#: grants so a policy evaluating a tool call can see them. Public: the policy
#: factory and the server-side mirror must agree on it.
PROJECT_GRANTS_STATE_KEY = "project_grants"

#: Fields a grant payload may carry. Anything else is a typo that would
#: otherwise be silently dropped — and a dropped ``expires_at`` spelling is how
#: a bounded grant quietly becomes an unbounded one.
_GRANT_FIELDS = frozenset({"id", "repos", "commands", "expires_at", "reason"})

#: A grant id is an identifier, not prose: it appears in audit lines and is the
#: revoke handle, so whitespace and punctuation that could mask a duplicate are
#: refused.
_GRANT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")

_MAX_REPOS = 32
_MAX_COMMANDS = 32


class GrantError(ValueError):
    """A grant payload does not describe a bounded, auditable permission."""


def _require(condition: bool, message: str) -> None:
    """Raise :class:`GrantError` with *message* unless *condition* holds."""
    if not condition:
        raise GrantError(message)


def _parse_instant(value: object, *, field: str) -> datetime:
    """
    Parse an ISO-8601 instant, refusing anything without a timezone.

    A naive timestamp names no instant: read in two places it means two
    different moments, and the later reading is the one that keeps a lapsed
    grant alive. There is no safe default offset to assume, so an unqualified
    value is refused rather than interpreted.

    :param value: The raw field value, e.g. ``"2026-09-22T12:00:00+00:00"``.
    :param field: Field name for the error message, e.g. ``"expires_at"``.
    :returns: The parsed timezone-aware instant.
    :raises GrantError: If the value is absent, unparseable or naive.
    """
    _require(isinstance(value, str) and value.strip(), f"{field} is required")
    assert isinstance(value, str)
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise GrantError(f"{field} must be an ISO-8601 instant") from exc
    _require(parsed.tzinfo is not None, f"{field} must carry a timezone offset")
    return parsed


def _normalized_repos(value: object) -> list[str]:
    """
    Normalize a grant's repo list to lowercase ``owner/repo``.

    Parsing is delegated to the GitHub policy's own parser, so a grant written
    as a clone URL and a push whose remote is the bare ``owner/repo`` resolve to
    the same identity — and a look-alike host (``evil-github.com/...``) is
    refused there rather than silently inheriting an allowed repo's verdict.

    :param value: The raw ``repos`` field.
    :returns: Normalized ``owner/repo`` entries, order preserved, deduplicated.
    :raises GrantError: If the field is not a non-empty list of parseable refs.
    """
    from omnigent.policies.builtins.github import _normalize_repo

    _require(
        isinstance(value, (list, tuple)) and 0 < len(value) <= _MAX_REPOS,
        f"repos must be a list of 1..{_MAX_REPOS} owner/repo references",
    )
    assert isinstance(value, (list, tuple))
    repos: list[str] = []
    for entry in value:
        _require(isinstance(entry, str), "repos entries must be strings")
        assert isinstance(entry, str)
        repo = _normalize_repo(entry)
        _require(bool(repo), f"repos entry is not a resolvable owner/repo: {entry!r}")
        if repo not in repos:
            repos.append(repo)
    return repos


def _normalized_commands(value: object) -> list[str]:
    """
    Normalize a grant's command prefixes, refusing every irreversible form.

    Two independent refusals apply, and both are code rather than configuration:

    1. :func:`~omnigent.policies.builtins.orchestration._normalize_trusted_commands`
       — the same validator a bundle's ``trusted_commands`` passes. It rejects a
       shell, ``rm``, ``sudo``, an unpinned command runner, a fetch-and-run
       launcher, a script language, and discarding / deleting / publishing forms
       such as ``git restore`` or ``git reset --hard``.
    2. The severity ladder itself. That validator has no opinion about
       ``git push --force``: ``push`` is not a banned subcommand and ``--force``
       is not a banned option, so a force-push would pass it. Classifying the
       prefix through :func:`_invocation_severity` closes that: any prefix whose
       own severity is ``DENY`` (force-push, ``--delete`` / ``--mirror`` /
       ``--prune``, a ``+``/``:`` refspec) can never be written into a grant.

    An ``ASK``-severity prefix such as a plain ``git push`` IS grantable — that
    is the whole point of the record.

    :param value: The raw ``commands`` field.
    :returns: The accepted prefixes as whitespace-normalized strings.
    :raises GrantError: If the field is malformed or names an irreversible form.
    """
    from omnigent.policies.builtins.orchestration import (
        _invocation_severity,
        _normalize_trusted_commands,
    )

    _require(
        isinstance(value, (list, tuple)) and 0 < len(value) <= _MAX_COMMANDS,
        f"commands must be a list of 1..{_MAX_COMMANDS} command prefixes",
    )
    assert isinstance(value, (list, tuple))
    try:
        prefixes = _normalize_trusted_commands(list(value))
    except ValueError as exc:
        raise GrantError(f"commands: {exc}") from exc
    for prefix in prefixes:
        _require(
            _invocation_severity(list(prefix)) != "DENY",
            "commands cannot grant an irreversible form (force-push, remote-branch "
            f"deletion, discarding reset): {' '.join(prefix)!r}",
        )
    seen: list[str] = []
    for prefix in prefixes:
        joined = " ".join(prefix)
        if joined not in seen:
            seen.append(joined)
    return seen


def normalize_grant(
    raw: object,
    *,
    granted_by: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """
    Validate one grant payload into the durable record.

    :param raw: The caller-supplied payload — ``{"id", "repos", "commands",
        "expires_at", "reason"}``.
    :param granted_by: The session that authorized the grant. Supplied by the
        governance kernel from the authenticated actor, never by the payload,
        so a grant cannot claim an authority it does not have.
    :param now: Clock injection point; defaults to the current UTC instant.
    :returns: The normalized record, ready to persist.
    :raises GrantError: On any malformed, unbounded or irreversible field.
    """
    moment = now or datetime.now(tz=UTC)
    _require(isinstance(raw, Mapping), "grant must be an object")
    assert isinstance(raw, Mapping)
    unknown = sorted(set(raw) - _GRANT_FIELDS)
    _require(not unknown, f"unknown grant field(s): {', '.join(unknown)}")
    _require(
        isinstance(granted_by, str) and bool(granted_by.strip()),
        "granted_by must name the granting session",
    )

    identifier = raw.get("id")
    _require(
        isinstance(identifier, str) and bool(_GRANT_ID.match(identifier)),
        "id must be a short identifier (letters, digits, '.', '_', '-')",
    )
    reason = raw.get("reason")
    _require(
        isinstance(reason, str) and bool(reason.strip()) and len(reason) <= 1000,
        "reason must be a nonempty explanation of at most 1000 characters",
    )
    assert isinstance(reason, str)

    expires = _parse_instant(raw.get("expires_at"), field="expires_at")
    _require(expires > moment, "expires_at is already in the past")
    _require(
        expires <= moment + timedelta(days=MAX_GRANT_DAYS),
        f"expires_at exceeds the {MAX_GRANT_DAYS}-day ceiling on a single grant",
    )

    return {
        "id": identifier,
        "repos": _normalized_repos(raw.get("repos")),
        "commands": _normalized_commands(raw.get("commands")),
        "expires_at": expires.isoformat(),
        "granted_by": granted_by.strip(),
        "reason": reason.strip(),
    }


def _as_record(value: object) -> dict[str, Any] | None:
    """
    Read one stored grant back, or ``None`` when it is not one.

    Stored state is read back defensively: a row written by an older build, a
    hand-edited state or a truncated mirror must narrow what a grant covers, never
    widen it, so anything that does not carry every field in a usable shape is
    dropped rather than partially honored.

    :param value: One entry of a stored grant collection.
    :returns: The record, or ``None``.
    """
    if not isinstance(value, Mapping):
        return None
    repos = value.get("repos")
    commands = value.get("commands")
    if not isinstance(repos, Sequence) or isinstance(repos, str) or not repos:
        return None
    if not isinstance(commands, Sequence) or isinstance(commands, str) or not commands:
        return None
    if not all(isinstance(entry, str) for entry in (*repos, *commands)):
        return None
    if not isinstance(value.get("expires_at"), str):
        return None
    return dict(value)


def active_grants(
    grants: object,
    *,
    now: datetime | None = None,
) -> tuple[dict[str, Any], ...]:
    """
    Read a stored grant collection back, keeping only the unexpired records.

    :param grants: The stored collection — the governance ``state["grants"]``
        mapping, or the mirrored list. Anything else yields no grants.
    :param now: Clock injection point; defaults to the current UTC instant.
    :returns: The still-valid records, in stored order.
    """
    moment = now or datetime.now(tz=UTC)
    if isinstance(grants, Mapping):
        candidates: Sequence[object] = list(grants.values())
    elif isinstance(grants, Sequence) and not isinstance(grants, str):
        candidates = grants
    else:
        return ()
    live: list[dict[str, Any]] = []
    for candidate in candidates:
        record = _as_record(candidate)
        if record is None:
            continue
        try:
            expires = _parse_instant(record["expires_at"], field="expires_at")
        except GrantError:
            continue
        if expires > moment:
            live.append(record)
    return tuple(live)


def grant_permits(
    grants: object,
    tokens: Sequence[str],
    *,
    confined: bool = False,
    now: datetime | None = None,
) -> bool:
    """
    Whether some unexpired grant covers this exact invocation.

    Three clauses must all hold, and the first is unconditional:

    1. The invocation's own severity is not ``DENY``. A grant naming ``git
       push`` does not cover ``git push --force``: the matched prefix says what
       was pre-approved, the live tokens say what is about to run, and the
       irreversible tier is judged on the latter.
    2. Its leading tokens equal one of the grant's prefixes, through
       :func:`~omnigent.policies.builtins.orchestration._matches_trusted_prefix`
       — so the same structural guards apply as for a bundle-trusted command: a
       bare ``argv[0]`` with no path, no shell metacharacter in any token, no
       discarding / deleting / publishing form, no operand escaping the working
       tree, and a project-code executor only inside a write-confining sandbox.
    3. Its repo, when one is determinable from the tokens, is among the grant's
       repos. A command that names no remote (``git status``, ``pytest``) has
       nothing for this clause to refuse and stays covered.

    :param grants: The stored grant collection (see :func:`active_grants`).
    :param tokens: One resolved real-invocation token list, e.g.
        ``["git", "push", "origin", "main"]``.
    :param confined: Whether the session's OS sandbox confines writes.
    :param now: Clock injection point; defaults to the current UTC instant.
    :returns: ``True`` when some live grant covers the invocation.
    """
    from omnigent.policies.builtins.github import _repo_from_tokens
    from omnigent.policies.builtins.orchestration import (
        _invocation_severity,
        _matches_trusted_prefix,
        _normalize_trusted_commands,
    )

    argv = list(tokens)
    if not argv:
        return False
    if _invocation_severity(argv) == "DENY":
        return False
    repo = _repo_from_tokens(argv[1:])
    for grant in active_grants(grants, now=now):
        if repo is not None and repo not in {str(entry).lower() for entry in grant["repos"]}:
            continue
        try:
            prefixes = _normalize_trusted_commands(list(grant["commands"]))
        except ValueError:
            # A stored grant whose prefixes no longer validate (the refusal set
            # tightened since it was written) covers nothing. Narrowing on a
            # stale record is the only safe direction.
            continue
        if _matches_trusted_prefix(argv, prefixes, confined=confined):
            return True
    return False


def grants_from_event(event: object) -> tuple[dict[str, Any], ...]:
    """
    Read a project's mirrored grants out of a policy event.

    A function policy receives project context only through the event, so the
    server mirrors the project's grants onto the conversation's policy
    ``session_state`` under :data:`PROJECT_GRANTS_STATE_KEY` and this is the
    read side of that seam. Absent or malformed state yields no grants, so a
    session with no project — or one whose mirror has not been written — is
    gated exactly as before.

    :param event: The policy event handed to a function policy.
    :returns: The stored records (expiry is applied at match time).
    """
    if not isinstance(event, Mapping):
        return ()
    state = event.get("session_state")
    if not isinstance(state, Mapping):
        return ()
    stored = state.get(PROJECT_GRANTS_STATE_KEY)
    if isinstance(stored, Mapping):
        stored = list(stored.values())
    if not isinstance(stored, Sequence) or isinstance(stored, str):
        return ()
    return tuple(record for entry in stored if (record := _as_record(entry)) is not None)


def mirror_grants_to_session_state(conversation_store: Any, state: Mapping[str, Any]) -> None:
    """
    Publish a project's live grants where the policy engine will find them.

    Grants are written into governance state, but a function policy sees only
    the event — and the event's ``session_state`` comes from the conversation
    row. This is the one write that joins the two, called by the governance
    route after a ``grant_add`` / ``grant_revoke`` lands. It writes the project
    ROOT conversation's state; the policy engine seeds a child session from the
    root for exactly this class of session-wide fact, so a worker dispatched
    into the project inherits the same grants rather than needing its own.

    Only unexpired grants are mirrored, and an empty set removes the key rather
    than leaving a stale list behind: the mirror must never be able to outlive
    the record it mirrors.

    :param conversation_store: The store owning the root conversation row.
    :param state: The governance state just persisted.
    """
    root_id = state.get("root_session_id")
    if not isinstance(root_id, str) or not root_id:
        return
    root = conversation_store.get_conversation(root_id)
    if root is None:
        return
    session_state = dict(getattr(root, "session_state", None) or {})
    live = [dict(grant) for grant in active_grants(state.get("grants"))]
    if live:
        session_state[PROJECT_GRANTS_STATE_KEY] = live
    elif PROJECT_GRANTS_STATE_KEY not in session_state:
        return
    else:
        session_state.pop(PROJECT_GRANTS_STATE_KEY)
    conversation_store.set_session_state(root_id, session_state)


__all__ = [
    "MAX_GRANT_DAYS",
    "PROJECT_GRANTS_STATE_KEY",
    "GrantError",
    "active_grants",
    "grant_permits",
    "grants_from_event",
    "mirror_grants_to_session_state",
    "normalize_grant",
]
