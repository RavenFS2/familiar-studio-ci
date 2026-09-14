"""
Grounded failure patterns — the surface and retry disposition a durable
record can no longer tell you by itself.

:func:`omnigent.runtime.failure_classification.classify_failure` reads
in-process signals: a ``ToolCallStatus``, a ``PolicyAction``, a live
exception object, an ``ExecutorError.retryable`` flag. None of those
survive into storage. A persisted failure keeps ``{source, code,
message}``, which is why the classifier returns
:data:`~omnigent.runtime.failure_classification.FailureNature.UNKNOWN`
for every failure this platform has actually recorded — measured, not
assumed: 59 of 59 durable error items on this host.

This module supplies what the surviving text *can* still say, along two
axes the existing taxonomy does not cover:

- **surface** — which part of the system the failure came from, so
  repeated pain is attributable (a quota wall is not a harness bug);
- **retry disposition** — whether retrying now, later, or never is the
  right move. This is the dimension the dev-d1 incident actually needed:
  a provider quota wall resets on a clock, so "retry now" burns budget
  while "retry after reset" succeeds — a distinction ``TRANSIENT`` and
  ``PLATFORM_REFUSAL`` both fail to express.

It deliberately does **not** overwrite the classifier's verdict. Where a
pattern can honestly name a
:class:`~omnigent.runtime.failure_classification.FailureNature` it offers
``nature_hint``; where none of the four buckets fits — a provider
session limit is neither infra-transient nor a policy DENY — the hint
stays ``None`` rather than being forced. The ledger records both verdicts
side by side so the gap between them stays visible instead of being
smoothed over by whichever layer ran last.

Every pattern below cites the real message it was derived from. A
pattern with no observed instance does not belong here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from omnigent.runtime.failure_classification import FailureNature

# ── Surfaces ─────────────────────────────────────────────────────

SURFACE_PROVIDER_QUOTA = "provider_quota"
SURFACE_HARNESS_DELIVERY = "harness_delivery"
SURFACE_HARNESS_PROTOCOL = "harness_protocol"
SURFACE_HARNESS_CONCURRENCY = "harness_concurrency"
SURFACE_HARNESS_STARTUP = "harness_startup"
#: The harness cannot run on this host at all — a configuration/platform
#: mismatch rather than a startup that failed. Kept apart from
#: ``harness_startup`` because the fix is a roster change, not a retry.
SURFACE_HARNESS_UNSUPPORTED = "harness_unsupported"
SURFACE_WATCHDOG = "watchdog"
SURFACE_UPSTREAM_PROVIDER = "upstream_provider"
SURFACE_CREDENTIALS = "credentials"
SURFACE_MODEL_ROUTING = "model_routing"
SURFACE_UNATTRIBUTED = "unattributed"

# ── Retry dispositions ───────────────────────────────────────────

#: Retrying immediately is reasonable — the cause is a hiccup.
RETRY_NOW = "retry_now"
#: Retrying only helps after an external clock or state changes
#: (a quota window, a human restarting a TUI). Retrying now burns
#: budget for a guaranteed failure.
RETRY_AFTER_RESET = "retry_after_reset"
#: The call itself was malformed or refused on its own terms; the same
#: call will fail identically however many times it is sent.
RETRY_NEVER = "retry_never"
#: No grounded opinion.
RETRY_UNKNOWN = "retry_unknown"


@dataclass(frozen=True, slots=True)
class FailurePattern:
    """One grounded pattern over a normalized failure message.

    :param key: Stable short name, used in reports and tests.
    :param pattern: Matched against the *normalized* message
        (see :mod:`omnigent.failure_ledger.normalization`), so a rule
        may rely on placeholders such as ``<time>``.
    :param surface: One of the ``SURFACE_*`` constants.
    :param retry: One of the ``RETRY_*`` constants.
    :param nature_hint: A :class:`FailureNature` when one of the four
        buckets genuinely fits, else ``None``. Never overwrites the
        classifier — the ledger stores both.
    :param grounded_in: The observed message this pattern came from.
    """

    key: str
    pattern: re.Pattern[str]
    surface: str
    retry: str
    nature_hint: FailureNature | None
    grounded_in: str


#: Ordered patterns; first match wins, so specific precedes general.
_PATTERNS: tuple[FailurePattern, ...] = (
    FailurePattern(
        key="provider_session_limit",
        pattern=re.compile(r"hit your session limit", re.IGNORECASE),
        surface=SURFACE_PROVIDER_QUOTA,
        retry=RETRY_AFTER_RESET,
        # Neither TRANSIENT (retrying now fails for certain) nor
        # PLATFORM_REFUSAL (no policy denied anything) — left open.
        nature_hint=None,
        grounded_in="inner executor error: You've hit your session limit · resets <time> (UTC)",
    ),
    FailurePattern(
        key="tui_delivery_not_rendered",
        pattern=re.compile(r"could not deliver the turn to the .+ did not render", re.IGNORECASE),
        surface=SURFACE_HARNESS_DELIVERY,
        retry=RETRY_AFTER_RESET,
        nature_hint=None,
        grounded_in=(
            "inner executor error: Could not deliver the turn to the agy TUI: "
            "agy did not render the panel"
        ),
    ),
    FailurePattern(
        key="agent_already_processing",
        pattern=re.compile(r"agent is already processing", re.IGNORECASE),
        surface=SURFACE_HARNESS_CONCURRENCY,
        retry=RETRY_NEVER,
        # The call was malformed for the harness's state machine: it
        # needs an explicit streamingBehavior, not a repeat.
        nature_hint=FailureNature.AGENT_ATTEMPT,
        grounded_in=(
            "inner executor error: Agent is already processing. "
            "Specify streamingBehavior ('steer' or 'queue')"
        ),
    ),
    FailurePattern(
        key="jsonrpc_invalid_request",
        pattern=re.compile(r"'code':\s*-32600|\"code\":\s*-32600"),
        surface=SURFACE_HARNESS_PROTOCOL,
        retry=RETRY_NEVER,
        nature_hint=FailureNature.AGENT_ATTEMPT,
        grounded_in=(
            "inner executor error: Codex native executor error: "
            "{'code': -32600, 'message': 'expected a ...'}"
        ),
    ),
    FailurePattern(
        key="harness_watchdog",
        pattern=re.compile(r"harness (?:idle|absolute) watchdog", re.IGNORECASE),
        surface=SURFACE_WATCHDOG,
        retry=RETRY_AFTER_RESET,
        nature_hint=FailureNature.TRANSIENT,
        grounded_in=(
            "turn exceeded the 600s harness idle watchdog (no events for 600s) AND "
            "turn exceeded the 3600s harness absolute watchdog (total duration cap) — "
            "both observed, so the pattern covers both watchdogs"
        ),
    ),
    FailurePattern(
        key="oauth_session_expired",
        pattern=re.compile(r"oauth session expired", re.IGNORECASE),
        surface=SURFACE_CREDENTIALS,
        retry=RETRY_AFTER_RESET,
        # An auth refusal — the nature the classifier's own docstring
        # assigns to this class of signal, which it cannot see here
        # because the durable record carries no auth error code.
        nature_hint=FailureNature.PLATFORM_REFUSAL,
        grounded_in=(
            "inner executor error: Failed to authenticate: OAuth session expired and "
            "could not be refreshed"
        ),
    ),
    FailurePattern(
        key="oauth_refresh_contention",
        pattern=re.compile(r"failed to refresh oauth token", re.IGNORECASE),
        surface=SURFACE_CREDENTIALS,
        retry=RETRY_NOW,
        nature_hint=FailureNature.TRANSIENT,
        grounded_in=(
            "inner executor error: Failed to refresh OAuth token: another Claude Code "
            "process is refreshing it ... This is usually transient; retry in a minute"
        ),
    ),
    FailurePattern(
        key="harness_startup_timeout",
        pattern=re.compile(r"never started a thread|timed out during handshake", re.IGNORECASE),
        surface=SURFACE_HARNESS_STARTUP,
        retry=RETRY_NOW,
        nature_hint=FailureNature.TRANSIENT,
        grounded_in=(
            "inner executor error: Codex native thread never started: Codex app-server "
            "never started a thread (startup timed out: TimeoutError) AND "
            '"timed out during handshake"'
        ),
    ),
    FailurePattern(
        key="model_unavailable",
        pattern=re.compile(r"issue with the selected model", re.IGNORECASE),
        surface=SURFACE_MODEL_ROUTING,
        retry=RETRY_NEVER,
        # Neither the agent's attempt nor a policy DENY: the route was
        # configured to a model this account cannot reach. Left open
        # rather than forced into a bucket that would mislead triage.
        nature_hint=None,
        grounded_in=(
            "inner executor error: There's an issue with the selected model (<model>). "
            "It may not exist or you may not have access to it. — observed for three "
            "different model ids"
        ),
    ),
    FailurePattern(
        key="acp_response_timeout",
        pattern=re.compile(r"timeout waiting for acp response", re.IGNORECASE),
        surface=SURFACE_HARNESS_PROTOCOL,
        retry=RETRY_NOW,
        nature_hint=FailureNature.TRANSIENT,
        grounded_in="inner executor error: Timeout waiting for ACP response",
    ),
    FailurePattern(
        key="upstream_overloaded",
        pattern=re.compile(r"upstream error from .+|temporarily overloaded", re.IGNORECASE),
        surface=SURFACE_UPSTREAM_PROVIDER,
        retry=RETRY_NOW,
        nature_hint=FailureNature.TRANSIENT,
        grounded_in=(
            "inner executor error: Upstream error from Nvidia: Service temporarily overloaded"
        ),
    ),
    # The three below come from the desktop instance's own store
    # (AppData/Roaming/Familiar Studio/backend/chat.db), which the first
    # mining pass never read: all 14 of its durable failures came back
    # unattributed because the pattern set had only seen the WSL corpus.
    # Two of its messages -- an SDK connect that failed with exit code 1
    # and no stderr, and a bare runner exit code -- are left unattributed:
    # neither says whether retrying would change anything, and a pattern
    # that cannot state a retry disposition has nothing to add.
    FailurePattern(
        key="native_harness_unsupported_host",
        pattern=re.compile(r"terminal \(tmux/pty\) is not supported on", re.IGNORECASE),
        surface=SURFACE_HARNESS_UNSUPPORTED,
        retry=RETRY_NEVER,
        # The platform declined to start the harness at all; no attempt
        # was ever dispatched.
        nature_hint=FailureNature.PLATFORM_REFUSAL,
        grounded_in=(
            "Native Codex terminal (tmux/PTY) is not supported on Windows. Use an "
            "SDK-based harness (e.g. claude-sdk, cursor, copilot, or codex) for this "
            "agent, or run it on Linux/macOS. — observed for the codex, claude and "
            "opencode native harnesses on the desktop host"
        ),
    ),
    FailurePattern(
        key="sdk_connect_timeout",
        pattern=re.compile(r"sdk client connect timed out", re.IGNORECASE),
        surface=SURFACE_HARNESS_STARTUP,
        retry=RETRY_NOW,
        nature_hint=FailureNature.TRANSIENT,
        grounded_in=(
            "Claude SDK client connect timed out after 60s. CLI stderr tail: "
            "(no CLI stderr captured)"
        ),
    ),
    FailurePattern(
        key="provider_authentication_failed",
        pattern=re.compile(r"provider authentication failed|authentication_failed", re.IGNORECASE),
        surface=SURFACE_CREDENTIALS,
        # A human has to log the CLI back in: the same call cannot
        # succeed, a later one can.
        retry=RETRY_AFTER_RESET,
        nature_hint=FailureNature.PLATFORM_REFUSAL,
        grounded_in=(
            "inner executor error: Claude SDK provider authentication failed "
            "(authentication_failed, status=401). Check your Claude CLI login status"
        ),
    ),
)


@dataclass(frozen=True, slots=True)
class PatternMatch:
    """The pattern layer's read of one normalized message."""

    key: str
    surface: str
    retry: str
    nature_hint: FailureNature | None


#: What an unmatched message gets: attributed to nothing, no retry
#: opinion, no nature. Deliberately not a guess.
UNMATCHED = PatternMatch(
    key="",
    surface=SURFACE_UNATTRIBUTED,
    retry=RETRY_UNKNOWN,
    nature_hint=None,
)


def match_pattern(normalized_message: str) -> PatternMatch:
    """Read a normalized message through the grounded pattern set.

    :param normalized_message: Output of
        :func:`omnigent.failure_ledger.normalization.normalize_message`.
    :returns: The first matching :class:`PatternMatch`, or
        :data:`UNMATCHED` when nothing matches. Never raises for a
        string input; a non-string is a programming error.
    """
    if not isinstance(normalized_message, str):
        raise TypeError("normalized_message is not a str")
    for pattern in _PATTERNS:
        if pattern.pattern.search(normalized_message):
            return PatternMatch(
                key=pattern.key,
                surface=pattern.surface,
                retry=pattern.retry,
                nature_hint=pattern.nature_hint,
            )
    return UNMATCHED


def pattern_inventory() -> tuple[tuple[str, str, str, str], ...]:
    """Return ``(key, surface, retry, grounded_in)`` for every pattern.

    Exposed so a reviewer can audit the claim that every pattern rests
    on a real observation, without reading regexes.
    """
    return tuple((item.key, item.surface, item.retry, item.grounded_in) for item in _PATTERNS)
