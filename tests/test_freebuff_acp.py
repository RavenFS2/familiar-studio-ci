"""ACP contract without vendor calls or tmux."""

import asyncio
from pathlib import Path

import pytest

from omnigent.freebuff_acp import FreebuffAcp


class Driver:
    instances = []

    def __init__(self, cwd):
        self.cwd = cwd
        self.prompts = []
        self.closed = False
        self.instances.append(self)

    async def run(self, prompt):
        self.prompts.append(prompt)
        return "FS_FREEBUFF_OK"

    async def close(self):
        self.closed = True

    async def cancel(self):
        pass


async def request(server, method, params=None, rid=1):
    await server.handle({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
    await server.drain()


@pytest.mark.asyncio
async def test_real_response_update_and_context_replay(tmp_path):
    messages = []
    server = FreebuffAcp(messages.append, Driver)
    await request(server, "initialize")
    assert messages[-1]["result"]["protocolVersion"] == 1
    await request(server, "session/new", {"cwd": str(tmp_path), "mcpServers": []})
    sid = messages[-1]["result"]["sessionId"]
    params = {"sessionId": sid, "prompt": [{"type": "text", "text": "first"}]}
    await request(server, "session/prompt", params)
    assert messages[-2]["params"]["update"]["content"]["text"] == "FS_FREEBUFF_OK"
    assert messages[-1]["result"]["stopReason"] == "end_turn"
    params["prompt"][0]["text"] = "second"
    await request(server, "session/prompt", params)
    assert "first" in Driver.instances[-1].prompts[-1]
    assert "second" in Driver.instances[-1].prompts[-1]
    await server.close()
    assert Driver.instances[-1].closed


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{"mcpServers": [{"name": "tools"}]}, {"model": "paid"}])
async def test_unsupported_capabilities_rejected(tmp_path, extra):
    messages = []
    server = FreebuffAcp(messages.append, Driver)
    await request(server, "session/new", {"cwd": str(tmp_path), **extra})
    assert "error" in messages[-1]
    assert not server.sessions


@pytest.mark.asyncio
async def test_failure_is_not_completion_and_does_not_leak_error(tmp_path):
    class Failure(Driver):
        async def run(self, prompt):
            raise RuntimeError("secret-value-from-vendor")

    messages = []
    server = FreebuffAcp(messages.append, Failure)
    await request(server, "session/new", {"cwd": str(tmp_path)})
    sid = messages[-1]["result"]["sessionId"]
    await request(
        server, "session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}]}
    )
    assert "error" in messages[-1]
    assert "secret-value" not in str(messages)
    assert not server.sessions[sid].history
    await server.close()


@pytest.mark.asyncio
async def test_cancel_accepts_notification_while_prompt_runs(tmp_path):
    started = asyncio.Event()

    class Waiting(Driver):
        async def run(self, prompt):
            started.set()
            await asyncio.Event().wait()

    messages = []
    server = FreebuffAcp(messages.append, Waiting)
    await request(server, "session/new", {"cwd": str(tmp_path)})
    sid = messages[-1]["result"]["sessionId"]
    await server.handle(
        {
            "id": 2,
            "method": "session/prompt",
            "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}]},
        }
    )
    await started.wait()
    await server.handle({"method": "session/cancel", "params": {"sessionId": sid}})
    await server.drain()
    assert messages[-1]["id"] == 2
    assert messages[-1]["result"]["stopReason"] == "cancelled"
    assert not server.sessions[sid].history
    await server.close()


@pytest.mark.asyncio
async def test_invalid_content_paths_and_session_ids(tmp_path):
    messages = []
    server = FreebuffAcp(messages.append, Driver)
    for cwd in ["relative", str(tmp_path / "missing")]:
        await request(server, "session/new", {"cwd": cwd})
        assert "error" in messages[-1]
    await request(server, "session/new", {"cwd": str(tmp_path)})
    sid = messages[-1]["result"]["sessionId"]
    for prompt in [[], [{"type": "image", "data": "abc"}], [{"type": "text", "text": ""}]]:
        await request(server, "session/prompt", {"sessionId": sid, "prompt": prompt})
        assert "error" in messages[-1]
    await request(server, "session/prompt", {"sessionId": "unknown", "prompt": []})
    assert "error" in messages[-1]
    assert Driver.instances[-1].cwd == Path(tmp_path)
    await server.close()


@pytest.mark.asyncio
async def test_cancel_before_task_starts_still_answers_prompt(tmp_path):
    messages = []
    server = FreebuffAcp(messages.append, Driver)
    await request(server, "session/new", {"cwd": str(tmp_path)})
    sid = messages[-1]["result"]["sessionId"]
    await server.handle(
        {
            "id": 2,
            "method": "session/prompt",
            "params": {
                "sessionId": sid,
                "prompt": [{"type": "text", "text": "hi"}],
            },
        }
    )
    await server.handle({"method": "session/cancel", "params": {"sessionId": sid}})
    assert messages[-1] == {"jsonrpc": "2.0", "id": 2, "result": {"stopReason": "cancelled"}}
    assert not Driver.instances[-1].prompts
    await server.close()


@pytest.mark.asyncio
async def test_sessions_do_not_share_context_and_reject_oversize(tmp_path):
    messages = []
    server = FreebuffAcp(messages.append, Driver)
    await request(server, "session/new", {"cwd": str(tmp_path)})
    first = messages[-1]["result"]["sessionId"]
    await request(
        server,
        "session/prompt",
        {
            "sessionId": first,
            "prompt": [
                {"type": "text", "text": "secret-first-session"},
            ],
        },
    )
    await request(server, "session/new", {"cwd": str(tmp_path)})
    second = messages[-1]["result"]["sessionId"]
    await request(
        server,
        "session/prompt",
        {
            "sessionId": second,
            "prompt": [
                {"type": "text", "text": "second-session"},
            ],
        },
    )
    assert "secret-first-session" not in Driver.instances[-1].prompts[0]
    await request(
        server,
        "session/prompt",
        {
            "sessionId": second,
            "prompt": [
                {"type": "text", "text": "a" * 256_000},
            ],
        },
    )
    assert "error" in messages[-1]
    assert len(Driver.instances[-1].prompts) == 1
    await server.close()
