"""Behavioral tests for the bundled desktop backend identity handshake."""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

_SCRIPT = Path(__file__).parents[2] / "scripts" / "desktop_backend_entry.py"
_SPEC = importlib.util.spec_from_file_location("desktop_backend_entry", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
desktop_backend_entry = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(desktop_backend_entry)


def _proof(token: str, role: str, challenge: str) -> str:
    return hmac.new(
        bytes.fromhex(token),
        f"{role}:{challenge}".encode(),
        hashlib.sha256,
    ).hexdigest()


def test_consume_launch_token_unlinks_file_and_removes_cli_args(
    tmp_path: Path, monkeypatch
) -> None:
    token = "ab" * 32
    token_file = tmp_path / "launch.token"
    token_file.write_text(token, encoding="ascii")
    monkeypatch.setattr(
        sys,
        "argv",
        ["backend", "--familiar-launch-token-file", str(token_file), "server"],
    )

    assert desktop_backend_entry._consume_launch_token() == token
    assert not token_file.exists()
    assert sys.argv == ["backend", "server"]


def test_consume_launch_token_rejects_non_hex_token(tmp_path: Path, monkeypatch) -> None:
    """A malformed-but-right-length token must be rejected, not deferred.

    The runner dispatch path never calls ``bytes.fromhex()`` downstream
    (unlike the main-backend path's identity-proof HMAC, which would
    eventually raise on a bad token) — so without an explicit check here,
    a non-hex 64-character token would sail straight through the runner
    gate and dispatch.
    """
    token_file = tmp_path / "launch.token"
    token_file.write_text("z" * 64, encoding="ascii")
    monkeypatch.setattr(
        sys,
        "argv",
        ["backend", "--familiar-launch-token-file", str(token_file), "server"],
    )

    with pytest.raises(RuntimeError, match="Invalid Familiar Studio launch token"):
        desktop_backend_entry._consume_launch_token()
    assert not token_file.exists(), "the bad token file must still be unlinked"


def test_consume_launch_token_accepts_correctly_bound_token(tmp_path: Path, monkeypatch) -> None:
    """A ``"<token>:<pid>"`` file whose PID matches the real parent is valid.

    ``omnigent.cli._write_runner_launch_token_file`` writes this shape for
    a runner spawn; the consumer must accept it and return the bare token.
    """
    token = "ab" * 32
    token_file = tmp_path / "launch.token"
    token_file.write_text(f"{token}:4242", encoding="ascii")
    monkeypatch.setattr(
        sys,
        "argv",
        ["backend", "--familiar-launch-token-file", str(token_file), "--familiar-runner-entry"],
    )
    monkeypatch.setattr(desktop_backend_entry.os, "getppid", lambda: 4242)

    assert desktop_backend_entry._consume_launch_token() == token
    assert not token_file.exists()


def test_consume_launch_token_rejects_pid_mismatch_for_bound_token(
    tmp_path: Path, monkeypatch
) -> None:
    """A ``"<token>:<pid>"`` file whose PID does NOT match the real parent
    must be rejected — this is exactly the replay case a token file left
    over from a crashed prior spawn (that spawn's parent PID, now dead)
    would hit if fed to a new, unrelated spawn.
    """
    token_file = tmp_path / "launch.token"
    token_file.write_text(f"{'ab' * 32}:1111", encoding="ascii")
    monkeypatch.setattr(
        sys,
        "argv",
        ["backend", "--familiar-launch-token-file", str(token_file), "--familiar-runner-entry"],
    )
    monkeypatch.setattr(desktop_backend_entry.os, "getppid", lambda: 2222)

    with pytest.raises(RuntimeError, match="Invalid Familiar Studio launch token"):
        desktop_backend_entry._consume_launch_token()
    assert not token_file.exists()


def test_consume_launch_token_rejects_non_numeric_pid_suffix(tmp_path: Path, monkeypatch) -> None:
    """A ``"<token>:<garbage>"`` file must be rejected, not raise an
    unhandled ``ValueError`` out of ``int()``."""
    token_file = tmp_path / "launch.token"
    token_file.write_text(f"{'ab' * 32}:not-a-pid", encoding="ascii")
    monkeypatch.setattr(
        sys,
        "argv",
        ["backend", "--familiar-launch-token-file", str(token_file), "--familiar-runner-entry"],
    )

    with pytest.raises(RuntimeError, match="Invalid Familiar Studio launch token"):
        desktop_backend_entry._consume_launch_token()
    assert not token_file.exists()


def test_consume_launch_token_rejects_bare_token_on_runner_dispatch_path(
    tmp_path: Path, monkeypatch
) -> None:
    """Regression test for PR #29 review round 3 finding 2: a bare (no
    ``:pid`` suffix) 64-hex token must be REJECTED on the runner dispatch
    path, not silently accepted. Before this fix, the PID check only ran
    "if a colon happened to be present" — a bare token simply had nothing
    to check and sailed through the gate unconditionally regardless of
    ``--familiar-runner-entry``, defeating the round-1 replay-binding fix
    entirely (the reviewer's probe: ``bare_runner_accepted=True``).
    """
    token = "ab" * 32
    token_file = tmp_path / "launch.token"
    token_file.write_text(token, encoding="ascii")
    monkeypatch.setattr(
        sys,
        "argv",
        ["backend", "--familiar-launch-token-file", str(token_file), "--familiar-runner-entry"],
    )

    with pytest.raises(RuntimeError, match="Invalid Familiar Studio launch token"):
        desktop_backend_entry._consume_launch_token()
    assert not token_file.exists()


def test_consume_launch_token_rejects_bound_token_on_main_backend_dispatch_path(
    tmp_path: Path, monkeypatch
) -> None:
    """The inverse of the above: a ``:pid``-bound token must be rejected
    on the MAIN-backend dispatch path (no ``--familiar-runner-entry``),
    so the two formats stay mutually exclusive and unambiguous rather
    than one being a lenient superset of the other.
    """
    token_file = tmp_path / "launch.token"
    token_file.write_text(f"{'ab' * 32}:{os.getpid()}", encoding="ascii")
    monkeypatch.setattr(
        sys,
        "argv",
        ["backend", "--familiar-launch-token-file", str(token_file), "server"],
    )

    with pytest.raises(RuntimeError, match="Invalid Familiar Studio launch token"):
        desktop_backend_entry._consume_launch_token()
    assert not token_file.exists()


def test_consume_launch_token_rejects_token_with_embedded_whitespace(
    tmp_path: Path, monkeypatch
) -> None:
    """Regression test for PR #29 review round 3 finding 3:
    ``bytes.fromhex()`` alone silently skips internal ASCII whitespace
    between byte pairs — a documented stdlib behavior — so a 64-character
    string with 62 real hex digits and 2 embedded (INTERNAL, not
    leading/trailing — ``_consume_launch_token``'s own ``.strip()`` on the
    raw file content already harmlessly removes those) spaces previously
    passed the bare ``len(token) == 64`` check yet decoded to only 31
    bytes (the reviewer's probe:
    ``whitespace_token_accepted=True decoded_bytes=31``). A strict
    ``[0-9a-fA-F]{64}`` match must reject it outright.
    """
    token_with_whitespace = "ab" * 15 + "  " + "ab" * 16
    assert len(token_with_whitespace) == 64
    assert token_with_whitespace.strip() == token_with_whitespace, (
        "sanity: the whitespace here must be internal, not trimmed by .strip()"
    )
    assert len(bytes.fromhex(token_with_whitespace)) == 31, (
        "sanity: this is the exact shape bytes.fromhex() alone would accept"
    )
    token_file = tmp_path / "launch.token"
    token_file.write_text(token_with_whitespace, encoding="ascii")
    monkeypatch.setattr(
        sys,
        "argv",
        ["backend", "--familiar-launch-token-file", str(token_file), "server"],
    )

    with pytest.raises(RuntimeError, match="Invalid Familiar Studio launch token"):
        desktop_backend_entry._consume_launch_token()
    assert not token_file.exists()


def test_main_unlinks_token_before_importing_server_stack(tmp_path: Path) -> None:
    token_file = tmp_path / "launch.token"
    token_file.write_text("ab" * 32, encoding="ascii")
    stubs = tmp_path / "stubs"
    (stubs / "fastapi").mkdir(parents=True)
    (stubs / "omnigent" / "server").mkdir(parents=True)
    (stubs / "fastapi" / "__init__.py").write_text("", encoding="utf8")
    (stubs / "fastapi" / "responses.py").write_text(
        """\
import os
from pathlib import Path
assert not Path(os.environ["EXPECTED_TOKEN_FILE"]).exists(), "token survived until FastAPI import"
class Response:
    def __init__(self, *args, **kwargs):
        pass
""",
        encoding="utf8",
    )
    (stubs / "omnigent" / "__init__.py").write_text("", encoding="utf8")
    (stubs / "omnigent" / "server" / "__init__.py").write_text("", encoding="utf8")
    (stubs / "omnigent" / "server" / "app.py").write_text(
        "def create_app(*args, **kwargs):\n"
        "    raise AssertionError('not started in import-order test')\n",
        encoding="utf8",
    )
    (stubs / "omnigent" / "cli.py").write_text("def cli():\n    pass\n", encoding="utf8")
    env = {
        **os.environ,
        "EXPECTED_TOKEN_FILE": str(token_file),
        "PYTHONPATH": str(stubs),
    }

    result = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "--familiar-launch-token-file",
            str(token_file),
            "server",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert not token_file.exists()


def test_enable_desktop_self_host_appends_flag_when_server_subcommand_present(
    monkeypatch,
) -> None:
    """``_enable_desktop_self_host`` injects ``--desktop-self-host`` into
    ``sys.argv`` — a CLI flag, not an env var, so it can only reach
    ``server`` when THIS entry point explicitly puts it on the command
    line (never via ambient environment leakage into an ordinary
    production daemon; see ``omnigent/server/desktop_self_host.py``).
    """
    monkeypatch.setattr(
        sys,
        "argv",
        ["backend", "server", "--host", "127.0.0.1", "--port", "16767"],
    )

    desktop_backend_entry._enable_desktop_self_host()

    assert sys.argv == [
        "backend",
        "server",
        "--host",
        "127.0.0.1",
        "--port",
        "16767",
        "--desktop-self-host",
    ]


def test_enable_desktop_self_host_noop_without_server_subcommand(monkeypatch) -> None:
    """No ``server`` token in ``argv`` — e.g. a future subcommand — is a
    no-op: it must never append a flag that subcommand doesn't define."""
    monkeypatch.setattr(sys, "argv", ["backend", "--version"])

    desktop_backend_entry._enable_desktop_self_host()

    assert sys.argv == ["backend", "--version"]


def test_main_passes_desktop_self_host_flag_to_the_server_command(tmp_path: Path) -> None:
    """End-to-end: running the entry point's ``__main__`` block hands
    ``cli()`` a ``sys.argv`` carrying ``--desktop-self-host`` — the
    regression this test guards. Without it, a fresh packaged install's
    isolated DB never gets a host connected and the web UI's host picker
    is permanently empty.
    """
    token_file = tmp_path / "launch.token"
    token_file.write_text("ab" * 32, encoding="ascii")
    marker_file = tmp_path / "seen_argv.txt"
    stubs = tmp_path / "stubs"
    (stubs / "fastapi").mkdir(parents=True)
    (stubs / "omnigent" / "server").mkdir(parents=True)
    (stubs / "fastapi" / "__init__.py").write_text("", encoding="utf8")
    (stubs / "fastapi" / "responses.py").write_text(
        "class Response:\n    def __init__(self, *args, **kwargs):\n        pass\n",
        encoding="utf8",
    )
    (stubs / "omnigent" / "__init__.py").write_text("", encoding="utf8")
    (stubs / "omnigent" / "server" / "__init__.py").write_text("", encoding="utf8")
    (stubs / "omnigent" / "server" / "app.py").write_text(
        "def create_app(*args, **kwargs):\n    raise AssertionError('not started in this test')\n",
        encoding="utf8",
    )
    (stubs / "omnigent" / "cli.py").write_text(
        "import os\n"
        "import sys\n"
        "from pathlib import Path\n"
        "def cli():\n"
        "    Path(os.environ['MARKER_FILE']).write_text(\n"
        "        ' '.join(sys.argv[1:]), encoding='ascii'\n"
        "    )\n",
        encoding="utf8",
    )
    env = {**os.environ, "PYTHONPATH": str(stubs), "MARKER_FILE": str(marker_file)}

    result = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "--familiar-launch-token-file",
            str(token_file),
            "server",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert marker_file.read_text(encoding="ascii") == "server --desktop-self-host"


def test_main_dispatches_runner_entry_flag_to_runner_module_bypassing_cli(
    tmp_path: Path,
) -> None:
    """End-to-end regression test for the packaged-runner launch-token bug.

    ``omnigent.cli._start_cli_runner_process`` spawns runner subprocesses
    through this SAME entry point when packaged (see
    ``IS_PACKAGED_DESKTOP_BACKEND`` in ``omnigent/_platform.py``), using
    ``--familiar-runner-entry`` to reach ``omnigent.runner._entry.main()``
    directly instead of click's ``cli()``. Guards two things: the token
    gate still applies (this invocation would fail identically to the
    reported bug without a valid ``--familiar-launch-token-file``), and
    dispatch reaches the runner module rather than ``cli()`` — a stub
    ``cli()`` that raises proves it is never called on this path.
    """
    token_file = tmp_path / "launch.token"
    # This test process is the real OS parent of the subprocess spawned
    # below, so the runner-dispatch path's mandatory PID binding (see
    # test_consume_launch_token_rejects_bare_token_on_runner_dispatch_path)
    # requires this exact "<token>:<pid>" shape, not a bare token.
    token_file.write_text(f"{'ab' * 32}:{os.getpid()}", encoding="ascii")
    marker_file = tmp_path / "seen_runner_main.txt"
    stubs = tmp_path / "stubs"
    (stubs / "fastapi").mkdir(parents=True)
    (stubs / "omnigent" / "server").mkdir(parents=True)
    (stubs / "omnigent" / "runner").mkdir(parents=True)
    (stubs / "fastapi" / "__init__.py").write_text("", encoding="utf8")
    (stubs / "fastapi" / "responses.py").write_text(
        "class Response:\n    def __init__(self, *args, **kwargs):\n        pass\n",
        encoding="utf8",
    )
    (stubs / "omnigent" / "__init__.py").write_text("", encoding="utf8")
    (stubs / "omnigent" / "server" / "__init__.py").write_text("", encoding="utf8")
    (stubs / "omnigent" / "server" / "app.py").write_text(
        "def create_app(*args, **kwargs):\n    raise AssertionError('not started in this test')\n",
        encoding="utf8",
    )
    (stubs / "omnigent" / "cli.py").write_text(
        "def cli():\n"
        "    raise AssertionError(\n"
        "        'cli() must not run for --familiar-runner-entry dispatch'\n"
        "    )\n",
        encoding="utf8",
    )
    (stubs / "omnigent" / "runner" / "__init__.py").write_text("", encoding="utf8")
    (stubs / "omnigent" / "runner" / "_entry.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "def main():\n"
        "    Path(os.environ['MARKER_FILE']).write_text(\n"
        "        'runner-entry-main-called', encoding='ascii'\n"
        "    )\n",
        encoding="utf8",
    )
    env = {**os.environ, "PYTHONPATH": str(stubs), "MARKER_FILE": str(marker_file)}

    result = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "--familiar-launch-token-file",
            str(token_file),
            "--familiar-runner-entry",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert not token_file.exists()
    assert marker_file.read_text(encoding="ascii") == "runner-entry-main-called"


def test_identity_requires_client_proof_and_never_returns_token(monkeypatch) -> None:
    token = "cd" * 32
    challenge = "ef" * 32
    monkeypatch.setattr(
        desktop_backend_entry.server_app, "create_app", lambda **_kwargs: FastAPI()
    )
    desktop_backend_entry._install_desktop_identity(token)
    app = desktop_backend_entry.server_app.create_app()

    with TestClient(app) as client:
        denied = client.get("/__familiar_studio/identity")
        assert denied.status_code == 403
        assert denied.content == b""
        assert token not in denied.text

        accepted = client.get(
            "/__familiar_studio/identity",
            headers={
                "x-familiar-studio-challenge": challenge,
                "x-familiar-studio-proof": _proof(token, "client", challenge),
            },
        )
        assert accepted.status_code == 204
        assert accepted.content == b""
        assert token not in accepted.text
        assert accepted.headers["x-familiar-studio-proof"] == _proof(token, "server", challenge)
