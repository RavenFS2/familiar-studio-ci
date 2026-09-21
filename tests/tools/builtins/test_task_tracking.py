"""Schema and registry tests for the task-tracking builtins (FS-TASK-TOOLS-02)."""

from __future__ import annotations

import pytest

from omnigent.orchestration.task_acceptance import (
    ACCEPTANCE_KINDS,
    CHECK_OUTCOMES,
    PROVENANCE_TIERS,
    STATES,
    TERMINAL_STATES,
)
from omnigent.tools.builtins import (
    BUILTIN_NAMES,
    INSTANTIABLE_BUILTINS,
    get_builtin_tool,
)
from omnigent.tools.builtins.task_tracking import (
    TaskCheckTool,
    TaskCloseTool,
    TaskDeclareTool,
    TaskListTool,
)

_TOOLS = {
    "task_declare": TaskDeclareTool,
    "task_check": TaskCheckTool,
    "task_close": TaskCloseTool,
    "task_list": TaskListTool,
}


@pytest.mark.parametrize("name", sorted(_TOOLS))
def test_registered_as_instantiable_builtin(name: str) -> None:
    """
    :param name: The builtin name under test.
    """
    assert name in BUILTIN_NAMES
    assert name in INSTANTIABLE_BUILTINS
    assert isinstance(get_builtin_tool(name, {}), _TOOLS[name])


@pytest.mark.parametrize("name", sorted(_TOOLS))
def test_schema_is_well_formed_and_closed(name: str) -> None:
    """Every tool advertises its own name and refuses unknown arguments.

    :param name: The builtin name under test.
    """
    schema = _TOOLS[name]().get_schema()
    assert schema["type"] == "function"
    function = schema["function"]
    assert function["name"] == name
    assert function["description"]
    assert function["parameters"]["additionalProperties"] is False


def test_declare_requires_a_goal_and_an_acceptance_criterion() -> None:
    """Declaring without a definition of done must not even be expressible."""
    parameters = TaskDeclareTool().get_schema()["function"]["parameters"]
    assert set(parameters["required"]) == {"goal", "acceptance"}
    acceptance = parameters["properties"]["acceptance"]
    assert set(acceptance["required"]) == {"kind", "spec"}
    assert acceptance["properties"]["kind"]["enum"] == list(ACCEPTANCE_KINDS)


def test_check_offers_no_provenance_argument() -> None:
    """The tier is stamped by dispatch; offering it would invite self-certifying."""
    parameters = TaskCheckTool().get_schema()["function"]["parameters"]
    assert "provenance" not in parameters["properties"]
    assert not set(parameters["properties"]) & set(PROVENANCE_TIERS)
    assert set(parameters["required"]) == {"task_id", "outcome"}
    assert parameters["properties"]["outcome"]["enum"] == list(CHECK_OUTCOMES)


def test_close_requires_a_verdict_and_a_reason() -> None:
    """A verdict without a reason is not a record anyone can act on."""
    parameters = TaskCloseTool().get_schema()["function"]["parameters"]
    assert set(parameters["required"]) == {"task_id", "state", "reason"}
    assert parameters["properties"]["state"]["enum"] == list(TERMINAL_STATES)


def test_list_takes_nothing_and_offers_both_scopes() -> None:
    """Asking "what am I doing" must be a zero-argument call."""
    parameters = TaskListTool().get_schema()["function"]["parameters"]
    assert parameters["required"] == []
    assert parameters["properties"]["scope"]["enum"] == ["session", "open"]
    assert parameters["properties"]["state"]["items"]["enum"] == list(STATES)


def test_schema_vocabularies_match_the_evaluator() -> None:
    """The literals in the schemas are the evaluator's, not a stale copy."""
    declare = TaskDeclareTool().get_schema()["function"]["parameters"]
    close = TaskCloseTool().get_schema()["function"]["parameters"]
    check = TaskCheckTool().get_schema()["function"]["parameters"]
    listing = TaskListTool().get_schema()["function"]["parameters"]
    assert declare["properties"]["acceptance"]["properties"]["kind"]["enum"] == list(
        ACCEPTANCE_KINDS
    )
    assert close["properties"]["state"]["enum"] == list(TERMINAL_STATES)
    assert check["properties"]["outcome"]["enum"] == list(CHECK_OUTCOMES)
    assert listing["properties"]["state"]["items"]["enum"] == list(STATES)
