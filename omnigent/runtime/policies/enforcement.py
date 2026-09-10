"""
``_enforce_policy`` — thin call-site wrapper for the engine.

Called from the four enforcement sites (input, tool_call,
tool_result, output) in the workflow. Per POLICIES.md §5, this
helper does NOT apply label writes — the engine handles ALLOW
and DENY paths internally, and :func:`_await_policy_approval`
(Phase 8) applies ASK writes on approval. Wrapping the
evaluate call in a named helper keeps the enforcement-site
branching tight and gives observability a single symbol to
hook on later.

That observability hook now exists as the optional signed
Decision Dossier (:mod:`omnigent.runtime.decision_dossier`).
When ``OMNIGENT_DECISION_DOSSIER`` is set, each resolved policy
decision is recorded as a tamper-evident, Ed25519-signed
dossier. It is strictly best-effort: the recorder never raises
into this path and never changes the decision — the audit layer
must not be able to alter, block, or delay enforcement.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from typing import Any

from omnigent.policies.types import EvaluationContext, PolicyResult
from omnigent.runtime.policies.engine import PolicyEngine

_logger = logging.getLogger(__name__)


async def _enforce_policy(
    engine: PolicyEngine,
    ctx: EvaluationContext,
) -> PolicyResult:
    """
    Evaluate the engine for one phase and return the composed
    decision.

    :param engine: The per-workflow :class:`PolicyEngine`.
    :param ctx: The evaluation context the caller assembled
        (phase, content, resolved tool_name).
    :returns: The composed :class:`PolicyResult` — callers
        branch on :attr:`PolicyResult.action` to handle
        ALLOW / ASK / DENY at the enforcement site.
    """
    result = await engine.evaluate(ctx)
    _record_decision_dossier(ctx, result)
    return result


def _dossier_mode() -> str | None:
    """Resolve the dossier recording mode from the environment.

    ``OMNIGENT_DECISION_DOSSIER`` unset / ``0`` / ``off`` / ``false`` / ``no``
    → disabled (``None``); ``all`` → record every decision; any other truthy
    value → ``"interventions"`` (record only ASK / DENY, the decisions where
    policy actually intervened — ALLOWs dominate and are rarely worth signing).
    """
    val = os.environ.get("OMNIGENT_DECISION_DOSSIER", "").strip().lower()
    if val in ("", "0", "off", "false", "no"):
        return None
    if val == "all":
        return "all"
    return "interventions"


def _record_decision_dossier(ctx: EvaluationContext, result: PolicyResult) -> bool:
    """Best-effort: record a signed dossier for a resolved policy decision.

    Returns whether a dossier was written. NEVER raises — any failure is
    logged and swallowed so the audit layer cannot affect enforcement.

    :param ctx: The evaluation context (tool, arguments, actor, phase).
    :param result: The composed policy decision.
    :returns: ``True`` iff a dossier was signed and appended.
    """
    mode = _dossier_mode()
    if mode is None:
        return False
    try:
        action = result.action.value  # "allow" / "ask" / "deny"
        if mode == "interventions" and action == "allow":
            return False
        # Imported lazily so the dossier subsystem (and its cryptography
        # dependency) is only pulled in when recording is actually enabled.
        from omnigent.runtime.decision_dossier import (
            record_decision,
            verdict_from_policy_outcome,
        )

        phase = getattr(ctx.phase, "value", str(ctx.phase))
        tool = ctx.tool_name or f"phase:{phase}"
        execution_context = {
            k: v
            for k, v in {
                "phase": phase,
                "model": ctx.model,
                "harness": ctx.harness,
                "run_as": (ctx.actor or {}).get("run_as"),
            }.items()
            if v
        }
        record_decision(
            tool=tool,
            verdict=verdict_from_policy_outcome(action),
            request=_safe_request(ctx),
            reason_codes=tuple(result.deciding_policies or ()),
            policy_id=result.deciding_policy,
            # This seam records the policy decision before an ASK is approved;
            # run_as identifies the requester, never a human approver.
            approver=None,
            execution_context=execution_context,
        )
        return True
    except Exception:
        # Audit is best-effort: any failure here must never break enforcement.
        _logger.warning("decision dossier recording failed; enforcement unaffected", exc_info=True)
        return False


def _safe_request(ctx: EvaluationContext) -> dict[str, Any]:
    """A JSON-safe projection of the evaluated request for hashing.

    Only hashes and byte counts leave this function. Hash the complete content
    before projecting it so two large requests that differ after an arbitrary
    display limit cannot collapse to the same signed request identity.
    """
    phase = getattr(ctx.phase, "value", str(ctx.phase))
    content_repr = json.dumps(ctx.content, sort_keys=True, default=str, ensure_ascii=False)
    content_bytes = content_repr.encode("utf-8")
    return {
        "tool": ctx.tool_name,
        "phase": str(phase),
        "content_sha256": hashlib.sha256(content_bytes).hexdigest(),
        "content_bytes": len(content_bytes),
    }
