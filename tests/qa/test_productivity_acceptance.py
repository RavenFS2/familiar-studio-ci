import shutil
from pathlib import Path

import pytest

from qa.productivity.checks import evaluate

FIXTURES = Path(__file__).parent / "productivity_fixtures"


@pytest.mark.parametrize(
    "case,script", [("money", "money.py"), ("import", "importer.py"), ("web", "app.py")]
)
def test_real_reference_programs_pass_external_checks(tmp_path, case, script):
    workspace = tmp_path / "candidate"
    workspace.mkdir()
    shutil.copyfile(FIXTURES / script, workspace / script)
    result = evaluate(case, workspace, tmp_path / "scratch", 15)
    assert result["passed"], result
    assert len(result["checks"]) >= 3


@pytest.mark.parametrize(
    "case,script", [("money", "money.py"), ("import", "importer.py"), ("web", "app.py")]
)
def test_missing_programs_fail_without_claiming_quality(tmp_path, case, script):
    workspace = tmp_path / "candidate"
    workspace.mkdir()
    result = evaluate(case, workspace, tmp_path / "scratch", 5)
    assert result["passed"] is False


def test_success_exit_and_self_report_do_not_pass_product_check(tmp_path):
    workspace = tmp_path / "candidate"
    workspace.mkdir()
    (workspace / "money.py").write_text('print(\'{"total":"0.00", "accepted":true}\')')
    result = evaluate("money", workspace, tmp_path / "scratch", 5)
    assert not result["passed"]


def test_hung_program_is_bounded(tmp_path):
    workspace = tmp_path / "candidate"
    workspace.mkdir()
    (workspace / "money.py").write_text("import time; time.sleep(60)")
    result = evaluate("money", workspace, tmp_path / "scratch", 0.4)
    assert not result["passed"] and result["failure"] == "timeout"


def test_legacy_money_implementation_is_a_real_red(tmp_path):
    from qa.productivity.cases import seed

    workspace = tmp_path / "candidate"
    workspace.mkdir()
    seed("money", workspace)
    result = evaluate("money", workspace, tmp_path / "scratch", 5)
    assert not result["passed"]


@pytest.mark.parametrize(
    "case,script,old,new,expected",
    [
        (
            "import",
            "importer.py",
            'records = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}',
            "records = {}",
            "idempotent_repeat",
        ),
        (
            "web",
            "app.py",
            'tasks = json.loads(args.data.read_text(encoding="utf-8")) '
            "if args.data.exists() else []",
            "tasks = []",
            "restart_persistence",
        ),
    ],
)
def test_real_semantic_regressions_are_rejected(tmp_path, case, script, old, new, expected):
    workspace = tmp_path / "candidate"
    workspace.mkdir()
    source = (FIXTURES / script).read_text(encoding="utf-8")
    assert old in source
    (workspace / script).write_text(source.replace(old, new), encoding="utf-8")
    result = evaluate(case, workspace, tmp_path / "scratch", 15)
    assert not result["passed"]
    assert result["checks"][-1] == {"name": expected, "passed": False}


def test_candidate_does_not_inherit_provider_secret_or_user_home(tmp_path, monkeypatch):
    from qa.productivity.processes import Candidate

    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-not-a-key")
    workspace = tmp_path / "candidate"
    workspace.mkdir()
    (workspace / "env.py").write_text(
        'import json, os; print(json.dumps({"key":os.getenv("OPENAI_API_KEY"),'
        '"home":os.getenv("HOME")}))'
    )
    scratch = tmp_path / "scratch"
    code, result = Candidate(workspace, scratch, 5).json_call("env.py")
    assert code == 0 and result == {"key": None, "home": str(scratch)}
