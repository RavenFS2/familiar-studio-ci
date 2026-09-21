"""Trusted limits cannot silently become unlimited or change after startup."""

import pytest

from omnigent.server.server_config import AdmissionLimitConfig, admission_limit_config


@pytest.mark.parametrize("bad", [None, True, False, 0, -1, "2", 1.5])
@pytest.mark.parametrize("field", ["default_provider_limit", "default_host_limit"])
def test_reject_invalid_limits(field, bad):
    with pytest.raises(ValueError):
        AdmissionLimitConfig(**{field: bad})


def test_snapshot_does_not_share_mutable_account_mapping():
    accounts = {"provider:one": 2}
    config = AdmissionLimitConfig(provider_accounts=accounts)
    accounts["provider:one"] = 999
    assert config.provider_limit("provider:one") == 2
    assert config.provider_limit("unknown") == 1
    with pytest.raises(TypeError):
        config.provider_accounts["provider:one"] = 999


@pytest.mark.parametrize(
    "value",
    [
        None,
        {},
        {"default_provider_limit": 1},
        {
            "default_provider_limit": 1,
            "default_host_limit": 4,
            "provider_accounts": {"x": True},
        },
    ],
)
def test_present_config_requires_complete_valid_limits(value):
    with pytest.raises(ValueError):
        admission_limit_config({"admission_limits": value})


def test_absent_section_has_finite_safe_defaults():
    assert admission_limit_config({}).default_host_limit == 4
