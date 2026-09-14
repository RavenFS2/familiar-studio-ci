"""Exercise the gateway through actual subprocesses, including a pinned donor when supplied."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pytest

from omnigent.runtime.lemmalog_gateway import LemmalogGateway, execute_provenance_memory
from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.provenance_memory import ProvenanceMemoryTool


@pytest.fixture
def donor(tmp_path: Path) -> tuple[str, ...]:
    """An executable MCP fixture models persistence failures, never mocks the gateway."""
    script = tmp_path / "donor.py"
    script.write_text(
        """import json, os, sys
from pathlib import Path
p = Path(os.environ['LEMMALOG_MCP_PATH'])
state = []
if p.exists():
    try:
        state = json.loads(p.read_text())
    except Exception:
        print('lemmalog-mcp: snapshot load failed: invalid', file=sys.stderr)
for line in sys.stdin:
    m = json.loads(line)
    if m['method'] == 'initialize':
        result = {'protocolVersion':'2024-11-05', 'capabilities':{'tools':{}},
                  'serverInfo':{'name':'lemmalog','version':'fixture'}}
    else:
        name = m['params']['name']
        args = m['params']['arguments']
        text = 'ok'
        error = False
        if name == 'lemmalog_observe':
            state.append(args['facts'])
            p.write_text(json.dumps(state))
            if args['facts'] == 'fail_after_write':
                error = True
                text = 'rejected'
        elif name == 'lemmalog_retract':
            state = [v for v in state if v != args['facts']]
        elif name == 'lemmalog_save':
            if 'save_failure' in state:
                error = True
                text = 'io: snapshot save failed'
            elif 'empty_saved' in state:
                p.write_text('')
            else:
                p.write_text(json.dumps(state))
        else:
            text = json.dumps(state)
        result = {'content':[{'type':'text','text':text}], 'isError':error}
    print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':result}), flush=True)
""",
        encoding="utf-8",
    )
    return sys.executable, str(script)


def _call(gateway: LemmalogGateway, workspace: Path, operation: str, text: str = "") -> dict:
    return gateway.execute(
        {"operation": operation, "text": text, "source": "test:verified-source"},
        workspace=workspace,
        session_id="server-session-1",
    )


def test_missing_binary_is_visible_without_creating_state(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FS_LEMMALOG_BINARY", str(tmp_path / "missing"))
    monkeypatch.setenv("FS_LEMMALOG_STATE_DIR", str(tmp_path / "state"))
    result = execute_provenance_memory(
        {"operation": "status"}, workspace=tmp_path, session_id="s1"
    )
    assert result["status"] == "unavailable"
    assert result["reason"] == "binary_missing"
    assert not (tmp_path / "state").exists()


def test_subprocess_persists_retract_across_gateway_instances(tmp_path: Path, donor) -> None:
    first = LemmalogGateway(donor, tmp_path / "state")
    assert _call(first, tmp_path, "observe", "alpha")["status"] == "ok"
    second = LemmalogGateway(donor, tmp_path / "state")
    assert "alpha" in _call(second, tmp_path, "query", "x")["text"]
    assert _call(second, tmp_path, "retract", "alpha")["status"] == "ok"
    assert "alpha" not in _call(first, tmp_path, "query", "x")["text"]


@pytest.mark.parametrize("bad", ["fail_after_write", "save_failure", "empty_saved"])
def test_failed_transaction_preserves_previous_snapshot(tmp_path: Path, donor, bad: str) -> None:
    gateway = LemmalogGateway(donor, tmp_path / "state")
    assert _call(gateway, tmp_path, "observe", "alpha")["status"] == "ok"
    before = gateway.snapshot_path(tmp_path).read_bytes()
    assert _call(gateway, tmp_path, "observe", bad)["status"] == "error"
    assert gateway.snapshot_path(tmp_path).read_bytes() == before


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_oversized_stream_is_stopped_and_reaped_without_committing(
    tmp_path: Path, donor, monkeypatch, stream: str
) -> None:
    gateway = LemmalogGateway(donor, tmp_path / "state")
    assert _call(gateway, tmp_path, "observe", "alpha")["status"] == "ok"
    before = gateway.snapshot_path(tmp_path).read_bytes()
    emitter = tmp_path / "emitter.py"
    emitter.write_text(
        "import sys,time\n"
        f"stream = sys.{stream}.buffer\n"
        "for _ in range(160):\n"
        "    stream.write(b'x' * 65536)\n"
        "    stream.flush()\n"
        "time.sleep(5)\n"
    )
    processes = []
    original = subprocess.Popen

    def record_process(*args, **kwargs):
        process = original(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", record_process)
    start = time.monotonic()
    result = _call(
        LemmalogGateway((sys.executable, str(emitter)), tmp_path / "state"),
        tmp_path,
        "observe",
        "beta",
    )
    elapsed = time.monotonic() - start
    assert result["reason"] == "donor_output_too_large"
    assert elapsed < 3
    assert len(json.dumps(result)) < 256
    assert processes and all(p.returncode is not None for p in processes)
    assert gateway.snapshot_path(tmp_path).read_bytes() == before


@pytest.mark.parametrize(
    "bad_record",
    [
        None,
        [],
        {"observed": True},
        {
            "operation": "observe",
            "session_id": "s",
            "source": "claim",
            "observed": False,
            "text_sha256": "f" * 64,
            "episode_ids": [],
            "arbitrary": {"private": "payload"},
        },
    ],
)
def test_malformed_source_records_are_not_echoed(tmp_path: Path, donor, bad_record) -> None:
    gateway = LemmalogGateway(donor, tmp_path / "state")
    assert _call(gateway, tmp_path, "observe", "alpha")["status"] == "ok"
    path = gateway.snapshot_path(tmp_path)
    envelope = json.loads(path.read_text())
    envelope["sources"] = [bad_record]
    path.write_text(json.dumps(envelope))
    before = path.read_bytes()
    result = _call(gateway, tmp_path, "query", "x")
    assert result == {"status": "error", "reason": "invalid_state_envelope"}
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "field,value",
    [
        ("operation", []),
        ("observed", 0),
        ("source", "x" * 2049),
        ("session_id", "x" * 129),
        ("text_sha256", "g" * 64),
        ("episode_ids", ["ep1"] * 257),
        ("episode_ids", [["ep1"]]),
    ],
)
def test_invalid_source_fields_refuse_the_envelope(tmp_path: Path, donor, field, value) -> None:
    gateway = LemmalogGateway(donor, tmp_path / "state")
    assert _call(gateway, tmp_path, "observe", "alpha")["status"] == "ok"
    path = gateway.snapshot_path(tmp_path)
    envelope = json.loads(path.read_text())
    envelope["sources"][0][field] = value
    path.write_text(json.dumps(envelope))
    assert _call(gateway, tmp_path, "query", "x")["reason"] == "invalid_state_envelope"


def test_boolean_envelope_version_is_not_a_valid_version(tmp_path: Path, donor) -> None:
    gateway = LemmalogGateway(donor, tmp_path / "state")
    assert _call(gateway, tmp_path, "observe", "alpha")["status"] == "ok"
    path = gateway.snapshot_path(tmp_path)
    envelope = json.loads(path.read_text())
    envelope["version"] = True
    path.write_text(json.dumps(envelope))
    assert _call(gateway, tmp_path, "query", "x")["reason"] == "invalid_state_envelope"


def test_silent_donor_timeout_is_reaped(tmp_path: Path, monkeypatch) -> None:
    import omnigent.runtime.lemmalog_gateway as module

    monkeypatch.setattr(module, "_DONOR_TIMEOUT_SECONDS", 0.1)
    script = tmp_path / "sleep.py"
    script.write_text("import time; time.sleep(5)")
    gateway = LemmalogGateway((sys.executable, str(script)), tmp_path / "state")
    processes = []
    original = subprocess.Popen

    def record_process(*args, **kwargs):
        process = original(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", record_process)
    assert _call(gateway, tmp_path, "status")["reason"] == "donor_timeout"
    assert processes and all(p.returncode is not None for p in processes)


def test_bad_donor_snapshot_load_never_overwrites_original(tmp_path: Path, donor) -> None:
    gateway = LemmalogGateway(donor, tmp_path / "state")
    assert _call(gateway, tmp_path, "observe", "alpha")["status"] == "ok"
    path = gateway.snapshot_path(tmp_path)
    envelope = json.loads(path.read_text())
    envelope["snapshot"] = "corrupt"
    path.write_text(json.dumps(envelope))
    before = path.read_bytes()
    assert _call(gateway, tmp_path, "observe", "beta")["reason"] == "donor_failed"
    assert path.read_bytes() == before


def test_workspaces_are_isolated_and_sources_are_attributed(tmp_path: Path, donor) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    gateway = LemmalogGateway(donor, tmp_path / "state")
    result = _call(gateway, a, "observe", "alpha")
    assert result["source_records"][-1]["session_id"] == "server-session-1"
    assert result["source_records"][-1]["source"] == "test:verified-source"
    assert result["source_records"][-1]["observed"] is False
    assert "alpha" not in _call(gateway, b, "query", "x")["text"]


def _process_write(command, state_dir, workspace, text):
    return _call(LemmalogGateway(command, state_dir), workspace, "observe", text)


def test_two_processes_cannot_lose_each_others_updates(tmp_path: Path, donor) -> None:
    with ProcessPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(_process_write, donor, tmp_path / "state", tmp_path, text)
            for text in ("alpha", "beta", "gamma", "delta")
        ]
        assert all(f.result(timeout=20)["status"] == "ok" for f in futures)
    result = _call(LemmalogGateway(donor, tmp_path / "state"), tmp_path, "query", "x")
    assert all(text in result["text"] for text in ("alpha", "beta", "gamma", "delta"))


@pytest.mark.parametrize("operation", [[], {}, 42, None])
def test_malformed_operations_fail_closed(tmp_path: Path, donor, operation) -> None:
    result = LemmalogGateway(donor, tmp_path / "state").execute(
        {"operation": operation}, workspace=tmp_path, session_id="s1"
    )
    assert result["reason"] == "invalid_operation"


def test_builtin_requires_framework_workspace() -> None:
    tool = ProvenanceMemoryTool()
    result = json.loads(tool.invoke('{"operation":"status"}', ToolContext("t", "a")))
    assert result["status"] == "unavailable"
    assert result["reason"] == "workspace_or_session_missing"


@pytest.mark.parametrize("arguments", ['{"operation":', "[]", "42"])
def test_builtin_invalid_json_is_a_visible_error(tmp_path: Path, arguments: str) -> None:
    result = json.loads(
        ProvenanceMemoryTool().invoke(
            arguments, ToolContext("t", "a", workspace=tmp_path, conversation_id="s1")
        )
    )
    assert result["status"] == "error"


def test_official_donor_persistence_and_proof(tmp_path: Path) -> None:
    binary = os.environ.get("FS_LEMMALOG_TEST_BINARY")
    if not binary:
        pytest.skip("set FS_LEMMALOG_TEST_BINARY to the verified official donor")
    gateway = LemmalogGateway((binary,), tmp_path / "state")
    assert _call(gateway, tmp_path, "observe", "Alice --works_at--> Acme")["status"] == "ok"
    assert "Acme" in _call(gateway, tmp_path, "query", 'current("Alice", "works_at", X)')["text"]
    proof = _call(gateway, tmp_path, "why", 'current("Alice", "works_at", "Acme")')
    assert "ep1" in proof["text"]
    assert (
        _call(gateway, tmp_path, "install_rules", 'employer(X,Y) :- current(X, "works_at", Y).')[
            "status"
        ]
        == "ok"
    )
    assert "ep1" in _call(gateway, tmp_path, "why", 'employer("Alice", "Acme")')["text"]
    assert _call(gateway, tmp_path, "retract", "Alice --works_at--> Acme")["status"] == "ok"
    restarted = LemmalogGateway((binary,), tmp_path / "state")
    assert (
        "no answers"
        in _call(restarted, tmp_path, "query", 'current("Alice", "works_at", X)')["text"]
    )
