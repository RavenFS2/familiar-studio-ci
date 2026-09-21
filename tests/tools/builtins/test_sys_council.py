"""Schema contract for the ``sys_council_send`` builtin."""

from __future__ import annotations

import jsonschema

from omnigent.orchestration.council import STANCE_AGREE, STANCE_AMEND, STANCE_OBJECT
from omnigent.tools.builtins.council import SysCouncilSendTool


def _schema() -> dict:
    return SysCouncilSendTool().get_schema()["function"]


class TestSchema:
    def test_name(self) -> None:
        assert SysCouncilSendTool.name() == "sys_council_send"
        assert _schema()["name"] == "sys_council_send"

    def test_required_fields(self) -> None:
        params = _schema()["parameters"]
        assert set(params["required"]) == {"target_session_id", "round_index", "input"}

    def test_stance_enum_reuses_council_constants(self) -> None:
        stance = _schema()["parameters"]["properties"]["stance"]
        assert set(stance["enum"]) == {STANCE_AGREE, STANCE_OBJECT, STANCE_AMEND}

    def test_valid_payload_passes_jsonschema(self) -> None:
        jsonschema.validate(
            {
                "target_session_id": "abc123",
                "round_index": 2,
                "stance": STANCE_OBJECT,
                "input": "I dispute the scope split.",
            },
            _schema()["parameters"],
        )

    def test_additional_properties_rejected(self) -> None:
        params = _schema()["parameters"]
        assert params.get("additionalProperties") is False

    def test_description_states_the_boundaries(self) -> None:
        description = _schema()["description"]
        assert "council" in description.lower()
        assert "seat" in description.lower()


class TestSeatStampSchema:
    def test_council_seat_advertised_under_grant(self) -> None:
        import json

        from omnigent.spec.types import AgentSpec, ToolsConfig
        from omnigent.tools.manager import ToolManager

        spec = AgentSpec(
            spec_version=1,
            name="chair",
            council_messaging=True,
            tools=ToolsConfig(agents=["seat"]),
            sub_agents=[AgentSpec(spec_version=1, name="seat")],
        )
        for sc in ToolManager(spec).get_tool_schemas():
            if sc["function"]["name"] == "sys_session_send":
                args = json.dumps(sc["function"]["parameters"]["properties"]["args"])
                assert "council_seat" in args
                return
        raise AssertionError("sys_session_send not registered")

    def test_council_seat_absent_without_grant(self) -> None:
        import json

        from omnigent.spec.types import AgentSpec, ToolsConfig
        from omnigent.tools.manager import ToolManager

        spec = AgentSpec(
            spec_version=1,
            name="plain",
            tools=ToolsConfig(agents=["seat"]),
            sub_agents=[AgentSpec(spec_version=1, name="seat")],
        )
        for sc in ToolManager(spec).get_tool_schemas():
            if sc["function"]["name"] == "sys_session_send":
                args = json.dumps(sc["function"]["parameters"]["properties"]["args"])
                assert "council_seat" not in args
                return
        raise AssertionError("sys_session_send not registered")
