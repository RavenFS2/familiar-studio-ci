"""A release exemption never swallows a new or changed failure."""

import importlib.util
from pathlib import Path

import pytest


def checker():
    path = Path(__file__).parents[2] / "qa/tools/check_release_baseline.py"
    spec = importlib.util.spec_from_file_location("release_baseline", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def entry(**changes):
    return dict(
        test_id="suite.test",
        platform="windows",
        classification="external_flake",
        fingerprint="abc",
        owner="operator",
        introduced_before="bf789e4a",
        disposition="temporary",
        expires="2026-10-01",
        evidence="receipt.md",
        **changes,
    )


def test_new_failure_is_unclassified():
    assert checker().validate({"suite.test": "abc"}, [], "windows", "2026-09-14")


def test_junit_reads_errors_and_rejects_missing_coverage(tmp_path):
    report = tmp_path / "results.xml"
    report.write_text(
        '<testsuite><testcase classname="suite" name="test">'
        '<error type="ImportError">dependency unavailable</error></testcase></testsuite>'
    )
    failures = checker().read_reports([report])
    assert len(failures["suite.test"]) == 64
    report.write_text("<testsuite/>")
    with pytest.raises(ValueError):
        checker().read_reports([report])


def test_exact_exemption_passes():
    assert checker().validate({"suite.test": "abc"}, [entry()], "windows", "2026-09-14") == []


@pytest.mark.parametrize(
    "change", ["changed", "passed", "expired", "missing_owner", "wrong_platform"]
)
def test_drift_never_passes(change):
    failures = {"suite.test": "abc"}
    baseline = entry()
    if change == "changed":
        failures["suite.test"] = "changed"
    if change == "passed":
        failures = {}
    if change == "expired":
        baseline["expires"] = "2026-09-13"
    if change == "missing_owner":
        del baseline["owner"]
    if change == "wrong_platform":
        baseline["platform"] = "linux"
    assert checker().validate(failures, [baseline], "windows", "2026-09-14")
