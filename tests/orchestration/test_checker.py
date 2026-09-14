"""Tests for the ``python -m omnigent.orchestration.checker`` entry point."""

from __future__ import annotations

import json
from pathlib import Path

from omnigent.orchestration.checker import (
    EXIT_DEGRADED,
    EXIT_INVALID,
    EXIT_MALFORMED,
    EXIT_VALID,
    run,
)

_DIGEST = "d" * 64


def _fingerprint_payload(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "intent": "talk",
        "complexity": "low",
        "risk": "low",
        "novelty": "low",
        "requires_mutation": False,
        "external_effects": False,
        "parallelizable": False,
        "expected_artifacts": [],
    }
    base.update(overrides)
    return base


def _debate_payload() -> dict[str, object]:
    return {
        "composition": {
            "seats": [
                {
                    "seat_id": "lead-1",
                    "role": "lead",
                    "provider_family": "openai",
                    "agent_identity": "agent-lead-1",
                },
                {
                    "seat_id": "arch-1",
                    "role": "architect",
                    "provider_family": "anthropic",
                    "agent_identity": "agent-arch-1",
                },
            ],
            "chair_seat_id": "lead-1",
            "available_strong_families": ["openai", "anthropic"],
        },
        "proposals": [
            {
                "proposal_id": "p-1",
                "seat_id": "lead-1",
                "round_index": 1,
                "content_digest": _DIGEST,
                "declared_inputs": [],
            },
            {
                "proposal_id": "p-2",
                "seat_id": "arch-1",
                "round_index": 1,
                "content_digest": _DIGEST,
                "declared_inputs": [],
            },
        ],
        "rebuttals": [
            {
                "rebuttal_id": "r-1",
                "seat_id": "arch-1",
                "round_index": 2,
                "references": ["p-1"],
                "stance": "agree",
                "content_digest": _DIGEST,
            }
        ],
        "decision": {
            "decision_id": "dec-1",
            "chair_seat_id": "lead-1",
            "adopted_proposal_ids": ["p-1"],
            "rationale_digest": _DIGEST,
            "dissents": [],
            "escalate_to_user": False,
            "expansion_requested": False,
        },
    }


class TestFingerprintKind:
    def test_valid_fingerprint_exits_zero(self) -> None:
        code, out = run(["--kind", "fingerprint"], json.dumps(_fingerprint_payload()))
        assert code == EXIT_VALID
        report = json.loads(out)
        assert report["outcome"] == "VALID"
        assert report["tier"] == "solo"
        assert report["reason_codes"] == []

    def test_invalid_fingerprint_exits_one(self) -> None:
        code, out = run(
            ["--kind", "fingerprint"],
            json.dumps(_fingerprint_payload(risk="none")),
        )
        assert code == EXIT_INVALID
        assert "UNKNOWN_RISK" in json.loads(out)["reason_codes"]


class TestDebateKind:
    def test_valid_debate_exits_zero(self) -> None:
        code, out = run(["--kind", "council_debate"], json.dumps(_debate_payload()))
        assert code == EXIT_VALID
        assert json.loads(out)["outcome"] == "VALID"

    def test_erased_dissent_exits_one(self) -> None:
        payload = _debate_payload()
        rebuttals = payload["rebuttals"]
        assert isinstance(rebuttals, list)
        rebuttals[0]["stance"] = "object"
        code, out = run(["--kind", "council_debate"], json.dumps(payload))
        assert code == EXIT_INVALID
        assert "DISSENT_ERASED" in json.loads(out)["reason_codes"]

    def test_degraded_composition_exits_three(self) -> None:
        payload = _debate_payload()
        composition = payload["composition"]
        assert isinstance(composition, dict)
        composition["available_strong_families"] = ["openai"]
        seats = composition["seats"]
        assert isinstance(seats, list)
        seats[1]["provider_family"] = "openai"
        code, out = run(["--kind", "council_debate"], json.dumps(payload))
        assert code == EXIT_DEGRADED
        assert json.loads(out)["outcome"] == "DEGRADED"


class TestProtocolKind:
    def test_allowed_transition_exits_zero(self) -> None:
        payload = {
            "protocol": {"protocol_id": "p-1", "state": "fingerprint", "history": []},
            "to_state": "bootstrap_draft",
            "user_gate": False,
            "evidence": "",
        }
        code, out = run(["--kind", "protocol_transition"], json.dumps(payload))
        assert code == EXIT_VALID
        assert json.loads(out)["state"] == "bootstrap_draft"

    def test_gate_violation_exits_one(self) -> None:
        payload = {
            "protocol": {
                "protocol_id": "p-1",
                "state": "bootstrap_preview",
                "history": [],
            },
            "to_state": "bootstrap_provision",
            "user_gate": False,
            "evidence": "",
        }
        code, out = run(["--kind", "protocol_transition"], json.dumps(payload))
        assert code == EXIT_INVALID
        assert "USER_GATE_REQUIRED" in json.loads(out)["reason_codes"]


class TestBlueprintKind:
    def test_forbidden_effort_exits_one(self) -> None:
        payload = {
            "blueprint_id": "bp-1",
            "version": 1,
            "parent_version": None,
            "tier": "orchestrated_project",
            "roster": [
                {
                    "agent_name": "dev-1",
                    "role_key": "developer",
                    "provider_family": "openai",
                    "mutation_class": "source",
                    "scope": "src/dev-1",
                    "effort": "max",
                    "reason": "writer",
                    "evaluative": False,
                }
            ],
            "review_bindings": [],
        }
        code, out = run(["--kind", "team_blueprint"], json.dumps(payload))
        assert code == EXIT_INVALID
        assert "FORBIDDEN_EFFORT" in json.loads(out)["reason_codes"]


class TestGovernanceMinima:
    def test_orchestrated_minima_reject_small_council(self) -> None:
        """A 1+1 council fails the debate gate when the payload carries
        the orchestrated-project governance core."""
        payload = _debate_payload()
        payload["required_leads"] = 2
        payload["required_architects"] = 2
        code, out = run(["--kind", "council_debate"], json.dumps(payload))
        assert code == EXIT_INVALID
        assert "COMPOSITION_INVALID" in json.loads(out)["reason_codes"]

    def test_negative_minimum_is_malformed(self) -> None:
        payload = _debate_payload()
        payload["required_leads"] = -1
        code, _ = run(["--kind", "council_debate"], json.dumps(payload))
        assert code == EXIT_MALFORMED


class TestStrictTypes:
    def test_integer_flag_is_not_a_boolean(self) -> None:
        code, _ = run(
            ["--kind", "fingerprint"],
            json.dumps(_fingerprint_payload(requires_mutation=1)),
        )
        assert code == EXIT_MALFORMED

    def test_boolean_round_index_is_not_an_integer(self) -> None:
        payload = _debate_payload()
        proposals = payload["proposals"]
        assert isinstance(proposals, list)
        proposals[0]["round_index"] = True
        code, _ = run(["--kind", "council_debate"], json.dumps(payload))
        assert code == EXIT_MALFORMED

    def test_boolean_version_is_not_an_integer(self) -> None:
        payload = {
            "blueprint_id": "bp-1",
            "version": True,
            "parent_version": None,
            "tier": "orchestrated_project",
            "roster": [],
            "review_bindings": [],
        }
        code, _ = run(["--kind", "team_blueprint"], json.dumps(payload))
        assert code == EXIT_MALFORMED


class TestStartupChainKind:
    def _chain_payload(self) -> dict[str, object]:
        debate = _debate_payload()
        return {
            "fingerprint": _fingerprint_payload(
                intent="execute",
                complexity="medium",
                risk="medium",
                requires_mutation=True,
            ),
            "composition": debate["composition"],
            "proposals": debate["proposals"],
            "rebuttals": debate["rebuttals"],
            "decision": debate["decision"],
            "blueprint": {
                "blueprint_id": "bp-1",
                "version": 1,
                "parent_version": None,
                "tier": "orchestrated_project",
                "roster": [
                    {
                        "agent_name": "dev-1",
                        "role_key": "developer",
                        "provider_family": "openai",
                        "mutation_class": "source",
                        "scope": "src/core",
                        "effort": "high",
                        "reason": "writer",
                        "evaluative": False,
                    },
                    {
                        "agent_name": "rev-1",
                        "role_key": "reviewer",
                        "provider_family": "anthropic",
                        "mutation_class": "none",
                        "scope": "",
                        "effort": "high",
                        "reason": "cross-family reviewer",
                        "evaluative": True,
                    },
                ],
                "review_bindings": [
                    {"producer_agent_name": "dev-1", "reviewer_agent_name": "rev-1"}
                ],
            },
        }

    def test_small_council_fails_the_chain_without_any_minima_fields(self) -> None:
        """The chain derives 2+2 from the fingerprint itself — the 1+1
        council fails even though the payload carries no minima."""
        code, out = run(["--kind", "startup_chain"], json.dumps(self._chain_payload()))
        assert code == EXIT_INVALID
        report = json.loads(out)
        assert report["tier"] == "orchestrated_project"
        assert "COUNCIL_BELOW_GOVERNANCE_CORE" in report["reason_codes"]

    def test_full_council_chain_is_valid(self) -> None:
        payload = self._chain_payload()
        composition = payload["composition"]
        assert isinstance(composition, dict)
        composition["seats"] = [
            {
                "seat_id": s,
                "role": r,
                "provider_family": f,
                "agent_identity": f"a-{s}",
            }
            for s, r, f in (
                ("lead-1", "lead", "openai"),
                ("lead-2", "lead", "anthropic"),
                ("arch-1", "architect", "openai"),
                ("arch-2", "architect", "anthropic"),
            )
        ]
        payload["proposals"] = [
            {
                "proposal_id": f"p-{s}",
                "seat_id": s,
                "round_index": 1,
                "content_digest": _DIGEST,
                "declared_inputs": [],
            }
            for s in ("lead-1", "lead-2", "arch-1", "arch-2")
        ]
        payload["rebuttals"] = [
            {
                "rebuttal_id": f"r-{s}",
                "seat_id": s,
                "round_index": 2,
                "references": ["p-lead-1"],
                "stance": "agree",
                "content_digest": _DIGEST,
            }
            for s in ("lead-2", "arch-1", "arch-2")
        ]
        decision = payload["decision"]
        assert isinstance(decision, dict)
        decision["adopted_proposal_ids"] = ["p-lead-1"]
        code, out = run(["--kind", "startup_chain"], json.dumps(payload))
        assert code == EXIT_VALID
        assert json.loads(out)["outcome"] == "VALID"


class TestRobustness:
    def test_malformed_json_exits_two(self) -> None:
        code, out = run(["--kind", "fingerprint"], "{not json")
        assert code == EXIT_MALFORMED
        assert json.loads(out)["outcome"] == "MALFORMED"

    def test_unknown_kind_exits_two(self) -> None:
        code, _ = run(["--kind", "sorcery"], "{}")
        assert code == EXIT_MALFORMED

    def test_missing_fields_exit_two(self) -> None:
        code, _ = run(["--kind", "fingerprint"], json.dumps({"intent": "talk"}))
        assert code == EXIT_MALFORMED

    def test_reads_payload_from_file(self, tmp_path: Path) -> None:
        payload_file = tmp_path / "payload.json"
        payload_file.write_text(json.dumps(_fingerprint_payload()), encoding="utf-8")
        code, out = run(["--kind", "fingerprint", "--file", str(payload_file)])
        assert code == EXIT_VALID
        assert json.loads(out)["outcome"] == "VALID"

    def test_output_is_stable_json(self) -> None:
        stdin_text = json.dumps(_fingerprint_payload())
        first = run(["--kind", "fingerprint"], stdin_text)
        second = run(["--kind", "fingerprint"], stdin_text)
        assert first == second
