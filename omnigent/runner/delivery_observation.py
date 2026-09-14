"""Rehash candidate/review/target files on the host that owns the workspace."""

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import httpx

from omnigent.orchestration.delivery_evidence import delivery_checks, validate_delivery_observation
from omnigent.runner.delivery_receipt_prep import prepare_artifacts
from omnigent.runner.mission_evidence import load_receipt_facts


def _read_document(task: dict[str, Any], check: dict[str, Any], workspace: Path) -> str:
    raw = task.get("acceptance", {}).get("spec", {}).get("path")
    if not isinstance(raw, str) or not raw:
        raise ValueError("EVIDENCE_PATH_REQUIRED")
    path = (workspace / raw).resolve()
    if not path.is_relative_to(workspace.resolve()):
        raise ValueError("EVIDENCE_OUTSIDE_WORKSPACE")
    with path.open("rb") as handle:
        content = handle.read(1_048_577)
    if len(content) > 1_048_576 or hashlib.sha256(content).hexdigest() != check.get(
        "detail", {}
    ).get("sha256"):
        raise ValueError("EVIDENCE_DOCUMENT_CHANGED")
    return content.decode("utf-8")


async def prepare_delivery_observation(
    args: dict[str, Any],
    *,
    client: httpx.AsyncClient,
    conversation_id: str,
    workspace: Path | None,
) -> None:
    # A model cannot smuggle an attestation through the schema-only tool.
    args.pop("verification", None)
    refs = args.get("task_evidence")
    if refs is None:
        return
    if not isinstance(refs, dict) or workspace is None:
        raise ValueError("PLATFORM_EVIDENCE_REQUIRED")
    facts = await load_receipt_facts(list(refs.values()), client)
    checks = delivery_checks(args, facts, conversation_id)
    documents = {}
    for role in ("review", "target"):
        task = facts[refs[role]["task_id"]][0]
        documents[f"{role}_document"] = await asyncio.to_thread(
            _read_document, task, checks[role], workspace
        )
    args["verification"] = {"version": 1, **documents}
    validate_delivery_observation(args, facts, conversation_id)
    target = json.loads(documents["target_document"])
    await asyncio.to_thread(prepare_artifacts, target["artifacts"], workspace=workspace)
