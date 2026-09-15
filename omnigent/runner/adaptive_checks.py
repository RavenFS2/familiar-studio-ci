"""Platform-owned delivery effects inside the ordinary Task acceptance consumer."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

from omnigent.orchestration.adaptive_delivery import packet_paths
from omnigent.orchestration.project_work_queue import queue_assignment
from omnigent.orchestration.task_acceptance import (
    CHECK_FAILED,
    CHECK_NOT_EVALUATED,
    CHECK_PASSED,
    PROVENANCE_PLATFORM_OBSERVED,
)
from omnigent.runner.adaptive_delivery import promote, snapshot, workspace_path


async def observe_delivery(packet, *, server_client, conversation_id, os_env_factory, workspace):
    from omnigent.runner.acceptance_execution import (
        AcceptanceObservation,
        evaluate_command_gate,
        observe_artifact,
        observe_command,
    )

    queue_assignment({"task_id": packet["task_id"], "packet": packet})
    spec = packet["acceptance"]["spec"]
    expected = Path(packet_paths(packet)["workspace"])
    if workspace is None or workspace.resolve() != expected.resolve():
        return AcceptanceObservation(
            CHECK_NOT_EVALUATED, {"reason": "Delivery workspace binding changed"}
        )
    denial = await evaluate_command_gate(server_client, conversation_id, spec["command"])
    if denial:
        return AcceptanceObservation(CHECK_NOT_EVALUATED, {"reason": denial})
    os_env = os_env_factory()
    if os_env is None:
        return AcceptanceObservation(CHECK_NOT_EVALUATED, {"reason": "no OS environment"})
    try:
        # A criterion has one meaning for writer, reviewer and QA regardless of
        # their file-tool working directory. Preserve the configured host sandbox.
        os_env.cwd = workspace_path(packet)
        # The promoter runs only a frozen read-only preflight before the CAS.
        # All product checks already passed in the independent QA workspace.
        before = (
            None if packet["role"] == "promoter" else await asyncio.to_thread(snapshot, packet)
        )
        if (
            packet["role"] in {"promoter", "reconciler"}
            and spec["command"] == "git status --porcelain"
        ):
            # Worker sandboxes intentionally hide .git. Canonical Git inspection,
            # like the CAS itself, belongs to the admitted platform consumer.
            preflight = await asyncio.to_thread(snapshot, {**packet, "role": "reconciler"})
            result = AcceptanceObservation(
                CHECK_PASSED,
                {
                    "command": spec["command"],
                    "platform_git_preflight": preflight,
                },
            )
        else:
            result = await observe_command(spec, os_env=os_env, conversation_id=conversation_id)
        quality = {}
        if packet["role"] == "qa":
            for predicate in packet["quality_floor"]:
                criterion = predicate["check"]
                if criterion["kind"] == "command":
                    refusal = await evaluate_command_gate(
                        server_client, conversation_id, criterion["spec"]["command"]
                    )
                    measured = (
                        AcceptanceObservation(CHECK_NOT_EVALUATED, {"reason": refusal})
                        if refusal
                        else await observe_command(
                            criterion["spec"], os_env=os_env, conversation_id=conversation_id
                        )
                    )
                else:
                    measured = await asyncio.to_thread(
                        observe_artifact, criterion["spec"], workspace=workspace_path(packet)
                    )
                quality[predicate["id"]] = {
                    "outcome": measured.outcome,
                    "provenance": PROVENANCE_PLATFORM_OBSERVED,
                    "detail": measured.detail,
                }
                if measured.outcome != CHECK_PASSED:
                    result = AcceptanceObservation(
                        CHECK_FAILED, {"reason": "Mandatory quality floor failed"}
                    )
        if packet["role"] == "promoter":
            if result.outcome != CHECK_PASSED:
                return result
            fresh = await server_client.post(
                f"/v1/project-governance/{conversation_id}",
                json={
                    "action": "queue_execution_context",
                    "payload": {"task_id": packet["task_id"]},
                    "expected_revision": 0,
                },
                timeout=30.0,
            )
            if fresh.status_code != 200 or fresh.json().get("packet") != packet:
                return AcceptanceObservation(
                    CHECK_NOT_EVALUATED, {"reason": "Promotion authority changed"}
                )
            await asyncio.to_thread(promote, packet, packet["candidate_revision"])
        after = await asyncio.to_thread(snapshot, packet)
        if quality:
            after["quality_checks"] = quality
        result.detail["delivery"] = after
        if before and any(
            before.get(k) != after.get(k) for k in ("revision", "artifacts", "clean")
        ):
            return AcceptanceObservation(
                CHECK_FAILED,
                {**result.detail, "reason": "Acceptance changed the delivery candidate"},
            )
        return result
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        uncertain = packet["role"] == "promoter"
        return AcceptanceObservation(
            CHECK_NOT_EVALUATED if uncertain else CHECK_FAILED,
            {"reason": str(exc)[:1000], "delivery_uncertain": uncertain},
        )
    finally:
        os_env.close()
