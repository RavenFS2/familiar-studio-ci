"""Real Git and real command execution through the delivery acceptance consumer."""

import httpx
import pytest

from omnigent.inner.datamodel import OSEnvSpec
from omnigent.inner.os_env import create_os_environment
from omnigent.orchestration.adaptive_delivery import content_digest, packet_paths
from omnigent.runner.adaptive_checks import observe_delivery
from omnigent.runner.adaptive_delivery import prepare_workspace, snapshot
from tests.runner.test_acceptance_execution import _FAIL, _PASS
from tests.runner.test_adaptive_delivery import git, packet
from tests.runner.test_adaptive_delivery import repository as repository_fixture


@pytest.fixture(name="repository")
def git_repository(tmp_path):
    return repository_fixture.__wrapped__(tmp_path)


def seal(p):
    p.pop("digest", None)
    p["digest"] = content_digest(p)
    return p


async def check(p, *, policy="POLICY_ACTION_ALLOW", missing=False):
    from pathlib import Path

    path = Path(packet_paths(p)["workspace"])

    def response(request):
        if request.url.path.endswith("/policies/evaluate"):
            return httpx.Response(200, json={"result": policy})
        return httpx.Response(200, json={"packet": p})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(response), base_url="http://fixture"
    ) as client:
        return await observe_delivery(
            p,
            server_client=client,
            conversation_id="fixture",
            os_env_factory=lambda: (
                None
                if missing
                else create_os_environment(OSEnvSpec(type="caller_process", cwd=str(path)))
            ),
            workspace=path,
        )


@pytest.mark.asyncio
async def test_real_writer_review_qa_and_promotion_preserve_exact_artifact(repository):
    p = seal({**packet(repository), "acceptance": {"kind": "command", "spec": {"command": _PASS}}})
    root = prepare_workspace(p)
    (root / "src/file.py").write_text("print(2)\n")
    observed = await check(p)
    assert observed.outcome == "passed"
    candidate = observed.detail["delivery"]["revision"]
    reviewer = seal(
        {
            **p,
            "task_id": "c" * 32,
            "role": "reviewer",
            "scope": "",
            "write_scope": [],
            "candidate_revision": candidate,
        }
    )
    prepare_workspace(reviewer)
    assert (await check(reviewer)).detail["delivery"]["revision"] == candidate
    qa = seal(
        {
            **reviewer,
            "task_id": "d" * 32,
            "role": "qa",
            "quality_floor": [{"id": "product", "minimum": 1, "check": p["acceptance"]}],
        }
    )
    prepare_workspace(qa)
    assert (await check(qa)).detail["delivery"]["quality_checks"]["product"]["outcome"] == "passed"
    promoter = seal(
        {
            **reviewer,
            "task_id": "e" * 32,
            "role": "promoter",
            "acceptance": {"kind": "command", "spec": {"command": "git status --porcelain"}},
        }
    )
    assert git(repository, "rev-parse", "HEAD") == p["canonical_base"]
    promoted = await check(promoter)
    assert promoted.outcome == "passed", promoted.detail
    assert git(repository, "rev-parse", "HEAD") == candidate


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["policy", "missing", "check"])
async def test_no_promotion_after_denial_missing_dependency_or_failed_preflight(
    repository, failure
):
    p = packet(repository)
    root = prepare_workspace(p)
    (root / "src/file.py").write_text("print(2)\n")
    candidate = snapshot(p)["revision"]
    promoter = seal(
        {
            **p,
            "role": "promoter",
            "scope": "",
            "candidate_revision": candidate,
            "acceptance": {
                "kind": "command",
                "spec": {"command": _FAIL if failure == "check" else _PASS},
            },
        }
    )
    result = await check(
        promoter,
        policy="POLICY_ACTION_DENY" if failure == "policy" else "POLICY_ACTION_ALLOW",
        missing=failure == "missing",
    )
    assert result.outcome != "passed"
    assert git(repository, "rev-parse", "HEAD") == p["canonical_base"]
