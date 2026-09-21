"""Tests for bounded, expiring project grants (:mod:`omnigent.runtime.project_grants`).

A grant is the durable record that says "this project may run these commands
against these repos until this instant". It exists because the platform stopped
for approval on work a human had already pre-approved (``git status``, the test
command, ``git ls-remote``, a named deploy). It must never become a standing
waiver: expiry is mandatory and bounded, repos are named, and a force-push or a
remote-branch deletion can never be granted at all.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from omnigent.runtime.project_grants import (
    MAX_GRANT_DAYS,
    PROJECT_GRANTS_STATE_KEY,
    active_grants,
    grant_permits,
    grants_from_event,
    mirror_grants_to_session_state,
    normalize_grant,
)

_NOW = datetime(2026, 9, 15, 12, 0, tzinfo=UTC)


def _raw(**overrides: object) -> dict[str, object]:
    """Build a well-formed grant payload, overriding single fields."""
    grant: dict[str, object] = {
        "id": "deploy",
        "repos": ["Acme/Service"],
        "commands": ["git status", "git push", "pytest"],
        "expires_at": (_NOW + timedelta(days=7)).isoformat(),
        "reason": "pre-approved release window",
    }
    grant.update(overrides)
    return grant


def _grant(**overrides: object) -> dict[str, object]:
    """Normalize the well-formed payload, overriding single fields first."""
    return normalize_grant(_raw(**overrides), granted_by="root", now=_NOW)


# ── Validation ────────────────────────────────────────────────────────────────


def test_a_grant_records_who_granted_it_and_normalizes_its_repos() -> None:
    grant = _grant()
    assert grant["granted_by"] == "root"
    assert grant["repos"] == ["acme/service"]
    assert grant["commands"] == ["git status", "git push", "pytest"]
    assert grant["expires_at"] == (_NOW + timedelta(days=7)).isoformat()


def test_a_github_url_names_the_same_repo_as_its_bare_form() -> None:
    assert normalize_grant(
        _raw(repos=["https://github.com/Acme/Service.git"]), granted_by="root", now=_NOW
    )["repos"] == ["acme/service"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"expires_at": None},
        {"expires_at": ""},
        {"expires_at": "next tuesday"},
        # Already elapsed: a grant cannot be born expired.
        {"expires_at": (_NOW - timedelta(minutes=1)).isoformat()},
        # Beyond the ceiling: a grant is a window, not a standing waiver.
        {"expires_at": (_NOW + timedelta(days=MAX_GRANT_DAYS + 1)).isoformat()},
        # Naive timestamps have no instant; an unqualified one is refused.
        {"expires_at": "2026-09-20T12:00:00"},
    ],
)
def test_expiry_is_required_bounded_and_unambiguous(overrides: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="expires_at"):
        normalize_grant(_raw(**overrides), granted_by="root", now=_NOW)


@pytest.mark.parametrize("repos", [None, [], "acme/service", ["not a repo"], [""], [123]])
def test_a_grant_must_name_parseable_repos(repos: object) -> None:
    with pytest.raises(ValueError, match="repos"):
        normalize_grant(_raw(repos=repos), granted_by="root", now=_NOW)


@pytest.mark.parametrize("commands", [None, [], "git status", [""], [123]])
def test_a_grant_must_name_commands(commands: object) -> None:
    with pytest.raises(ValueError, match="commands"):
        normalize_grant(_raw(commands=commands), granted_by="root", now=_NOW)


@pytest.mark.parametrize(
    "command",
    [
        "git push --force",
        "git push -f",
        "git push --delete",
        "git push --mirror",
        "git reset --hard",
        "rm -rf",
        "bash -c",
        "sudo systemctl",
    ],
)
def test_an_irreversible_form_can_never_be_granted(command: str) -> None:
    """No grant vouches for a command whose own severity is DENY."""
    with pytest.raises(ValueError, match="commands"):
        normalize_grant(_raw(commands=[command]), granted_by="root", now=_NOW)


@pytest.mark.parametrize("granted_by", ["", "   ", None])
def test_a_grant_names_its_granter(granted_by: object) -> None:
    with pytest.raises(ValueError, match="granted_by"):
        normalize_grant(_raw(), granted_by=granted_by, now=_NOW)  # type: ignore[arg-type]


@pytest.mark.parametrize("overrides", [{"id": ""}, {"id": None}, {"reason": ""}, {"id": "a b"}])
def test_identity_and_reason_are_required(overrides: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        normalize_grant(_raw(**overrides), granted_by="root", now=_NOW)


def test_an_unknown_field_is_refused_rather_than_ignored() -> None:
    with pytest.raises(ValueError, match="unknown"):
        normalize_grant(_raw(scope="everything"), granted_by="root", now=_NOW)


# ── Expiry ────────────────────────────────────────────────────────────────────


def test_active_grants_drop_the_elapsed_ones() -> None:
    live = _grant(id="live")
    stale = _grant(id="stale", expires_at=(_NOW + timedelta(hours=1)).isoformat())
    later = _NOW + timedelta(hours=2)
    assert [g["id"] for g in active_grants([live, stale], now=later)] == ["live"]
    assert active_grants({"a": live, "b": stale}, now=later)[0]["id"] == "live"
    assert active_grants(None, now=later) == ()
    assert active_grants(["nonsense", 3], now=later) == ()


def test_an_expired_grant_permits_nothing() -> None:
    grant = _grant()
    later = _NOW + timedelta(days=8)
    assert grant_permits([grant], ["git", "status"], now=_NOW) is True
    assert grant_permits([grant], ["git", "status"], now=later) is False


# ── Matching ──────────────────────────────────────────────────────────────────


def test_a_granted_prefix_covers_its_routine_invocation() -> None:
    grants = [_grant()]
    assert grant_permits(grants, ["git", "status", "--short"], now=_NOW) is True
    assert grant_permits(grants, ["pytest", "-q"], confined=True, now=_NOW) is True


def test_a_prefix_outside_the_grant_is_not_covered() -> None:
    grants = [_grant()]
    assert grant_permits(grants, ["npm", "install"], now=_NOW) is False
    assert grant_permits(grants, ["gh", "pr", "merge", "1"], now=_NOW) is False


def test_a_repo_outside_the_grant_is_not_covered() -> None:
    grants = [_grant()]
    assert grant_permits(grants, ["git", "push", "https://github.com/acme/service"], now=_NOW)
    assert (
        grant_permits(grants, ["git", "push", "https://github.com/other/repo"], now=_NOW) is False
    )


def test_a_command_naming_no_repo_stays_covered() -> None:
    """``git status`` names no remote; the repo clause has nothing to refuse."""
    assert grant_permits([_grant()], ["git", "status"], now=_NOW) is True


def test_a_force_push_stays_refused_even_under_a_grant() -> None:
    """The grant vouches for ``git push``; the force flag is still irreversible."""
    grants = [_grant()]
    repo = "https://github.com/acme/service"
    assert grant_permits(grants, ["git", "push", repo, "main"], now=_NOW) is True
    assert grant_permits(grants, ["git", "push", "--force", repo, "main"], now=_NOW) is False
    assert grant_permits(grants, ["git", "push", "--delete", repo, "old"], now=_NOW) is False
    assert grant_permits(grants, ["git", "push", repo, "+main"], now=_NOW) is False


def test_project_code_is_covered_only_inside_a_confining_sandbox() -> None:
    grants = [_grant()]
    assert grant_permits(grants, ["pytest", "-q"], confined=False, now=_NOW) is False
    assert grant_permits(grants, ["pytest", "-q"], confined=True, now=_NOW) is True


def test_a_decorated_invocation_is_not_covered() -> None:
    grants = [_grant()]
    assert grant_permits(grants, ["/usr/bin/git", "status"], now=_NOW) is False
    assert grant_permits(grants, ["git", "status", ">", "/etc/passwd"], now=_NOW) is False


def test_no_grants_permit_nothing() -> None:
    assert grant_permits([], ["git", "status"], now=_NOW) is False
    assert grant_permits(None, ["git", "status"], now=_NOW) is False
    assert grant_permits([_grant()], [], now=_NOW) is False


# ── The event seam ────────────────────────────────────────────────────────────


def test_grants_reach_a_policy_through_session_state() -> None:
    grant = _grant()
    event = {"type": "tool_call", "session_state": {PROJECT_GRANTS_STATE_KEY: [grant]}}
    assert [g["id"] for g in grants_from_event(event)] == ["deploy"]


def test_an_event_without_grants_yields_none() -> None:
    assert grants_from_event({"type": "tool_call"}) == ()
    assert grants_from_event({"session_state": {PROJECT_GRANTS_STATE_KEY: "nonsense"}}) == ()
    assert grants_from_event("not an event") == ()


# ── The mirror that joins governance state to the policy event ────────────────


class _FakeStore:
    """A conversation store recording the session_state writes it receives."""

    def __init__(self, session_state: dict[str, object] | None = None) -> None:
        self.row = SimpleNamespace(session_state=session_state or {})
        self.written: list[tuple[str, dict[str, object]]] = []

    def get_conversation(self, conversation_id: str) -> object:
        """Return the single row, or ``None`` for an unknown id."""
        return self.row if conversation_id == "root" else None

    def set_session_state(self, conversation_id: str, state: dict[str, object]) -> None:
        """Record the write the mirror performed."""
        self.written.append((conversation_id, state))


def test_the_mirror_publishes_live_grants_onto_the_root_session() -> None:
    store = _FakeStore({"unrelated": 1})
    mirror_grants_to_session_state(
        store, {"root_session_id": "root", "grants": {"deploy": _grant()}}
    )
    assert len(store.written) == 1
    conversation_id, state = store.written[0]
    assert conversation_id == "root"
    assert state["unrelated"] == 1
    assert [g["id"] for g in state[PROJECT_GRANTS_STATE_KEY]] == ["deploy"]


def test_the_mirror_never_outlives_the_record_it_mirrors() -> None:
    store = _FakeStore({PROJECT_GRANTS_STATE_KEY: [_grant()]})
    mirror_grants_to_session_state(store, {"root_session_id": "root", "grants": {}})
    assert store.written == [("root", {})]


def test_the_mirror_writes_nothing_it_has_nothing_to_say() -> None:
    store = _FakeStore()
    mirror_grants_to_session_state(store, {"root_session_id": "root", "grants": {}})
    mirror_grants_to_session_state(store, {"root_session_id": "gone", "grants": {}})
    mirror_grants_to_session_state(store, {"grants": {}})
    assert store.written == []
