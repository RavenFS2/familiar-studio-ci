"""Freebuff's stock TUI must never confuse saved history with completed work."""

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

import pytest

from omnigent.freebuff_native import (
    NativeFreebuff,
    NativeFreebuffError,
    _read_result,
    _startup_action,
    validate_free_admission,
    write_free_admission,
)


def saved(chat: Path, nonce: str, *, output_type="lastMessage", content="answer", error=""):
    chat.mkdir(parents=True, exist_ok=True)
    state = {"traceSessionId": "trace-new", "output": {"type": output_type, "message": error}}
    (chat / "run-state.json").write_text(json.dumps(state))
    messages = [
        {"variant": "user", "content": f"request {nonce}"},
        {
            "variant": "ai",
            "content": "",
            "blocks": [
                {"type": "text", "textType": "reasoning", "content": "private reasoning"},
                {"type": "text", "textType": "text", "content": content},
            ],
        },
    ]
    (chat / "chat-messages.json").write_text(json.dumps(messages))


def test_reader_requires_nonce_and_ignores_reasoning(tmp_path):
    saved(tmp_path, "ours")
    assert _read_result(tmp_path, "other") is None
    assert _read_result(tmp_path, "ours") == "answer"


def test_reader_correlates_stock_long_prompt_text_attachment(tmp_path):
    saved(tmp_path, "ours")
    path = tmp_path / "chat-messages.json"
    messages = json.loads(path.read_text())
    messages[0]["content"] = ""
    messages[0]["textAttachments"] = [
        {"id": "paste", "content": "long request ours", "preview": "long request", "charCount": 17}
    ]
    path.write_text(json.dumps(messages))
    assert _read_result(tmp_path, "ours") == "answer"


@pytest.mark.parametrize(
    "attachments",
    [
        [{"content": "different request", "preview": "ours"}],
        [{"content": {"nonce": "ours"}, "preview": "ours"}],
        [{"content": ["ours"]}],
        {"content": "ours"},
        ["ours", None, 123],
    ],
)
def test_attachment_preview_or_malformed_data_never_proves_prompt(tmp_path, attachments):
    saved(tmp_path, "ours")
    path = tmp_path / "chat-messages.json"
    messages = json.loads(path.read_text())
    messages[0]["content"] = ""
    messages[0]["textAttachments"] = attachments
    path.write_text(json.dumps(messages))
    assert _read_result(tmp_path, "ours") is None


def test_checkpoint_error_and_torn_files_are_not_completion(tmp_path):
    saved(
        tmp_path,
        "ours",
        output_type="error",
        error=(
            "The session ended before this response completed. "
            "Partial progress has been preserved."
        ),
    )
    assert _read_result(tmp_path, "ours") is None
    (tmp_path / "run-state.json").write_text("{")
    assert _read_result(tmp_path, "ours") is None


def test_success_state_must_not_read_older_partial_messages(tmp_path):
    saved(tmp_path, "ours", content="partial")
    state = tmp_path / "run-state.json"
    messages = tmp_path / "chat-messages.json"
    os.utime(messages, ns=(1_000_000_000, 1_000_000_000))
    os.utime(state, ns=(2_000_000_000, 2_000_000_000))
    assert _read_result(tmp_path, "ours") is None


def test_upstream_error_is_sanitized(tmp_path):
    saved(tmp_path, "ours", output_type="error", error="quota exceeded secret-value")
    with pytest.raises(NativeFreebuffError, match="QUOTA_EXHAUSTED") as exc:
        _read_result(tmp_path, "ours")
    assert "secret-value" not in str(exc.value)


STREAM_ERROR = (
    "Agent run error: The connection kept dropping mid-response after several retries. "
    "Please check your network connection and try again."
)


def interrupted(chat, nonces, *, tools=(), complete=False):
    saved(
        chat,
        nonces[-1],
        output_type="lastMessage" if complete else "error",
        error="" if complete else STREAM_ERROR,
        content="finished" if complete else "partial",
    )
    state_path = chat / "run-state.json"
    state = json.loads(state_path.read_text())
    history = [{"role": "user", "content": [{"type": "text", "text": token}]} for token in nonces]
    for index, name in enumerate(tools):
        history.extend(
            [
                {
                    "role": "assistant",
                    "content": [
                        {"type": "tool-call", "toolName": name, "toolCallId": f"call{index}"}
                    ],
                },
                {
                    "role": "tool",
                    "toolName": name,
                    "toolCallId": f"call{index}",
                    "content": [{"type": "json", "value": "done"}],
                },
            ]
        )
    state["sessionState"] = {
        "mainAgentState": {"subagents": [], "childRunIds": [], "messageHistory": history}
    }
    state_path.write_text(json.dumps(state))
    messages = []
    for index, nonce in enumerate(nonces):
        messages.extend(
            [
                {"variant": "user", "content": f"[request-id: {nonce}]"},
                {
                    "variant": "ai",
                    "blocks": [
                        *(
                            [
                                {
                                    "type": "tool",
                                    "toolName": name,
                                    "toolCallId": f"call{i}",
                                    "output": "done",
                                }
                                for i, name in enumerate(tools)
                            ]
                            if index == 0
                            else []
                        ),
                        {
                            "type": "text",
                            "textType": "text",
                            "content": "finished" if complete else "partial",
                        },
                    ],
                },
            ]
        )
    (chat / "chat-messages.json").write_text(json.dumps(messages))


@pytest.mark.parametrize(
    "tools,code",
    [
        ([], "STREAM_INTERRUPTED"),
        (["read_files"], "STREAM_INTERRUPTED"),
        (["write_file"], "PARTIAL_EXECUTION"),
        (["run_terminal_command"], "PARTIAL_EXECUTION"),
        (["unknown"], "PARTIAL_EXECUTION"),
    ],
)
def test_stream_recovery_admission_checks_actual_tool_effects(tmp_path, tools, code):
    interrupted(tmp_path, ["ours"], tools=tools)
    with pytest.raises(NativeFreebuffError) as exc:
        _read_result(tmp_path, "ours")
    assert exc.value.code == code


def test_recovery_requires_exact_user_chain_and_fresh_state(tmp_path):
    interrupted(tmp_path, ["ours", "recovery"], complete=True)
    assert _read_result(tmp_path, "recovery") is None
    assert _read_result(tmp_path, "ours", recoveries=("other",)) is None
    assert _read_result(tmp_path, "ours", recoveries=("recovery",)) == "finished"
    state = (tmp_path / "run-state.json").read_bytes()
    assert _read_result(tmp_path, "ours", recoveries=("recovery",), previous_state=state) is None


def test_pending_read_tool_is_not_admitted_for_recovery(tmp_path):
    interrupted(tmp_path, ["ours"], tools=["read_files"])
    path = tmp_path / "chat-messages.json"
    messages = json.loads(path.read_text())
    messages[1]["blocks"][0]["output"] = None
    path.write_text(json.dumps(messages))
    with pytest.raises(NativeFreebuffError, match="PARTIAL_EXECUTION"):
        _read_result(tmp_path, "ours")


@pytest.mark.parametrize("extra", [None, "bad", {"variant": "tool"}, {"variant": []}])
def test_malformed_message_history_forbids_recovery(tmp_path, extra):
    interrupted(tmp_path, ["ours"])
    path = tmp_path / "chat-messages.json"
    messages = json.loads(path.read_text())
    messages.append(extra)
    path.write_text(json.dumps(messages))
    with pytest.raises(NativeFreebuffError, match="PARTIAL_EXECUTION"):
        _read_result(tmp_path, "ours")


@pytest.mark.parametrize(
    "block",
    [
        {"type": []},
        {"type": {}},
        {"type": "tool", "toolName": "read_files", "output": "early", "pendingExecution": True},
    ],
)
def test_malformed_or_pending_blocks_forbid_recovery(tmp_path, block):
    interrupted(tmp_path, ["ours"])
    path = tmp_path / "chat-messages.json"
    messages = json.loads(path.read_text())
    messages[1]["blocks"].append(block)
    path.write_text(json.dumps(messages))
    with pytest.raises(NativeFreebuffError, match="PARTIAL_EXECUTION"):
        _read_result(tmp_path, "ours")


@pytest.mark.parametrize(
    "change", ["missing", "hidden_write", "child", "pruned", "pending", "mismatched", "compacted"]
)
def test_authoritative_history_must_prove_no_hidden_effects(tmp_path, change):
    interrupted(tmp_path, ["ours"], tools=["read_files"])
    path = tmp_path / "run-state.json"
    state = json.loads(path.read_text())
    main = state["sessionState"]["mainAgentState"]
    if change == "missing":
        state.pop("sessionState")
    elif change == "hidden_write":
        main["messageHistory"].append(
            {
                "role": "assistant",
                "content": [
                    {"type": "tool-call", "toolName": "write_file", "toolCallId": "hidden"}
                ],
            }
        )
    elif change == "child":
        main["childRunIds"] = ["hidden-child"]
    elif change == "pruned":
        main["messageHistory"].pop(0)
    elif change == "pending":
        main["messageHistory"].pop()
    elif change == "compacted":
        main["messageHistory"][0]["content"][0]["text"] = (
            "<conversation_summary>ours</conversation_summary>"
        )
    else:
        main["messageHistory"][1]["content"][0]["toolCallId"] = "different"
        main["messageHistory"][2]["toolCallId"] = "different"
    path.write_text(json.dumps(state))
    # Preserve stock write order.
    messages = tmp_path / "chat-messages.json"
    messages.write_bytes(messages.read_bytes())
    with pytest.raises(NativeFreebuffError, match="PARTIAL_EXECUTION"):
        _read_result(tmp_path, "ours")


def test_no_completion_on_error_or_empty_assistant(tmp_path):
    saved(tmp_path, "ours", content="")
    assert _read_result(tmp_path, "ours") is None


class Harness(NativeFreebuff):
    """Only the external process is faked; lifecycle and reader remain real."""

    def __init__(self, root, *, hang=False, crash=False):
        super().__init__(root, timeout=0.15)
        self._home = root
        self._chat_root = root / "chats"
        self._chat_root.mkdir()
        self.hang = hang
        self.crash = crash
        self.cleaned = 0
        self.sent = []
        self.panes = 0
        self._poll_interval = 0.001

    def _preflight(self):
        pass

    def _acquire_lock(self):
        pass

    async def _start(self):
        self.panes = 0
        self.chat = self._chat_root / self._nonce
        self.chat.mkdir()

    async def _pane(self):
        if self.crash:
            return False, ""
        self.panes += 1
        if self.panes == 1:
            return True, "FREE · 25/25 Freebucks daily\n› GLM 5.3 Flash\n5 Freebucks/hr"
        return True, "GLM 5.3 Flash · 1h left\nEnter a coding task or / for commands"

    async def _invoke(self, *args, data=None, check=True):
        return ""

    async def _send(self, text):
        self.sent.append(text)
        if not self.hang:
            saved(self.chat, self._nonce)

    async def _cleanup(self):
        self.cleaned += 1


class RecoveryHarness(Harness):
    def __init__(self, root, *, tools=(), persist_error=False):
        super().__init__(root)
        self.timeout = 1
        self.tools = tools
        self.persist_error = persist_error
        self._recovery_delay = 0.001

    async def _send(self, text):
        self.sent.append(text)
        nonces = [s.split("[request-id: ", 1)[1].split("]", 1)[0] for s in self.sent]
        interrupted(
            self.chat,
            nonces,
            tools=self.tools,
            complete=len(self.sent) > 1 and not self.persist_error,
        )


def test_stream_error_continues_same_chat_once_without_replaying_task(tmp_path):
    async def check():
        driver = RecoveryHarness(tmp_path, tools=["read_files"])
        assert await driver.run("ORIGINAL_TASK") == "finished"
        assert len(driver.sent) == 2
        assert "ORIGINAL_TASK" not in driver.sent[1]
        assert len(list(driver._chat_root.iterdir())) == 1
        assert driver.cleaned == 1

    asyncio.run(check())


@pytest.mark.parametrize(
    "tools,count,code",
    [
        ([], 2, "STREAM_INTERRUPTED"),
        (["write_file"], 1, "PARTIAL_EXECUTION"),
    ],
)
def test_recovery_is_bounded_and_never_replays_mutations(tmp_path, tools, count, code):
    async def check():
        driver = RecoveryHarness(tmp_path, tools=tools, persist_error=True)
        with pytest.raises(NativeFreebuffError) as exc:
            await driver.run("work")
        assert exc.value.code == code
        assert len(driver.sent) == count
        assert driver.cleaned == 1

    asyncio.run(check())


def test_cancellation_during_recovery_backoff_never_resubmits(tmp_path):
    async def check():
        driver = RecoveryHarness(tmp_path)
        driver._recovery_delay = 0.5
        driver.timeout = 1
        task = asyncio.create_task(driver.run("work"))
        while not driver.sent:
            await asyncio.sleep(0.001)
        await asyncio.sleep(0.01)
        await driver.cancel()
        with pytest.raises(NativeFreebuffError, match="CANCELLED"):
            await task
        assert len(driver.sent) == 1

    asyncio.run(check())


def test_expired_admission_during_recovery_never_sends_enter(tmp_path):
    async def check():
        driver = RecoveryHarness(tmp_path)
        pane = driver._pane

        async def expire_after_error():
            alive, text = await pane()
            if driver.sent:
                (tmp_path / "omnigent-freebuff-admission.json").unlink(missing_ok=True)
            return alive, text

        driver._pane = expire_after_error
        with pytest.raises(NativeFreebuffError, match="FREE_ENTITLEMENT_REQUIRED"):
            await driver.run("work")
        assert len(driver.sent) == 1

    asyncio.run(check())


def test_inflight_error_snapshot_waits_for_ready_before_continuation(tmp_path):
    async def check():
        driver = RecoveryHarness(tmp_path)
        pane = driver._pane
        busy_polls = 0

        async def busy_then_ready():
            nonlocal busy_polls
            if driver.sent and busy_polls < 4:
                busy_polls += 1
                assert len(driver.sent) == 1
                return True, "GLM 5.3 Flash · 1h left\nworking..."
            return await pane()

        driver._pane = busy_then_ready
        assert await driver.run("work") == "finished"
        assert busy_polls == 4

    asyncio.run(check())


def test_fresh_run_ignores_existing_chat_and_cleans(tmp_path):
    async def check():
        driver = Harness(tmp_path)
        saved(driver._chat_root / "old", "old", content="stale")
        assert await driver.run("do work") == "answer"
        assert len(driver.sent) == 1
        assert driver.cleaned == 1
        first_nonce = driver._nonce
        assert await driver.run("next work") == "answer"
        assert driver._nonce != first_nonce
        assert driver.cleaned == 2

    asyncio.run(check())


@pytest.mark.parametrize("crash,code", [(False, "TIMEOUT"), (True, "PROCESS_EXITED")])
def test_timeout_and_crash_clean_up(tmp_path, crash, code):
    async def check():
        driver = Harness(tmp_path, hang=True, crash=crash)
        with pytest.raises(NativeFreebuffError) as exc:
            await driver.run("work")
        assert exc.value.code == code
        assert driver.cleaned == 1

    asyncio.run(check())


def test_cancel_never_returns_partial_success(tmp_path):
    async def check():
        driver = Harness(tmp_path, hang=True)
        task = asyncio.create_task(driver.run("work"))
        while not driver.sent:
            await asyncio.sleep(0.001)
        await driver.cancel()
        with pytest.raises(NativeFreebuffError) as exc:
            await task
        assert exc.value.code == "CANCELLED"
        assert driver.cleaned >= 1
        await driver.close()

    asyncio.run(check())


def test_multiline_prompt_uses_literal_buffer_not_shell(tmp_path):
    async def check():
        driver = NativeFreebuff(tmp_path)
        calls = []

        async def invoke(*args, data=None, check=True):
            calls.append((args, data))
            return ""

        driver._invoke = invoke
        driver._nonce = "unique"
        text = "first\n$(touch forbidden)\n`command`\nlast"
        await driver._send(text)
        assert calls[0][0] == ("load-buffer", "-b", "unique", "-")
        assert calls[0][1] == text.encode()
        assert calls[1][0] == ("paste-buffer", "-p", "-d", "-b", "unique", "-t", "worker")
        assert calls[2][0] == ("send-keys", "-t", "worker", "Enter")

    asyncio.run(check())


def test_model_picker_requires_daily_free_credit_and_pinned_default():
    assert _startup_action("Meet Freebucks\nShown once. Press any key to continue") == "Escape"
    assert (
        _startup_action("FREE · 25/25 Freebucks daily\n› GLM 5.3 Flash\n5 Freebucks/hr") == "Enter"
    )
    for pane in (
        "FREE · 0/25 Freebucks daily\n› GLM 5.3 Flash\n5 Freebucks/hr",
        "Wallet 100 Freebucks\n› GLM 5.3 Flash\n5 Freebucks/hr",
        "FREE · 25/25 Freebucks daily\n› premium model\n5 Freebucks/hr",
    ):
        with pytest.raises(NativeFreebuffError, match="FREE_ENTITLEMENT_REQUIRED"):
            _startup_action(pane)


def test_expired_slot_opens_picker_instead_of_enter_to_rejoin():
    assert (
        _startup_action("Press Enter to continue in a new session\nChange model   Esc") == "Escape"
    )
    # The next screen must independently prove available daily credit.
    with pytest.raises(NativeFreebuffError, match="FREE_ENTITLEMENT_REQUIRED"):
        _startup_action("FREE · 0/25 Freebucks daily\n› GLM 5.3 Flash\n5 Freebucks/hr")


def test_boxed_stock_model_picker_uses_only_selected_daily_free_row():
    pane = (
        "  │ FREE · 25/25 Freebucks daily · resets in 21h 36m │\n"
        "  │ › GLM 5.3 Flash                               │\n"
        "  │   5 Freebucks/hr                              │\n"
        "  │   premium model                               │\n"
        "  │   1 Freebucks/hr                              │\n"
    )
    assert _startup_action(pane) == "Enter"
    with pytest.raises(NativeFreebuffError, match="FREE_ENTITLEMENT_REQUIRED"):
        _startup_action(pane.replace("25/25", "4/25"))


def test_cleanup_kills_only_owned_server_and_releases_resources(tmp_path):
    async def check():
        driver = NativeFreebuff(tmp_path)
        driver._temp = tempfile.TemporaryDirectory(dir=tmp_path)
        owned = Path(driver._temp.name)
        driver._socket = owned / "tmux"
        driver._lock_file = (tmp_path / "lock").open("a+b")
        lock = driver._lock_file
        calls = []

        async def invoke(*args, data=None, check=True):
            calls.append((driver._socket, args))
            return ""

        driver._invoke = invoke
        await driver._cleanup()
        await driver._cleanup()
        assert calls == [(owned / "tmux", ("kill-server",))]
        assert lock.closed
        assert not owned.exists()
        assert (tmp_path / "lock").exists()  # Never unlink an inode others may lock.

    asyncio.run(check())


def test_cancel_during_pane_read_is_reported_as_cancelled(tmp_path):
    async def check():
        driver = Harness(tmp_path)

        async def pane():
            await driver.cancel()
            raise NativeFreebuffError("PROCESS_EXITED")

        driver._pane = pane
        with pytest.raises(NativeFreebuffError) as exc:
            await driver.run("work")
        assert exc.value.code == "CANCELLED"

    asyncio.run(check())


def test_daily_admission_receipt_created_only_after_ready_editor(tmp_path):
    async def check():
        driver = Harness(tmp_path)
        assert await driver.run("work") == "answer"
        receipt = json.loads((tmp_path / "omnigent-freebuff-admission.json").read_text())
        assert receipt["daily_before"] == 25
        assert receipt["price"] == 5
        assert receipt["model"] == "GLM 5.3 Flash"
        assert 0 < receipt["expires_at"] - receipt["admitted_at"] <= 3600

    asyncio.run(check())


def test_picker_enter_without_editor_never_creates_receipt(tmp_path):
    async def check():
        driver = Harness(tmp_path)

        async def pane():
            return True, "FREE · 25/25 Freebucks daily\n› GLM 5.3 Flash\n5 Freebucks/hr"

        driver._pane = pane
        with pytest.raises(NativeFreebuffError, match="TIMEOUT"):
            await driver.run("work")
        assert not (tmp_path / "omnigent-freebuff-admission.json").exists()
        assert not driver.sent

    asyncio.run(check())


def test_valid_receipt_allows_existing_editor_without_new_purchase(tmp_path):
    async def check():
        now = time.time()
        write_free_admission(
            tmp_path, admitted_at=now, expires_at=now + 3600, daily_before=25, price=5
        )
        driver = Harness(tmp_path)

        async def pane():
            return True, "GLM 5.3 Flash · 51m left\nEnter a coding task or / for commands"

        driver._pane = pane
        assert await driver.run("work") == "answer"

    asyncio.run(check())


@pytest.mark.parametrize(
    "change,pane,now",
    [
        ({"expires_at": 1100}, "GLM 5.3 Flash · 1m left", 1200),
        ({"model": "other"}, "GLM 5.3 Flash · 51m left", 1100),
        ({}, "GLM 5.3 Flash · 1h left", 1800),
        ({}, "GLM 5.3 Flash · 51m left", 900),
        ({"daily_before": 4}, "GLM 5.3 Flash · 51m left", 1100),
    ],
)
def test_reuse_rejects_expiry_model_extension_clock_rollback_and_wallet(
    tmp_path, change, pane, now
):
    receipt = {
        "model": "GLM 5.3 Flash",
        "admitted_at": 1000,
        "expires_at": 4600,
        "daily_before": 25,
        "price": 5,
        **change,
    }
    (tmp_path / "omnigent-freebuff-admission.json").write_text(json.dumps(receipt))
    assert not validate_free_admission(tmp_path, pane, now=now)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="uses Linux flock")
def test_account_lock_blocks_different_workspaces(tmp_path):
    first = NativeFreebuff(tmp_path / "one")
    second = NativeFreebuff(tmp_path / "two")
    first._home = second._home = tmp_path
    first._acquire_lock()
    try:
        with pytest.raises(NativeFreebuffError, match="WORKSPACE_BUSY"):
            second._acquire_lock()
    finally:
        first._lock_file.close()
