"""Runner dispatch wiring for the ``delivery_receipt`` builtin (FS-OMNI-12).

Same discipline as ``test_tool_dispatch_memory_research``: a builtin
advertised via ToolManager schemas is dead at runtime unless it also has a
dispatch-table entry, an execute branch, and (for native harnesses) a
relay-set entry — these tests pin all three surfaces plus the handler's
POST to the server's FS-OMNI-11 route.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import httpx

from omnigent.orchestration.artifact_bound_delivery_gate import (
    ArtifactRef,
    compute_artifact_set_digest,
)
from omnigent.runner.delivery_receipt_dispatch import execute_delivery_receipt_tool
from omnigent.runner.tool_dispatch import (
    _ALL_LOCAL_TOOLS,
    _NATIVE_RELAY_BUILTIN_TOOLS,
    should_dispatch_locally,
)


class TestDispatchSurfaces:
    def test_tool_in_local_dispatch_table(self) -> None:
        assert "delivery_receipt" in _ALL_LOCAL_TOOLS
        assert should_dispatch_locally("delivery_receipt")

    def test_tool_in_native_relay_set(self) -> None:
        assert "delivery_receipt" in _NATIVE_RELAY_BUILTIN_TOOLS


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://server")


class TestDeliveryReceiptExecutor:
    async def test_posts_args_to_the_callers_receipt_route(self, tmp_path: Path) -> None:
        seen: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "id": "r1",
                    "outcome": "NOT_READY",
                    "reason_codes": ["TARGET_DRIFT"],
                    "replayed": False,
                },
            )

        # FS-OMNI-13: the runner reads the artifact set from the workspace, so
        # the file must exist; the caller's path may be absolute and Windows-
        # spelled, and the digest may be omitted — both are settled here.
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "app.py").write_bytes(b"app")
        args = {
            "implementer_conversation_id": "a" * 32,
            "reviewer_conversation_id": "b" * 32,
            "artifacts": [{"path": str(tmp_path / "src" / "app.py")}],
        }
        async with _client(handler) as client:
            result = await execute_delivery_receipt_tool(
                args,
                server_client=client,
                conversation_id="conv_parent",
                workspace=tmp_path,
            )

        assert seen["url"] == "http://server/v1/sessions/conv_parent/delivery-receipts"
        body = seen["body"]
        assert isinstance(body, dict)
        assert body["artifacts"] == [
            {"path": "src/app.py", "sha256": hashlib.sha256(b"app").hexdigest(), "size_bytes": 3}
        ]
        assert body["candidate_digest"] == compute_artifact_set_digest(
            [
                ArtifactRef(
                    path="src/app.py", sha256=hashlib.sha256(b"app").hexdigest(), size_bytes=3
                )
            ]
        )
        payload = json.loads(result)
        assert payload["outcome"] == "NOT_READY"
        assert payload["reason_codes"] == ["TARGET_DRIFT"]

    async def test_server_rejection_becomes_readable_error_string(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(400, json={"error": "invalid_input"})

        async with _client(handler) as client:
            result = await execute_delivery_receipt_tool(
                {}, server_client=client, conversation_id="conv_parent"
            )
        assert result.startswith("Error: delivery_receipt returned 400")
        assert "invalid_input" in result

    async def test_missing_server_access_fails_closed(self) -> None:
        result = await execute_delivery_receipt_tool(
            {}, server_client=None, conversation_id="conv_parent"
        )
        assert result.startswith("Error:")

        def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
            raise AssertionError("must not be called without a session id")

        async with _client(handler) as client:
            result = await execute_delivery_receipt_tool(
                {}, server_client=client, conversation_id=None
            )
        assert result.startswith("Error:")
