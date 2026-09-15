import pytest

from omnigent.runtime.project_routes import project_routes
from omnigent.spec import AgentSpec
from omnigent.spec.types import ExecutorSpec, ProviderAuth


def test_families_follow_models_not_gateway_or_harness():
    root = AgentSpec(
        spec_version=1,
        sub_agents=[
            AgentSpec(
                spec_version=1,
                name="first",
                executor=ExecutorSpec(
                    model="anthropic/claude-test",
                    auth=ProviderAuth(name="shared"),
                    config={"harness": "pi"},
                ),
            ),
            AgentSpec(
                spec_version=1,
                name="second",
                executor=ExecutorSpec(
                    model="google/gemini-test",
                    auth=ProviderAuth(name="shared"),
                    config={"harness": "pi"},
                ),
            ),
        ],
    )
    routes = project_routes(root)
    assert routes["first"]["provider_family"] == "anthropic"
    assert routes["second"]["provider_family"] == "google"
    assert routes["first"]["account_key"] == routes["second"]["account_key"]


def test_unpinned_and_ambiguous_models_do_not_manufacture_diversity():
    root = AgentSpec(
        spec_version=1,
        sub_agents=[
            AgentSpec(spec_version=1, name="a", executor=ExecutorSpec(config={"harness": "pi"})),
            AgentSpec(
                spec_version=1,
                name="b",
                executor=ExecutorSpec(model="opaque-model", config={"harness": "pi"}),
            ),
        ],
    )
    assert {r["provider_family"] for r in project_routes(root).values()} == {"unknown"}


def test_native_subscription_aliases_share_account():
    root = AgentSpec(
        spec_version=1,
        sub_agents=[
            AgentSpec(
                spec_version=1,
                name="a",
                executor=ExecutorSpec(model="claude-test", config={"harness": "claude-sdk"}),
            ),
            AgentSpec(
                spec_version=1,
                name="b",
                executor=ExecutorSpec(model="claude-test", config={"harness": "claude-native"}),
            ),
        ],
    )
    routes = project_routes(root)
    assert routes["a"]["account_key"] == routes["b"]["account_key"]


def test_impossible_native_family_is_ineligible_for_council():
    root = AgentSpec(
        spec_version=1,
        sub_agents=[
            AgentSpec(
                spec_version=1,
                name="wrong",
                executor=ExecutorSpec(model="gemini-test", config={"harness": "claude-native"}),
            )
        ],
    )
    assert project_routes(root)["wrong"]["provider_family"] == "unknown"


@pytest.mark.parametrize(
    "pair",
    [
        ("goose", "goose-native"),
        ("antigravity", "antigravity-native"),
        ("claude", "native-claude"),
    ],
)
def test_native_aliases_do_not_multiply_account_budget(pair):
    root = AgentSpec(
        spec_version=1,
        sub_agents=[
            AgentSpec(
                spec_version=1,
                name=str(index),
                executor=ExecutorSpec(model="claude-test", config={"harness": harness}),
            )
            for index, harness in enumerate(pair)
        ],
    )
    assert len({r["account_key"] for r in project_routes(root).values()}) == 1
