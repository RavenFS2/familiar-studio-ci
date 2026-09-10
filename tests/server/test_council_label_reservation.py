"""The ``omnigent.council.*`` label namespace is runner-reserved.

The council roster, stage gate, and durable send cap all trust these
labels; if an ordinary session editor could PATCH or seed them, the
whole authorization store is forgeable. These tests pin the server-side
reservation (create = hard reject; PATCH = bound-runner-only), mirroring
the ``cost_control.*`` precedent.
"""

from __future__ import annotations

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.orchestration.council_roster import (
    LABEL_COUNCIL_ID,
    LABEL_SEAT,
    LABEL_STAGE,
)
from omnigent.server.routes._sessions.helpers import (
    _reject_reserved_council_label_seed,
    _require_cost_control_label_authority,
    reserved_council_keys,
)


class TestReservedKeys:
    def test_detects_every_council_key(self) -> None:
        labels = {
            LABEL_SEAT: "true",
            LABEL_COUNCIL_ID: "c1",
            LABEL_STAGE: "debate",
            "omnigent.council.sent": "3",
            "team": "ml",
        }
        assert set(reserved_council_keys(labels)) == {
            LABEL_SEAT,
            LABEL_COUNCIL_ID,
            LABEL_STAGE,
            "omnigent.council.sent",
        }

    def test_empty_when_none_present(self) -> None:
        assert reserved_council_keys({"team": "ml"}) == ()


class TestCreateSeedRejection:
    def test_council_seed_at_create_is_rejected(self) -> None:
        with pytest.raises(OmnigentError) as exc:
            _reject_reserved_council_label_seed({LABEL_SEAT: "true"})
        assert exc.value.code == ErrorCode.INVALID_INPUT

    def test_none_and_plain_labels_pass(self) -> None:
        _reject_reserved_council_label_seed(None)
        _reject_reserved_council_label_seed({"team": "ml"})


class TestPatchRunnerAuthority:
    def test_client_without_token_denied_multi_user(self) -> None:
        with pytest.raises(OmnigentError) as exc:
            _require_cost_control_label_authority(
                reserved_keys=[LABEL_SEAT],
                tunnel_token=None,
                bound_runner_id="runner_1",
                allowed_tunnel_tokens=frozenset({"tok"}),
                multi_user=True,
                namespace="omnigent.council.",
            )
        assert exc.value.code == ErrorCode.FORBIDDEN
        assert "omnigent.council." in str(exc.value)

    def test_allowlisted_runner_token_allowed(self) -> None:
        _require_cost_control_label_authority(
            reserved_keys=[LABEL_SEAT],
            tunnel_token="tok",
            bound_runner_id="runner_1",
            allowed_tunnel_tokens=frozenset({"tok"}),
            multi_user=True,
            namespace="omnigent.council.",
        )

    def test_single_user_skips_check(self) -> None:
        _require_cost_control_label_authority(
            reserved_keys=[LABEL_SEAT],
            tunnel_token=None,
            bound_runner_id=None,
            allowed_tunnel_tokens=None,
            multi_user=False,
            namespace="omnigent.council.",
        )
