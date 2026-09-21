"""Blocked attempts pause the Task instead of leaving it ``running``.

The incident, from the live store (2026-09-15)
----------------------------------------------

A WHOCPA worker's final acceptance check came back BLOCKED — the deploy
needed an access grant nobody had issued — and the worker's session went
idle. Its durable Task kept saying ``running``: the record described an
attempt in flight while nothing was in flight, the backlog metric counted
it toward "stalled" after six hours, and the only way out was a person
reading the transcript. Nothing in the lifecycle could say "paused on X".

The rule
--------

A check may report that the attempt is *blocked*, and it says on what:

- ``external`` — a dependency another person or system must deliver
  (a price, a credential, a decision, a server someone else operates);
- ``approval`` — a human approval the platform itself asked for (a policy
  ASK on the acceptance command, a gated deploy).

A blocked check is recorded like any other (append-only, stamped with the
attempt) and moves the Task to :data:`~omnigent.orchestration.task_acceptance.WAITING_EXTERNAL`
or :data:`~omnigent.orchestration.task_acceptance.WAITING_APPROVAL`. It
spends no attempt. The next ``task_check`` that can evaluate the criterion
resumes the *same* attempt: the runner moves the Task back to ``running``
and only then records the pass or failure, so the attempt counter never
moves for a pause. A paused attempt may be dropped (``abandoned``) but not
scored ``failed`` without resuming — a failure is a fact about an attempt
that ran.

Provenance is kept honest: a blocker the platform observed itself (the
policy gate withholding approval for the acceptance command) is
``platform_observed``; a blocker the agent reports is ``agent_reported``
and says so in the record.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from omnigent.orchestration.task_acceptance import (
    CHECK_BLOCKED,
    CHECK_NOT_EVALUATED,
    PROVENANCE_AGENT_REPORTED,
    PROVENANCE_PLATFORM_OBSERVED,
    WAITING_APPROVAL,
    WAITING_EXTERNAL,
)

#: Blocker kinds and the waiting state each one pauses the Task in.
BLOCKER_EXTERNAL = "external"
BLOCKER_APPROVAL = "approval"
BLOCKER_KINDS: tuple[str, ...] = (BLOCKER_EXTERNAL, BLOCKER_APPROVAL)
WAITING_STATE_FOR_BLOCKER: dict[str, str] = {
    BLOCKER_EXTERNAL: WAITING_EXTERNAL,
    BLOCKER_APPROVAL: WAITING_APPROVAL,
}

#: Longest ``waiting_on`` text kept on the record. It names the dependency;
#: the narrative belongs in the artifacts.
MAX_WAITING_ON_CHARS = 500

#: The reason prefix the runner's policy gate writes when the acceptance
#: command needs a human answer that has not arrived. Kept in step with
#: :func:`omnigent.runner.acceptance_execution.evaluate_command_gate`.
APPROVAL_PENDING_REASON_PREFIXES: tuple[str, ...] = (
    "approval not granted",
    "policy approval was not granted",
)


@dataclass(frozen=True, slots=True)
class Blocker:
    """Why an attempt cannot proceed right now.

    :param kind: One of :data:`BLOCKER_KINDS`.
    :param waiting_on: What has to happen for the attempt to resume, in
        plain words, at most :data:`MAX_WAITING_ON_CHARS`.
    :param provenance: Who established the blocker — the platform's own
        gate or the agent's report.
    """

    kind: str
    waiting_on: str
    provenance: str

    @property
    def waiting_state(self) -> str:
        """The task state this blocker pauses the attempt in."""
        return WAITING_STATE_FOR_BLOCKER[self.kind]

    def as_detail(self) -> dict[str, Any]:
        """The record written into the check's ``detail``."""
        return {"kind": self.kind, "waiting_on": self.waiting_on, "provenance": self.provenance}


def _clip(text: str) -> str:
    return text if len(text) <= MAX_WAITING_ON_CHARS else text[: MAX_WAITING_ON_CHARS - 1] + "…"


def detect_blocker(
    *,
    claimed_outcome: object,
    claimed_detail: Mapping[str, Any] | None,
    observation_outcome: str,
    observation_detail: Mapping[str, Any] | None,
) -> Blocker | None:
    """Decide whether this check describes a blocked attempt.

    The platform's own observation wins: when the acceptance command was
    held for a human answer, the blocker is ``approval`` and
    ``platform_observed`` regardless of what the agent claimed. Otherwise
    an agent may claim ``outcome="blocked"`` with
    ``detail.blocker = {"kind": external|approval, "waiting_on": "..."}``;
    a claim without a recognized kind or without ``waiting_on`` is not a
    blocker (the caller records it as whatever the observation says), so a
    vague "blocked" cannot park a Task without naming its dependency.

    :param claimed_outcome: The outcome the agent passed to ``task_check``.
    :param claimed_detail: The agent's ``detail`` argument.
    :param observation_outcome: What the runner observed, one of
        ``CHECK_OUTCOMES``.
    :param observation_detail: The runner's observation detail.
    :returns: The blocker, or ``None`` when the attempt is not blocked.
    """
    reason = (observation_detail or {}).get("reason")
    if (
        observation_outcome == CHECK_NOT_EVALUATED
        and isinstance(reason, str)
        and reason.startswith(APPROVAL_PENDING_REASON_PREFIXES)
    ):
        return Blocker(BLOCKER_APPROVAL, _clip(reason), PROVENANCE_PLATFORM_OBSERVED)
    if claimed_outcome != CHECK_BLOCKED or not isinstance(claimed_detail, Mapping):
        return None
    claim = claimed_detail.get("blocker")
    if not isinstance(claim, Mapping):
        return None
    kind = claim.get("kind")
    waiting_on = claim.get("waiting_on")
    if kind not in BLOCKER_KINDS or not isinstance(waiting_on, str) or not waiting_on.strip():
        return None
    return Blocker(str(kind), _clip(waiting_on.strip()), PROVENANCE_AGENT_REPORTED)


def resume_message(blocker_kind: str, attempt: object) -> str:
    """The instruction returned with a pause, so the next turn knows the contract."""
    return (
        f"Attempt {attempt} is paused ({WAITING_STATE_FOR_BLOCKER[blocker_kind]}); nothing "
        "was spent. When the blocker clears, call task_check again: the same attempt "
        "resumes and its pass or failure is recorded then. Use task_close(abandoned) "
        "if the work is dropped instead."
    )


__all__ = [
    "APPROVAL_PENDING_REASON_PREFIXES",
    "BLOCKER_APPROVAL",
    "BLOCKER_EXTERNAL",
    "BLOCKER_KINDS",
    "MAX_WAITING_ON_CHARS",
    "WAITING_STATE_FOR_BLOCKER",
    "Blocker",
    "detect_blocker",
    "resume_message",
]
