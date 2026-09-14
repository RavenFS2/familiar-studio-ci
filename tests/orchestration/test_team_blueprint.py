"""Tests for team blueprint compile validation."""

from __future__ import annotations

from omnigent.orchestration.task_fingerprint import (
    TIER_ADVISORY_COUNCIL,
    TIER_ORCHESTRATED_PROJECT,
)
from omnigent.orchestration.team_blueprint import (
    BLUEPRINT_ID_MISSING,
    BLUEPRINT_VERSION_INVALID,
    DUPLICATE_AGENT_NAME,
    EFFORT_HIGH,
    EFFORT_XHIGH,
    EMPTY_ROSTER,
    EVALUATIVE_SEAT_WITH_MUTATION,
    FORBIDDEN_EFFORT,
    INVALID,
    MALFORMED_WRITER_SCOPE,
    MUTATION_ARTIFACT,
    MUTATION_NONE,
    MUTATION_SOURCE,
    OVERLAPPING_WRITER_SCOPES,
    REVIEW_BINDING_REVIEWER_MUTATES,
    REVIEW_BINDING_UNKNOWN_AGENT,
    REVIEW_FAMILY_NOT_INDEPENDENT,
    ROLE_ARCHITECT,
    ROLE_LEAD,
    SEAT_REASON_MISSING,
    SELF_REVIEW_BINDING,
    UNKNOWN_EFFORT,
    UNKNOWN_MUTATION_CLASS,
    UNKNOWN_TIER,
    VALID,
    WRITER_SCOPE_MISSING,
    WRITER_WITHOUT_REVIEW_BINDING,
    ReviewBinding,
    RosterSeat,
    TeamBlueprint,
    validate_team_blueprint,
)


def _seat(name: str, **overrides: object) -> RosterSeat:
    base: dict[str, object] = {
        "agent_name": name,
        "role_key": "developer",
        "provider_family": "openai",
        "mutation_class": MUTATION_SOURCE,
        "scope": f"src/{name}",
        "effort": EFFORT_HIGH,
        "reason": "closes a distinct competence",
        "evaluative": False,
    }
    base.update(overrides)
    return RosterSeat(**base)  # type: ignore[arg-type]


def _lead(name: str = "lead-1", family: str = "openai") -> RosterSeat:
    return _seat(
        name,
        role_key=ROLE_LEAD,
        provider_family=family,
        mutation_class=MUTATION_NONE,
        scope="",
        effort=EFFORT_XHIGH,
        evaluative=True,
    )


def _blueprint(**overrides: object) -> TeamBlueprint:
    base: dict[str, object] = {
        "blueprint_id": "bp-1",
        "version": 1,
        "parent_version": None,
        "tier": TIER_ORCHESTRATED_PROJECT,
        "roster": (
            _lead(),
            _seat("dev-1"),
            _seat(
                "reviewer-1",
                role_key="reviewer",
                provider_family="anthropic",
                mutation_class=MUTATION_NONE,
                scope="",
                evaluative=True,
            ),
        ),
        "review_bindings": (
            ReviewBinding(producer_agent_name="dev-1", reviewer_agent_name="reviewer-1"),
        ),
    }
    base.update(overrides)
    return TeamBlueprint(**base)  # type: ignore[arg-type]


class TestBlueprintShape:
    def test_valid_blueprint_passes(self) -> None:
        decision = validate_team_blueprint(_blueprint())
        assert decision.outcome == VALID
        assert decision.reason_codes == ()

    def test_blueprint_id_required(self) -> None:
        decision = validate_team_blueprint(_blueprint(blueprint_id=""))
        assert BLUEPRINT_ID_MISSING in decision.reason_codes

    def test_version_must_be_positive(self) -> None:
        decision = validate_team_blueprint(_blueprint(version=0))
        assert BLUEPRINT_VERSION_INVALID in decision.reason_codes

    def test_parent_version_must_precede_version(self) -> None:
        decision = validate_team_blueprint(_blueprint(version=2, parent_version=2))
        assert BLUEPRINT_VERSION_INVALID in decision.reason_codes

    def test_child_version_with_valid_parent_passes(self) -> None:
        decision = validate_team_blueprint(_blueprint(version=2, parent_version=1))
        assert decision.outcome == VALID

    def test_unknown_tier_rejected(self) -> None:
        decision = validate_team_blueprint(_blueprint(tier="mega"))
        assert UNKNOWN_TIER in decision.reason_codes

    def test_advisory_tier_accepted(self) -> None:
        decision = validate_team_blueprint(_blueprint(tier=TIER_ADVISORY_COUNCIL))
        assert UNKNOWN_TIER not in decision.reason_codes

    def test_empty_roster_rejected(self) -> None:
        decision = validate_team_blueprint(_blueprint(roster=(), review_bindings=()))
        assert EMPTY_ROSTER in decision.reason_codes

    def test_duplicate_agent_name_rejected(self) -> None:
        decision = validate_team_blueprint(
            _blueprint(roster=(_lead(), _seat("dev-1"), _seat("dev-1", scope="src/other")))
        )
        assert DUPLICATE_AGENT_NAME in decision.reason_codes

    def test_seat_reason_required(self) -> None:
        decision = validate_team_blueprint(_blueprint(roster=(_lead(), _seat("dev-1", reason=""))))
        assert SEAT_REASON_MISSING in decision.reason_codes

    def test_malformed_input_fails_closed(self) -> None:
        decision = validate_team_blueprint(None)  # type: ignore[arg-type]
        assert decision.outcome == INVALID


class TestMutationRules:
    def test_forbidden_efforts_rejected(self) -> None:
        for effort in ("max", "ultra", "ultracode"):
            decision = validate_team_blueprint(
                _blueprint(roster=(_lead(), _seat("dev-1", effort=effort)))
            )
            assert FORBIDDEN_EFFORT in decision.reason_codes, effort

    def test_unknown_effort_rejected(self) -> None:
        decision = validate_team_blueprint(
            _blueprint(roster=(_lead(), _seat("dev-1", effort="heroic")))
        )
        assert UNKNOWN_EFFORT in decision.reason_codes

    def test_unknown_mutation_class_rejected(self) -> None:
        decision = validate_team_blueprint(
            _blueprint(roster=(_lead(), _seat("dev-1", mutation_class="root")))
        )
        assert UNKNOWN_MUTATION_CLASS in decision.reason_codes

    def test_lead_with_mutation_rejected(self) -> None:
        armed_lead = _seat(
            "lead-1",
            role_key=ROLE_LEAD,
            mutation_class=MUTATION_SOURCE,
            scope="src/all",
            evaluative=True,
        )
        decision = validate_team_blueprint(
            _blueprint(roster=(armed_lead, _seat("dev-1")), review_bindings=())
        )
        assert EVALUATIVE_SEAT_WITH_MUTATION in decision.reason_codes

    def test_architect_role_key_is_evaluative_even_without_flag(self) -> None:
        armed_architect = _seat(
            "arch-1",
            role_key=ROLE_ARCHITECT,
            mutation_class=MUTATION_ARTIFACT,
            scope="design/docs",
            evaluative=False,
        )
        decision = validate_team_blueprint(
            _blueprint(roster=(_lead(), armed_architect), review_bindings=())
        )
        assert EVALUATIVE_SEAT_WITH_MUTATION in decision.reason_codes

    def test_declared_evaluative_flag_blocks_mutation_for_any_role_label(self) -> None:
        disguised_critic = _seat("vibes-1", role_key="vibe-checker", evaluative=True)
        decision = validate_team_blueprint(
            _blueprint(roster=(_lead(), disguised_critic), review_bindings=())
        )
        assert EVALUATIVE_SEAT_WITH_MUTATION in decision.reason_codes

    def test_writer_needs_scope(self) -> None:
        decision = validate_team_blueprint(
            _blueprint(roster=(_lead(), _seat("dev-1", scope="")), review_bindings=())
        )
        assert WRITER_SCOPE_MISSING in decision.reason_codes

    def test_two_writers_same_scope_rejected(self) -> None:
        decision = validate_team_blueprint(
            _blueprint(
                roster=(
                    _lead(),
                    _seat("dev-1", scope="src/core"),
                    _seat("dev-2", scope="src/core"),
                ),
                review_bindings=(),
            )
        )
        assert OVERLAPPING_WRITER_SCOPES in decision.reason_codes

    def test_nested_writer_scopes_rejected(self) -> None:
        decision = validate_team_blueprint(
            _blueprint(
                roster=(
                    _lead(),
                    _seat("dev-1", scope="src/core"),
                    _seat("dev-2", scope="src/core/sub"),
                ),
                review_bindings=(),
            )
        )
        assert OVERLAPPING_WRITER_SCOPES in decision.reason_codes

    def test_disjoint_writer_scopes_pass(self) -> None:
        decision = validate_team_blueprint(
            _blueprint(
                roster=(
                    _lead(),
                    _seat("dev-1", scope="src/core"),
                    _seat("dev-2", scope="src/coreutils"),
                ),
                review_bindings=(),
            )
        )
        assert OVERLAPPING_WRITER_SCOPES not in decision.reason_codes


class TestReviewBindings:
    def test_binding_must_reference_roster_agents(self) -> None:
        decision = validate_team_blueprint(
            _blueprint(
                review_bindings=(
                    ReviewBinding(producer_agent_name="ghost", reviewer_agent_name="reviewer-1"),
                )
            )
        )
        assert REVIEW_BINDING_UNKNOWN_AGENT in decision.reason_codes

    def test_self_review_rejected(self) -> None:
        decision = validate_team_blueprint(
            _blueprint(
                review_bindings=(
                    ReviewBinding(producer_agent_name="dev-1", reviewer_agent_name="dev-1"),
                )
            )
        )
        assert SELF_REVIEW_BINDING in decision.reason_codes

    def test_same_family_review_not_independent(self) -> None:
        same_family_reviewer = _seat(
            "reviewer-1",
            role_key="reviewer",
            provider_family="openai",
            mutation_class=MUTATION_NONE,
            scope="",
            evaluative=True,
        )
        decision = validate_team_blueprint(
            _blueprint(roster=(_lead(), _seat("dev-1"), same_family_reviewer))
        )
        assert REVIEW_FAMILY_NOT_INDEPENDENT in decision.reason_codes

    def test_mutating_reviewer_rejected(self) -> None:
        armed_reviewer = _seat("reviewer-1", provider_family="anthropic", scope="src/rev")
        decision = validate_team_blueprint(
            _blueprint(roster=(_lead(), _seat("dev-1"), armed_reviewer))
        )
        assert REVIEW_BINDING_REVIEWER_MUTATES in decision.reason_codes

    def test_writer_without_any_review_binding_rejected(self) -> None:
        """No writer accepts its own work: a review edge is mandatory."""
        decision = validate_team_blueprint(
            _blueprint(roster=(_lead(), _seat("dev-1")), review_bindings=())
        )
        assert decision.outcome == INVALID
        assert WRITER_WITHOUT_REVIEW_BINDING in decision.reason_codes

    def test_reviewed_writer_carries_no_binding_code(self) -> None:
        decision = validate_team_blueprint(_blueprint())
        assert WRITER_WITHOUT_REVIEW_BINDING not in decision.reason_codes


class TestScopeCanonicalization:
    def test_trailing_slash_scope_rejected(self) -> None:
        decision = validate_team_blueprint(
            _blueprint(
                roster=(_lead(), _seat("dev-1", scope="src/core/")),
                review_bindings=(),
            )
        )
        assert MALFORMED_WRITER_SCOPE in decision.reason_codes

    def test_dotdot_scope_rejected(self) -> None:
        decision = validate_team_blueprint(
            _blueprint(
                roster=(_lead(), _seat("dev-1", scope="src/core/../other")),
                review_bindings=(),
            )
        )
        assert MALFORMED_WRITER_SCOPE in decision.reason_codes

    def test_backslash_scope_rejected(self) -> None:
        decision = validate_team_blueprint(
            _blueprint(
                roster=(_lead(), _seat("dev-1", scope="src\\core")),
                review_bindings=(),
            )
        )
        assert MALFORMED_WRITER_SCOPE in decision.reason_codes


class TestDeterminism:
    def test_reason_codes_sorted_canonically(self) -> None:
        decision = validate_team_blueprint(
            _blueprint(
                blueprint_id="",
                roster=(_lead(), _seat("dev-1", effort="max", scope="")),
                review_bindings=(),
            )
        )
        assert decision.reason_codes == (
            BLUEPRINT_ID_MISSING,
            FORBIDDEN_EFFORT,
            WRITER_SCOPE_MISSING,
            WRITER_WITHOUT_REVIEW_BINDING,
        )

    def test_equal_inputs_equal_decisions(self) -> None:
        blueprint = _blueprint()
        assert validate_team_blueprint(blueprint) == validate_team_blueprint(blueprint)
