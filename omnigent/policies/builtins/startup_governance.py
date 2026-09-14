"""Built-in *startup governance* judge — the council's stage artifacts.

The startup kernels in :mod:`omnigent.orchestration` decide how a task is
sized, whether a debate was legitimate, whether a blueprint is legal and
whether the protocol may advance. Until now the only thing that reached
them was a chair choosing to type
``python -m omnigent.orchestration.checker``: the enforcement lived in
prose in ``examples/fs-council/skills/startup-council/SKILL.md``, and the
verdict came back as shell output nothing could attribute. A chair that
skipped the check, or reported a verdict it never got, looked exactly
like one that complied.

This module puts the same evaluation on the write path instead. Every
stage of the startup protocol ends by writing one JSON artifact under
``.fs-council/``; the kernel judges that artifact *as it is written*,
inside the runtime, on the same contract the CLI uses
(:func:`omnigent.orchestration.checker.check_document`). An invalid
fingerprint, an under-sized council, a blueprint that lets a writer
review itself — none of them can be recorded, whatever the chair says it
did. Nothing here depends on the agent remembering to ask.

Two callables, because the two tools carry different arguments:
:func:`judge_stage_document` judges a whole-file write, and
:func:`judge_stage_edit` refuses a *partial* edit of an artifact that was
validated whole — otherwise a chair could write a legal blueprint and
then patch the roster past the gate.

Declaring both (see :data:`DEFAULT_BINDINGS`)::

    guardrails:
      policies:
        startup_governance:
          type: function
          on: [tool_call]
          function:
            path: omnigent.policies.builtins.governance_kernels.governance_kernels_policy
            arguments:
              report_only: false
              ask_at: ELEVATED
              deny_at: CRITICAL
              kernels:
                - name: startup_stage_document
                  path: omnigent.policies.builtins.startup_governance.judge_stage_document
                  applies_to_tools: [sys_os_write]
                  inputs:
                    path: data.arguments.path
                    content: data.arguments.content
                  severity_by_outcome:
                    NOT_A_STAGE_DOCUMENT: CLEAR
                    VALID: CLEAR
                    ADVANCED: CLEAR
                    DEGRADED: NOTICE
                    INVALID: CRITICAL
                    MALFORMED: CRITICAL
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from omnigent.orchestration.checker import (
    KIND_COUNCIL_DEBATE,
    KIND_FINGERPRINT,
    KIND_PROTOCOL_TRANSITION,
    KIND_STARTUP_CHAIN,
    KIND_TEAM_BLUEPRINT,
    check_document,
)

# ── Outcomes owned by this adapter ────────────────────────────────────────────

#: The write did not target a stage artifact; the kernels have no opinion.
NOT_A_STAGE_DOCUMENT = "NOT_A_STAGE_DOCUMENT"

#: A stage artifact was edited in place rather than rewritten whole, so no
#: kernel saw the document that resulted.
UNVALIDATED_EDIT = "UNVALIDATED_EDIT"

#: Reason code carried by :data:`UNVALIDATED_EDIT`.
STAGE_DOCUMENT_EDITED_IN_PLACE = "STAGE_DOCUMENT_EDITED_IN_PLACE"

#: Reason code for a stage artifact whose bytes are not JSON at all.
STAGE_DOCUMENT_NOT_JSON = "STAGE_DOCUMENT_NOT_JSON"

#: Outcome for a stage artifact whose bytes are not JSON at all.
MALFORMED = "MALFORMED"

# ── Where the stage artifacts live ────────────────────────────────────────────

#: Directory the startup skill keeps its receipts in.
STAGE_DIRECTORY = ".fs-council"

#: Artifact file name → the checker kind that judges it. The names are the
#: ones ``startup-council/SKILL.md`` tells the chair to write.
STAGE_DOCUMENTS: dict[str, str] = {
    "fingerprint.json": KIND_FINGERPRINT,
    "debate.json": KIND_COUNCIL_DEBATE,
    "blueprint.json": KIND_TEAM_BLUEPRINT,
    "protocol.json": KIND_PROTOCOL_TRANSITION,
    "startup-chain.json": KIND_STARTUP_CHAIN,
}


@dataclass(frozen=True, slots=True)
class StageDecision:
    """
    One verdict about one stage artifact.

    Carries the shape every kernel in :mod:`omnigent.orchestration`
    returns — an outcome and canonically ordered reason codes — so the
    attachment layer reads it the same way it reads a kernel's own
    decision.

    :param outcome: The checker's outcome, or one of this module's own.
    :param reason_codes: The kernel's reason codes, in its order.
    :param kind: The checker kind that judged it, or ``None`` when the
        write was not a stage artifact.
    """

    outcome: str
    reason_codes: tuple[str, ...] = ()
    kind: str | None = None


def stage_kind(path: object) -> str | None:
    """
    Return the checker kind for a written path, if it is a stage artifact.

    Matching is on the parent directory and file name, so it holds for an
    absolute path, a relative one, and either separator. A file with a
    stage name somewhere else is not a stage artifact: the council's
    receipts live in one directory by contract.

    :param path: The ``path`` argument of the write, as the event carried
        it — any non-string is simply not a stage artifact.
    :returns: The checker kind, or ``None``.
    """
    if not isinstance(path, str) or not path:
        return None
    segments = [segment for segment in path.replace("\\", "/").split("/") if segment]
    if len(segments) < 2:
        return None
    if segments[-2] != STAGE_DIRECTORY:
        return None
    return STAGE_DOCUMENTS.get(segments[-1])


def judge_stage_document(*, path: object, content: object) -> StageDecision:
    """
    Judge one whole-file write of a council stage artifact.

    Total by construction: it runs on the enforcement path, where a raise
    would be an outage, so a non-string payload and undecodable JSON both
    become verdicts.

    :param path: The write's target path.
    :param content: The full file contents being written.
    :returns: A :class:`StageDecision`. Writes outside ``.fs-council/``
        return :data:`NOT_A_STAGE_DOCUMENT` and are not judged.
    """
    kind = stage_kind(path)
    if kind is None:
        return StageDecision(outcome=NOT_A_STAGE_DOCUMENT)
    if not isinstance(content, str):
        return StageDecision(
            outcome=MALFORMED,
            reason_codes=(STAGE_DOCUMENT_NOT_JSON,),
            kind=kind,
        )
    try:
        payload = json.loads(content)
    except (json.JSONDecodeError, ValueError):
        return StageDecision(
            outcome=MALFORMED,
            reason_codes=(STAGE_DOCUMENT_NOT_JSON,),
            kind=kind,
        )
    report = check_document(kind, payload)
    codes = report.get("reason_codes") or ()
    return StageDecision(
        outcome=str(report.get("outcome", MALFORMED)),
        reason_codes=tuple(str(code) for code in codes),
        kind=kind,
    )


def judge_stage_edit(*, path: object) -> StageDecision:
    """
    Refuse a partial edit of an artifact that was validated whole.

    A stage artifact is judged by its complete document. Patching one in
    place produces a document no kernel ever saw, which is the cheapest
    way around the gate: write a legal blueprint, then edit the roster.

    :param path: The edit's target path.
    :returns: A :class:`StageDecision`; :data:`NOT_A_STAGE_DOCUMENT` for
        every other file.
    """
    kind = stage_kind(path)
    if kind is None:
        return StageDecision(outcome=NOT_A_STAGE_DOCUMENT)
    return StageDecision(
        outcome=UNVALIDATED_EDIT,
        reason_codes=(STAGE_DOCUMENT_EDITED_IN_PLACE,),
        kind=kind,
    )


# ── The declaration that puts the kernels on the path ─────────────────────────

#: Severity map shared by both bindings. ``DEGRADED`` is a notice, not a
#: failure: the kernels use it for a council that holds in every respect
#: except provider diversity the environment could not supply.
SEVERITY_BY_OUTCOME: dict[str, str] = {
    NOT_A_STAGE_DOCUMENT: "CLEAR",
    "VALID": "CLEAR",
    "ADVANCED": "CLEAR",
    "DEGRADED": "NOTICE",
    UNVALIDATED_EDIT: "ELEVATED",
    "INVALID": "CRITICAL",
    MALFORMED: "CRITICAL",
}

#: Ready-made bindings for ``governance_kernels_policy``. A bundle points
#: its declaration at these rather than restating the paths, so wiring a
#: council cannot drift from what this module actually judges.
DEFAULT_BINDINGS: list[dict[str, Any]] = [
    {
        "name": "startup_stage_document",
        "path": "omnigent.policies.builtins.startup_governance.judge_stage_document",
        "applies_to_tools": ["sys_os_write"],
        "inputs": {"path": "data.arguments.path", "content": "data.arguments.content"},
        "severity_by_outcome": dict(SEVERITY_BY_OUTCOME),
    },
    {
        "name": "startup_stage_edit",
        "path": "omnigent.policies.builtins.startup_governance.judge_stage_edit",
        "applies_to_tools": ["sys_os_edit"],
        "inputs": {"path": "data.arguments.path"},
        "severity_by_outcome": dict(SEVERITY_BY_OUTCOME),
    },
]


# ── Registry ──────────────────────────────────────────────────────────────────

# Both entries are ``internal_only``: these are kernels, not policies. They
# take a path and a document rather than a policy event, so attaching one
# directly would break at the first call. They are listed so the registry
# records what the gate can bind — the binding itself is DEFAULT_BINDINGS.
POLICY_REGISTRY = [
    {
        "handler": "omnigent.policies.builtins.startup_governance.judge_stage_document",
        "name": "Startup Stage Document",
        "description": (
            "Judges a council stage artifact (.fs-council/*.json) as it is written, "
            "on the same contract as python -m omnigent.orchestration.checker. "
            "Bound through governance_kernels_policy; see DEFAULT_BINDINGS."
        ),
        "params_schema": {"type": "object", "properties": {}},
        "internal_only": True,
    },
    {
        "handler": "omnigent.policies.builtins.startup_governance.judge_stage_edit",
        "name": "Startup Stage Edit",
        "description": (
            "Refuses an in-place edit of a council stage artifact, which would "
            "produce a document no kernel validated. Bound through "
            "governance_kernels_policy; see DEFAULT_BINDINGS."
        ),
        "params_schema": {"type": "object", "properties": {}},
        "internal_only": True,
    },
]
