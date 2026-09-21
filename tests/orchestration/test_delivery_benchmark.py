import pytest

from omnigent.orchestration.project_work_queue import QueueError
from qa.adaptive_delivery.analysis import compare_matched_runs


def pairs(count):
    common = dict(  # noqa: C408 - readable shared fixture
        contract_digest="contract",
        starting_revision="revision",
        environment="fixture",
        resource_limits={"seconds": 600},
        acceptance_harness="same",
        terminal=True,
        blind_evaluation=True,
        quality_floor_pass=True,
        accepted=True,
        quality_score=1,
        wall_time_s=60,
        writer_execution_s=60,
        evidence_scope="deterministic_fixture",
    )
    return [
        {
            "control": {
                **common,
                "id": f"c{i}",
                "policy": "single_writer_control",
                "workspace": f"c{i}",
            },
            "adaptive": {
                **common,
                "id": f"a{i}",
                "policy": "adaptive",
                "workspace": f"a{i}",
                "wall_time_s": 40,
            },
        }
        for i in range(count)
    ]


def test_small_or_synthetic_evidence_does_not_promote_a_policy():
    assert compare_matched_runs(pairs(2))["status"] == "insufficient evidence"
    result = compare_matched_runs(pairs(10))
    assert result["confidence"] == 0.95 and result["speedup"] == 1.5
    assert result["promotion_eligible"] is False


def test_hard_quality_failure_cannot_be_offset_by_time():
    data = pairs(10)
    data[0]["adaptive"].update(quality_floor_pass=False, accepted=False, wall_time_s=1)
    result = compare_matched_runs(data)
    assert result["hard_quality_failures"] == 1 and not result["promotion_eligible"]


@pytest.mark.parametrize("field", ["workspace", "starting_revision", "contract_digest"])
def test_controls_must_be_equivalent_and_isolated(field):
    data = pairs(10)
    data[0]["adaptive"][field] = data[0]["control"][field] if field == "workspace" else "different"
    with pytest.raises(QueueError):
        compare_matched_runs(data)
