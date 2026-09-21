"""How the result reaches production is decided before the work, not after."""

import pytest

from omnigent.orchestration.delivery_protocol import (
    MALFORMED_PROTOCOL_INPUT,
    PROTOCOL_COMMAND_IS_A_PLACEHOLDER,
    PROTOCOL_COMMAND_TOO_LONG,
    PROTOCOL_FIELD_MISSING,
    PROTOCOL_FIELD_NOT_TEXT,
    PROTOCOL_FIELDS,
    PROTOCOL_STAGING_UNKNOWN,
    UNKNOWN_PROTOCOL_FIELD,
    names_production,
    validate_delivery_protocol,
)


def protocol(**overrides):
    base = {
        "repository": "git@github.com:acme/shop.git",
        "branch": "main",
        "domain": "shop.example.com",
        "deploy_command": "make deploy",
        "status_command": "systemctl status shop",
        "logs_command": "journalctl -u shop -n 200",
        "rollback_command": "make rollback REV=previous",
        "staging": "available",
        "acceptance_scenario": "Open https://shop.example.com/health and expect 200 OK.",
        "infrastructure_owner": "ops@acme.example",
    }
    base.update(overrides)
    return {key: value for key, value in base.items() if value is not ...}


def test_a_complete_protocol_is_accepted():
    ok, codes, details = validate_delivery_protocol(protocol())
    assert (ok, codes, details) == (True, (), {})


def test_every_named_field_is_required_and_the_refusal_lists_them():
    ok, codes, details = validate_delivery_protocol(
        protocol(deploy_command=..., rollback_command=..., domain=...)
    )
    assert ok is False
    assert codes == (PROTOCOL_FIELD_MISSING,)
    assert details["missing"] == ["deploy_command", "domain", "rollback_command"]


def test_the_field_list_is_the_one_the_incident_needed():
    assert PROTOCOL_FIELDS == (
        "repository",
        "branch",
        "domain",
        "deploy_command",
        "status_command",
        "logs_command",
        "rollback_command",
        "staging",
        "acceptance_scenario",
        "infrastructure_owner",
    )


@pytest.mark.parametrize("staging", ["available", "canary", "none"])
def test_the_three_staging_answers_are_accepted(staging):
    ok, _codes, _details = validate_delivery_protocol(protocol(staging=staging))
    assert ok is True


@pytest.mark.parametrize("staging", ["maybe", "", "AVAILABLE", 4, None])
def test_an_unknown_staging_answer_is_refused(staging):
    ok, codes, details = validate_delivery_protocol(protocol(staging=staging))
    assert ok is False
    assert PROTOCOL_STAGING_UNKNOWN in codes or PROTOCOL_FIELD_NOT_TEXT in codes
    assert "staging" in details.get("invalid", []) + details.get("missing", [])


@pytest.mark.parametrize("value", [4, None, "", "   ", ["make deploy"]])
def test_a_command_must_be_text(value):
    ok, codes, details = validate_delivery_protocol(protocol(deploy_command=value))
    assert ok is False
    assert PROTOCOL_FIELD_NOT_TEXT in codes
    assert details["invalid"] == ["deploy_command"]


def test_a_command_is_bounded_and_single_line():
    ok, codes, _details = validate_delivery_protocol(protocol(deploy_command="x" * 2001))
    assert ok is False
    assert codes == (PROTOCOL_COMMAND_TOO_LONG,)
    ok, codes, _details = validate_delivery_protocol(protocol(deploy_command="x" * 2000))
    assert ok is True
    ok, codes, _details = validate_delivery_protocol(
        protocol(deploy_command="make build\nmake deploy")
    )
    assert ok is False
    assert PROTOCOL_FIELD_NOT_TEXT in codes


@pytest.mark.parametrize("value", ["TODO", "tbd", "n/a", "?", "<deploy command>"])
def test_an_unfilled_placeholder_is_not_a_command(value):
    ok, codes, details = validate_delivery_protocol(protocol(status_command=value))
    assert ok is False
    assert codes == (PROTOCOL_COMMAND_IS_A_PLACEHOLDER,)
    assert details["invalid"] == ["status_command"]


def test_an_unknown_field_is_refused_rather_than_silently_kept():
    ok, codes, details = validate_delivery_protocol({**protocol(), "ssh_password": "hunter2"})
    assert ok is False
    assert codes == (UNKNOWN_PROTOCOL_FIELD,)
    assert details["unknown"] == ["ssh_password"]


@pytest.mark.parametrize("value", [None, [], "protocol", 4])
def test_a_non_mapping_fails_closed(value):
    ok, codes, details = validate_delivery_protocol(value)
    assert (ok, codes) == (False, (MALFORMED_PROTOCOL_INPUT,))
    assert details == {}


def test_every_violation_is_reported_together():
    ok, codes, details = validate_delivery_protocol(
        {**protocol(branch=..., staging="maybe"), "deploy_command": "TODO", "extra": 1}
    )
    assert ok is False
    assert set(codes) == {
        PROTOCOL_FIELD_MISSING,
        PROTOCOL_STAGING_UNKNOWN,
        PROTOCOL_COMMAND_IS_A_PLACEHOLDER,
        UNKNOWN_PROTOCOL_FIELD,
    }
    assert details["missing"] == ["branch"]
    assert details["unknown"] == ["extra"]


@pytest.mark.parametrize(
    ("environment", "production"),
    [
        ("production", True),
        ("prod cluster eu-west", True),
        ("Production", True),
        ("live", True),
        ("продакшн", True),
        ("staging", False),
        ("local docker compose", False),
        ("", False),
        (None, False),
        (4, False),
        ("reproduction of a bug", False),
    ],
)
def test_production_is_recognised_by_whole_words_only(environment, production):
    assert names_production(environment) is production
