"""A limit refusal seen by one harness process must be visible to every chooser."""

from datetime import datetime, timedelta, timezone

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.orchestration.provider_cooldown import parse_limit_signal
from omnigent.stores.provider_quota import ProviderQuotaStore

NOW = datetime(2026, 9, 15, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def quota(tmp_path):
    return ProviderQuotaStore(f"sqlite:///{tmp_path / 'quota.db'}")


def _signal(text, *, retry_after=None):
    signal = parse_limit_signal(text, now=NOW, retry_after=retry_after)
    assert signal is not None, text
    return signal


def test_session_limit_with_a_stated_reset_is_durable_and_typed(quota):
    row = quota.record_signal(
        "anthropic",
        "subscription:anthropic",
        _signal("session limit - resets 1:10pm (UTC)"),
        now=NOW,
    )
    assert row["state"] == "rate_limited"
    assert row["until_ts"] == (NOW + timedelta(hours=1, minutes=10)).timestamp()
    reopened = ProviderQuotaStore(quota.storage_location)
    assert reopened.current("anthropic", "subscription:anthropic", now=NOW) == row
    assert (
        "session limit"
        in reopened.current("anthropic", "subscription:anthropic", now=NOW)["last_signal"]
    )


def test_quota_exhaustion_and_rate_limit_are_distinguished(quota):
    exhausted = quota.record_signal(
        "openai", "provider:openai", _signal("quota exceeded"), now=NOW
    )
    limited = quota.record_signal(
        "google", "provider:gemini", _signal("rate limit", retry_after="120"), now=NOW
    )
    assert exhausted["state"] == "exhausted"
    assert limited["state"] == "rate_limited"
    assert limited["until_ts"] == (NOW + timedelta(seconds=120)).timestamp()


def test_a_lane_reads_available_once_its_window_passes(quota):
    quota.record_signal(
        "openai", "provider:openai", _signal("rate limit", retry_after="60"), now=NOW
    )
    later = NOW + timedelta(seconds=61)
    assert quota.current("openai", "provider:openai", now=NOW) is not None
    assert quota.current("openai", "provider:openai", now=later) is None
    assert quota.cooldown_map(now=later) == {}
    # An unknown lane is not a cooled lane.
    assert quota.current("unknown", "unknown", now=NOW) is None


def test_cooldown_map_keys_on_family_and_account_within_the_workspace(quota):
    quota.record_signal("anthropic", "subscription:anthropic", _signal("quota"), now=NOW)
    quota.record_signal("anthropic", "provider:bedrock", _signal("rate limit"), now=NOW)
    with workspace_scope(7):
        quota.record_signal("openai", "provider:openai", _signal("quota"), now=NOW)
        assert set(quota.cooldown_map(now=NOW)) == {("openai", "provider:openai")}
    assert set(quota.cooldown_map(now=NOW)) == {
        ("anthropic", "subscription:anthropic"),
        ("anthropic", "provider:bedrock"),
    }


def test_success_clears_the_lane_and_a_later_signal_replaces_the_window(quota):
    quota.record_signal("openai", "provider:openai", _signal("quota"), now=NOW)
    quota.clear("openai", "provider:openai")
    assert quota.current("openai", "provider:openai", now=NOW) is None
    first = quota.record_signal(
        "openai", "provider:openai", _signal("rate limit", retry_after="30"), now=NOW
    )
    second = quota.record_signal(
        "openai", "provider:openai", _signal("rate limit", retry_after="600"), now=NOW
    )
    assert second["until_ts"] > first["until_ts"]
    assert quota.clear("openai", "nothing-here") is None


def test_harness_cooldown_persists_its_refusal_and_stays_fail_soft(tmp_path):
    from omnigent.runtime.harnesses._provider_cooldown import (
        HarnessCooldown,
        ProviderCooldownError,
    )

    store = ProviderQuotaStore(f"sqlite:///{tmp_path / 'harness.db'}")
    cooldown = HarnessCooldown(
        store=store, provider_family="anthropic", account_key="subscription:anthropic"
    )
    error = Exception("You've hit your session limit - resets 1:10pm (UTC)")
    assert isinstance(cooldown.failure("conv", error), ProviderCooldownError)
    assert store.current("anthropic", "subscription:anthropic")["state"] == "rate_limited"
    # An ordinary failure is not a limit and records nothing.
    assert cooldown.failure("conv", Exception("connection reset")) is None

    # No store, an unnamed lane, or a store that raises: the harness still
    # refuses locally rather than losing the turn to a bookkeeping error.
    class _Broken:
        def record_signal(self, *args, **kwargs):
            raise RuntimeError("database is gone")

    assert isinstance(HarnessCooldown().failure("conv", error), ProviderCooldownError)
    assert isinstance(HarnessCooldown(store=store).failure("conv", error), ProviderCooldownError)
    assert isinstance(
        HarnessCooldown(store=_Broken(), provider_family="anthropic", account_key="a").failure(
            "conv", error
        ),
        ProviderCooldownError,
    )
