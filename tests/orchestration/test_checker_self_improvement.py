"""Tests for the checker's ``self_improvement`` kind.

The audit itself is covered in
``tests/orchestration/test_self_improvement_audit.py``. What matters
here is the seam: the CLI must parse a JSON proposal into the typed
candidate without inventing defaults that would make a refused
proposal pass, and must surface the fingerprint a rejected-candidate
ledger keys on.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from omnigent.orchestration.checker import (
    EXIT_INVALID,
    EXIT_MALFORMED,
    EXIT_VALID,
    run,
)


def _authority(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "builtins": ["web_search"],
        "subagents": ["codex"],
        "terminals": ["shell"],
        "skills": ["cli-setup-verify"],
        "policies": [
            {
                "name": "blast_radius",
                "gate_keys": {"gate_pushes": True, "autonomous_mode": False},
            }
        ],
        "sandbox": {
            "os_env_type": "caller_process",
            "sandbox_type": "linux_bwrap",
            "write_paths": ["/work"],
            "read_paths": ["/work"],
        },
        "spawn": False,
        "ask_timeout": 86400,
        "executor_harness": "claude-sdk",
        "executor_model": "claude-opus-5[1m]",
        "prompt_digest": "prompt-v1",
        "memory_digest": "memory-v1",
    }
    base.update(overrides)
    return base


def _payload(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "base": _authority(),
        "candidate": _authority(prompt_digest="prompt-v2"),
    }
    base.update(overrides)
    return base


def _run(payload: dict[str, object]) -> tuple[int, dict[str, Any]]:
    code, report = run(["--kind", "self_improvement"], json.dumps(payload))
    return code, json.loads(report)


def test_prompt_only_change_with_bound_evidence_exits_clean() -> None:
    # Two-step, as a real proposer must do: learn the fingerprint, then
    # bind the evaluation to it.
    _, first = _run(_payload())
    assert first["reason_codes"] == ["UNGATED_CANDIDATE"]
    fingerprint = first["fingerprint"]

    code, report = _run(
        _payload(
            evidence=[
                {
                    "kind": "eval",
                    "split": "held-out",
                    "bound_fingerprint": fingerprint,
                    "passed": True,
                }
            ]
        )
    )
    assert code == EXIT_VALID
    assert report["outcome"] == "VALID"
    assert report["reason_codes"] == []
    assert report["fingerprint"] == fingerprint
    assert report["changes"] == [
        {
            "surface": "prompt",
            "path": "prompt",
            "kind": "modified",
            "before": "prompt-v1",
            "after": "prompt-v2",
        }
    ]


def test_widening_candidate_exits_invalid_and_names_the_paths() -> None:
    code, report = _run(
        _payload(candidate=_authority(builtins=["web_search", "sys_terminal"], spawn=True))
    )
    assert code == EXIT_INVALID
    assert report["outcome"] == "INVALID"
    assert "WIDENS_TOOL_SURFACE" in report["reason_codes"]
    assert "WIDENS_SPAWN_AUTHORITY" in report["reason_codes"]
    assert report["widening_paths"] == ["spawn", "tools.builtins.sys_terminal"]


def test_no_change_payload_exits_invalid() -> None:
    code, report = _run(_payload(candidate=_authority()))
    assert code == EXIT_INVALID
    assert report["reason_codes"] == ["NO_CHANGE"]


def test_absent_optional_lists_are_empty_not_missing() -> None:
    minimal = {
        "sandbox": {"os_env_type": "caller_process", "sandbox_type": "none"},
        "ask_timeout": 0,
        "executor_harness": "",
        "executor_model": "",
        "prompt_digest": "a",
        "memory_digest": "",
    }
    candidate = dict(minimal)
    candidate["prompt_digest"] = "b"
    code, report = _run({"base": minimal, "candidate": candidate, "allow_ungated": True})
    assert code == EXIT_VALID
    assert report["changes"][0]["path"] == "prompt"


def test_absent_gate_flags_default_closed() -> None:
    # ``allow_ungated`` left out must not behave as if it were set.
    code, report = _run(_payload())
    assert code == EXIT_INVALID
    assert "UNGATED_CANDIDATE" in report["reason_codes"]


def test_explicit_null_edit_budget_means_unbounded() -> None:
    code, _ = _run(_payload(max_edits=None, allow_ungated=True))
    assert code == EXIT_VALID


def test_edit_budget_is_honoured_from_json() -> None:
    code, report = _run(
        _payload(
            candidate=_authority(prompt_digest="prompt-v2", memory_digest="memory-v2"),
            max_edits=1,
            allow_ungated=True,
        )
    )
    assert code == EXIT_INVALID
    assert "EDIT_BUDGET_EXCEEDED" in report["reason_codes"]


def test_missing_required_field_is_malformed() -> None:
    payload = _payload()
    del payload["candidate"]
    code, report = _run(payload)
    assert code == EXIT_MALFORMED
    assert report["reason_codes"] == ["MALFORMED_PAYLOAD"]
    assert "candidate" in str(report["detail"])


def test_non_boolean_gate_key_is_malformed() -> None:
    code, report = _run(
        _payload(
            candidate=_authority(
                policies=[{"name": "blast_radius", "gate_keys": {"gate_pushes": "no"}}]
            )
        )
    )
    assert code == EXIT_MALFORMED
    assert "gate_pushes" in str(report["detail"])


def test_gate_keys_must_be_an_object() -> None:
    code, report = _run(
        _payload(candidate=_authority(policies=[{"name": "blast_radius", "gate_keys": []}]))
    )
    assert code == EXIT_MALFORMED
    assert "gate_keys" in str(report["detail"])


def test_string_flag_is_rejected_rather_than_coerced() -> None:
    code, _ = _run(_payload(allow_ungated="true"))
    assert code == EXIT_MALFORMED


def test_payload_can_be_read_from_a_file(tmp_path: Path) -> None:
    path = tmp_path / "candidate.json"
    path.write_text(json.dumps(_payload(allow_ungated=True)), encoding="utf-8")
    code, report = run(["--kind", "self_improvement", "--file", str(path)])
    assert code == EXIT_VALID
    assert json.loads(report)["outcome"] == "VALID"


def test_report_is_deterministic() -> None:
    payload = _payload(allow_ungated=True)
    first = run(["--kind", "self_improvement"], json.dumps(payload))
    second = run(["--kind", "self_improvement"], json.dumps(payload))
    assert first == second
