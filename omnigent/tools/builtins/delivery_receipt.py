"""Built-in tool: record a durable delivery receipt (FS-OMNI-12).

User-enablable via ``tools.builtins`` (name ``delivery_receipt``) and
runner-dispatched via the ``_DELIVERY_RECEIPT_TOOLS`` branch, which POSTs
the arguments to the server's FS-OMNI-11 route
(``POST /v1/sessions/{caller}/delivery-receipts``). The caller session is
the PARENT: an orchestrator (e.g. ``examples/fs-lead``) names two of its
own direct child sessions — the implementer and the independent reviewer —
and the SERVER resolves their identity, model, and provider family from
its own conversation records. The candidate, evidence pointers, review
content (including verdict), and target digest remain caller-reported;
the receipt marks that provenance explicitly and does not claim the
server observed either workspace tree.

The evaluation itself is the pure FS-OMNI-10 gate
(:mod:`omnigent.orchestration.artifact_bound_delivery_gate`). Every gate
refusal — digest mismatch, unapproved review, target drift, dependent
provider families — is persisted as a ``NOT_READY`` receipt and returned
as the tool result, because the refusal IS the durable evidence. The
receipt is a report, not an actuator: ``READY_FOR_HUMAN_MERGE`` means the
pure gate passed for submitted facts, not that the server attested those
facts; no merge/Git/mutation path exists here.
"""

from __future__ import annotations

from typing import Any

from omnigent.tools.base import Tool

_SHA256_PATTERN = r"^[0-9a-f]{64}$"

_EVIDENCE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "maxLength": 64},
        "reference": {"type": "string", "maxLength": 2048},
        "succeeded": {"type": "boolean"},
    },
    "required": ["kind", "reference", "succeeded"],
    "additionalProperties": False,
}


class DeliveryReceiptTool(Tool):
    """Schema-only builtin; execution lives in the runner dispatch branch."""

    def __init__(self, config: dict[str, str] | None = None) -> None:
        self._config = config or {}

    @classmethod
    def name(cls) -> str:
        """
        :returns: ``"delivery_receipt"``.
        """
        return "delivery_receipt"

    @classmethod
    def description(cls) -> str:
        """
        :returns: Human-readable description of the tool.
        """
        return (
            "Record an append-only delivery receipt for a candidate produced "
            "by one child session with review content attributed to another. The "
            "server resolves both children's identity and provider family "
            "from its own records, evaluates the artifact-bound delivery "
            "gate (digests, independent APPROVE, target drift), and persists "
            "the READY_FOR_HUMAN_MERGE / NOT_READY decision immutably. "
            "Candidate, evidence, review verdict, and target digest are "
            "caller-reported rather than server-observed. Returns the stored "
            "receipt including outcome, reason_codes, and provenance flags; "
            "replaying the same request returns the original receipt."
        )

    def get_schema(self) -> dict[str, Any]:
        """
        Return the OpenAI-format tool schema.

        :returns: Tool schema mirroring the FS-OMNI-11 REST request body.
        """
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "implementer_conversation_id": {
                            "type": "string",
                            "maxLength": 64,
                            "description": ("Direct child session that produced the candidate."),
                        },
                        "reviewer_conversation_id": {
                            "type": "string",
                            "maxLength": 64,
                            "description": (
                                "Direct child session to which the caller attributes "
                                "the submitted review. The server resolves its model "
                                "and requires a different provider family, but does "
                                "not observe the review contents."
                            ),
                        },
                        "artifacts": {
                            "type": "array",
                            "maxItems": 1024,
                            "description": "The candidate's artifact set.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "path": {"type": "string", "maxLength": 4096},
                                    "sha256": {"type": "string", "maxLength": 128},
                                    "size_bytes": {"type": "integer"},
                                },
                                "required": ["path", "sha256", "size_bytes"],
                                "additionalProperties": False,
                            },
                        },
                        "candidate_digest": {
                            "type": "string",
                            "pattern": _SHA256_PATTERN,
                            "description": (
                                "Aggregate artifact-set digest as computed by "
                                "compute_artifact_set_digest; the server recomputes "
                                "and refuses on mismatch."
                            ),
                        },
                        "self_check_evidence": _EVIDENCE_SCHEMA,
                        "review": {
                            "type": "object",
                            "properties": {
                                "reviewed_candidate_digest": {
                                    "type": "string",
                                    "pattern": _SHA256_PATTERN,
                                },
                                "reviewed_target_digest": {
                                    "type": "string",
                                    "pattern": _SHA256_PATTERN,
                                },
                                "verdict": {
                                    "type": "string",
                                    "maxLength": 64,
                                    "description": "Only the exact string APPROVE approves.",
                                },
                                "review_evidence": _EVIDENCE_SCHEMA,
                                "pre_tree_digest": {
                                    "type": "string",
                                    "pattern": _SHA256_PATTERN,
                                },
                                "post_tree_digest": {
                                    "type": "string",
                                    "pattern": _SHA256_PATTERN,
                                },
                            },
                            "required": [
                                "reviewed_candidate_digest",
                                "reviewed_target_digest",
                                "verdict",
                                "review_evidence",
                                "pre_tree_digest",
                                "post_tree_digest",
                            ],
                            "additionalProperties": False,
                        },
                        "current_target_digest": {
                            "type": "string",
                            "pattern": _SHA256_PATTERN,
                            "description": (
                                "The merge target digest reported by the caller. "
                                "The server does not independently observe the target tree."
                            ),
                        },
                    },
                    "required": [
                        "implementer_conversation_id",
                        "reviewer_conversation_id",
                        "artifacts",
                        "candidate_digest",
                        "self_check_evidence",
                        "review",
                        "current_target_digest",
                    ],
                    "additionalProperties": False,
                },
            },
        }
