import json

import pytest

from qa.productivity import experiment
from qa.productivity.report import report


@pytest.fixture
def trial(tmp_path):
    root = tmp_path / "trial"
    experiment.prepare(root, repetitions=2, environment="python312-local", budget_s=900)
    return root


def test_prepare_freezes_identical_isolated_bases_and_all_slots(trial):
    manifest = experiment.load(trial)
    assert len(manifest["slots"]) == 12
    for case in ("money", "import", "web"):
        slots = [s for s in manifest["slots"] if s["case"] == case]
        assert len({s["base_digest"] for s in slots}) == 1
        assert len({s["workspace"] for s in slots}) == 4
    assert [s["arm"] for s in manifest["slots"][:4]] == [
        "control",
        "candidate",
        "candidate",
        "control",
    ]
    with pytest.raises(FileExistsError):
        experiment.prepare(trial, repetitions=2, environment="same", budget_s=900)


def test_manifest_tampering_fails_closed(trial):
    path = trial / "experiment.json"
    value = json.loads(path.read_text())
    value["budget_s"] = 1
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="digest"):
        experiment.begin(trial, "money-r1-control")


def test_start_requires_prepared_base_and_cannot_restart(trial):
    slot = experiment.load(trial)["slots"][0]
    file = trial / slot["workspace"] / "money.py"
    file.write_text("changed")
    with pytest.raises(ValueError, match="base"):
        experiment.begin(trial, slot["id"])
    experiment.begin(trial, "money-r1-candidate")
    with pytest.raises(FileExistsError):
        experiment.begin(trial, "money-r1-candidate")
    with pytest.raises(ValueError, match="slot"):
        experiment.begin(trial, "../escape")


def test_failed_missing_and_unknown_costs_stay_in_denominator(trial):
    experiment.begin(trial, "money-r1-control")
    experiment.finish(trial, "money-r1-control", "failed")
    summary = report(trial)
    assert summary["planned"] == 12 and summary["missing"] == 11
    assert summary["arms"]["control"]["pass_rate_planned"] == 0
    assert summary["arms"]["control"]["cost_usd_known_total"] is None
    assert summary["overall_speedup"] is None
    assert summary["promotion_eligible"] is False


def test_finish_is_one_shot_and_requires_start(trial):
    with pytest.raises(FileNotFoundError):
        experiment.finish(trial, "money-r1-control", "failed")
    experiment.begin(trial, "money-r1-control")
    experiment.finish(trial, "money-r1-control", "failed")
    with pytest.raises(FileExistsError):
        experiment.finish(trial, "money-r1-control", "completed")


@pytest.mark.parametrize("value", [-1, float("nan"), float("inf"), True, "2"])
def test_invalid_external_metrics_rejected_before_execution(trial, value):
    experiment.begin(trial, "money-r1-control")
    with pytest.raises(ValueError, match="metric"):
        experiment.finish(trial, "money-r1-control", "failed", {"cost_usd": value})
    assert not (trial / "runs/money-r1-control/finish-intent.json").exists()


def test_unknown_metric_cannot_supply_acceptance(trial):
    experiment.begin(trial, "money-r1-control")
    with pytest.raises(ValueError, match="metric"):
        experiment.finish(trial, "money-r1-control", "failed", {"accepted": True})


def test_interrupted_evaluation_is_unresolved_and_not_replayed(trial, monkeypatch):
    experiment.begin(trial, "money-r1-control")

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(experiment, "evaluate", interrupted)
    with pytest.raises(KeyboardInterrupt):
        experiment.finish(trial, "money-r1-control", "completed")
    assert report(trial)["unresolved"] == 1
    with pytest.raises(FileExistsError):
        experiment.finish(trial, "money-r1-control", "completed")


def test_code_changed_during_evaluation_invalidates_pass(trial, monkeypatch):
    experiment.begin(trial, "money-r1-control")

    def changes_code(case, workspace, scratch, timeout_s):
        (workspace / "money.py").write_text("different")
        return {"passed": True, "checks": [{"name": "fixture", "passed": True}]}

    monkeypatch.setattr(experiment, "evaluate", changes_code)
    receipt = experiment.finish(trial, "money-r1-control", "completed")
    assert receipt["accepted"] is False
    assert receipt["outcome"] == "artifact_changed"


def test_receipt_edit_is_reported_as_corruption(trial):
    experiment.begin(trial, "money-r1-control")
    experiment.finish(trial, "money-r1-control", "failed")
    path = trial / "runs/money-r1-control/receipt.json"
    record = json.loads(path.read_text())
    record["accepted"] = True
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="digest"):
        report(trial)


def test_deadline_expires_before_checker_runs(trial, monkeypatch):
    monkeypatch.setattr(experiment.time, "time", lambda: 1000)
    experiment.begin(trial, "money-r1-control")
    monkeypatch.setattr(experiment.time, "time", lambda: 2000)

    def must_not_run(*args, **kwargs):
        pytest.fail("expired candidate executed")

    monkeypatch.setattr(experiment, "evaluate", must_not_run)
    receipt = experiment.finish(trial, "money-r1-control", "completed")
    assert receipt["outcome"] == "timeout" and not receipt["accepted"]


def test_complete_pairs_do_not_hide_failed_pairs(trial, monkeypatch):
    monkeypatch.setattr(experiment, "evaluate", lambda *a, **k: {"passed": True, "checks": []})
    for arm in ("control", "candidate"):
        experiment.begin(trial, f"money-r1-{arm}")
        experiment.finish(trial, f"money-r1-{arm}", "completed", {"tokens": 10})
    summary = report(trial)
    assert summary["accepted_pairs"] == 1
    assert summary["overall_speedup"] is None
    assert summary["arms"]["control"]["tokens_known_total"] == 10
    assert summary["arms"]["control"]["tokens_unknown"] == 5


def test_harness_change_after_preparation_refuses_execution(trial, monkeypatch):
    monkeypatch.setattr(experiment, "harness_digest", lambda: "different")
    with pytest.raises(ValueError, match="harness"):
        experiment.begin(trial, "money-r1-control")


def test_finished_artifact_must_remain_available_at_its_digest(trial, monkeypatch):
    monkeypatch.setattr(experiment, "evaluate", lambda *a, **k: {"passed": True, "checks": []})
    experiment.begin(trial, "money-r1-control")
    experiment.finish(trial, "money-r1-control", "completed")
    (trial / "workspaces/money-r1-control/money.py").write_text("changed after acceptance")
    with pytest.raises(ValueError, match="artifact"):
        report(trial)


def test_clock_rewinds_during_acceptance_cannot_pass(trial, monkeypatch):
    monkeypatch.setattr(experiment.time, "time", lambda: 1000)
    experiment.begin(trial, "money-r1-control")

    def rewinds_clock(*args, **kwargs):
        monkeypatch.setattr(experiment.time, "time", lambda: 500)
        return {"passed": True, "checks": []}

    monkeypatch.setattr(experiment, "evaluate", rewinds_clock)
    receipt = experiment.finish(trial, "money-r1-control", "completed")
    assert receipt["outcome"] == "clock_invalid" and receipt["accepted"] is False
    assert receipt["wall_time_s"] is None
    assert report(trial)["overall_speedup"] is None
