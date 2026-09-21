"""Tests for the SSH environment preflight (:mod:`omnigent.runtime.ssh_preflight`).

The user hit three separate SSH failures by hand — a missing ``ssh-add``, a key
at a path nothing was looking at, and an agent that was installed but not
running — each discovered only when a git-over-SSH command failed mid-task. The
platform knew none of it: ``SSH_AUTH_SOCK`` passthrough is the whole of today's
SSH awareness, and the project preflight checked model routes only.

Every subprocess is injected here. A preflight that shells out during its own
tests is a preflight that will hang a session on a host that behaves unusually.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from omnigent.runtime.ssh_preflight import preflight_ssh


class _Run:
    """A fake subprocess runner answering by argv[0] plus its first argument."""

    def __init__(self, answers: dict[str, tuple[int, str, str]] | None = None) -> None:
        self.answers = answers or {}
        self.calls: list[tuple[tuple[str, ...], float | None]] = []

    def __call__(self, argv: list[str], *, timeout: float | None = None) -> Any:
        self.calls.append((tuple(argv), timeout))
        # The preflight resolves a tool to its absolute path before running it,
        # so match on the bare tool name the answers are keyed by.
        for key, answer in self.answers.items():
            if " ".join(_bare(argv)).startswith(key):
                code, out, err = answer
                return _Completed(code, out, err)
        return _Completed(127, "", "not found")


def _bare(argv: list[str] | tuple[str, ...]) -> list[str]:
    """Reduce a resolved argv to its bare tool name plus arguments."""
    return [Path(argv[0]).stem, *argv[1:]]


class _Completed:
    """Minimal ``CompletedProcess`` stand-in."""

    def __init__(self, returncode: int, stdout: str, stderr: str) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _posix_home(tmp_path: Path, *names: str) -> Path:
    """Build a POSIX-shaped home with an ``.ssh`` directory holding *names*."""
    ssh = tmp_path / ".ssh"
    ssh.mkdir(parents=True, exist_ok=True)
    for name in names:
        (ssh / name).write_text("SECRET KEY MATERIAL", encoding="utf-8")
    return tmp_path


def _bin(tmp_path: Path, *names: str) -> str:
    """Build a PATH directory containing executables *names*; return the PATH."""
    directory = tmp_path / "bin"
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        (directory / name).write_text("", encoding="utf-8")
    return str(directory)


# ── Tool discovery ────────────────────────────────────────────────────────────


def test_a_posix_host_with_everything_in_place_is_ready(tmp_path: Path) -> None:
    home = _posix_home(tmp_path, "id_ed25519", "id_ed25519.pub", "known_hosts", "config")
    env = {"PATH": _bin(tmp_path, "ssh", "ssh-add", "ssh-keygen"), "SSH_AUTH_SOCK": "/tmp/agent"}
    run = _Run({"ssh-add -l": (0, "256 SHA256:abc alice@host (ED25519)\n", "")})

    facts = preflight_ssh(None, run=run, env=env, home=home, windows=False)

    assert facts["status"] == "ready"
    assert facts["installed"] == {"ssh": True, "ssh-add": True, "ssh-keygen": True}
    assert facts["agent_running"] is True
    assert facts["keys_loaded"] == 1
    assert facts["remediation"] == []


def test_a_missing_ssh_add_is_named_rather_than_discovered_mid_task(tmp_path: Path) -> None:
    """The first failure the user hit by hand: ssh is present, ssh-add is not."""
    home = _posix_home(tmp_path, "id_ed25519")
    env = {"PATH": _bin(tmp_path, "ssh"), "SSH_AUTH_SOCK": "/tmp/agent"}

    facts = preflight_ssh(None, run=_Run(), env=env, home=home, windows=False)

    assert facts["installed"] == {"ssh": True, "ssh-add": False, "ssh-keygen": False}
    assert facts["status"] == "degraded"
    assert any("ssh-add" in item for item in facts["remediation"])


def test_no_ssh_client_at_all_is_unavailable(tmp_path: Path) -> None:
    facts = preflight_ssh(
        None, run=_Run(), env={"PATH": _bin(tmp_path)}, home=tmp_path, windows=False
    )

    assert facts["status"] == "unavailable"
    assert facts["installed"]["ssh"] is False
    assert any("OpenSSH" in item for item in facts["remediation"])


def test_windows_finds_openssh_outside_path(tmp_path: Path) -> None:
    """Windows ships OpenSSH in System32 even when it is absent from PATH."""
    system_root = tmp_path / "Windows"
    openssh = system_root / "System32" / "OpenSSH"
    openssh.mkdir(parents=True)
    for name in ("ssh.exe", "ssh-add.exe", "ssh-keygen.exe"):
        (openssh / name).write_text("", encoding="utf-8")
    home = _posix_home(tmp_path, "id_rsa")
    env = {"PATH": _bin(tmp_path), "SystemRoot": str(system_root)}
    run = _Run(
        {
            "sc query ssh-agent": (0, "SERVICE_NAME: ssh-agent\n  STATE : 4  RUNNING\n", ""),
            "ssh-add -l": (0, "256 SHA256:abc alice (ED25519)\n", ""),
        }
    )

    facts = preflight_ssh(None, run=run, env=env, home=home, windows=True)

    assert facts["installed"] == {"ssh": True, "ssh-add": True, "ssh-keygen": True}
    assert facts["agent_service"] == "running"
    assert facts["agent_running"] is True


def test_windows_reports_a_stopped_agent_service_as_the_fix(tmp_path: Path) -> None:
    """The third failure: the agent exists as a service and is simply not started."""
    home = _posix_home(tmp_path, "id_ed25519")
    env = {"PATH": _bin(tmp_path, "ssh.exe", "ssh-add.exe", "ssh-keygen.exe")}
    run = _Run(
        {
            "sc query ssh-agent": (0, "SERVICE_NAME: ssh-agent\n  STATE : 1  STOPPED\n", ""),
            "ssh-add -l": (2, "", "Error connecting to agent"),
        }
    )

    facts = preflight_ssh(None, run=run, env=env, home=home, windows=True)

    assert facts["agent_service"] == "stopped"
    assert facts["agent_running"] is False
    assert facts["keys_loaded"] == 0
    assert any("ssh-agent" in item for item in facts["remediation"])
    assert facts["status"] == "degraded"


# ── Keys ──────────────────────────────────────────────────────────────────────


def test_key_files_are_named_and_never_read(tmp_path: Path) -> None:
    home = _posix_home(
        tmp_path,
        "id_ed25519",
        "id_ed25519.pub",
        "deploy_key",
        "known_hosts",
        "known_hosts.old",
        "config",
        "authorized_keys",
    )
    env = {"PATH": _bin(tmp_path, "ssh", "ssh-add"), "SSH_AUTH_SOCK": "/tmp/agent"}

    facts = preflight_ssh(None, run=_Run({"ssh-add -l": (1, "", "")}), env=env, home=home)

    assert facts["key_files"] == ["deploy_key", "id_ed25519"]
    assert "SECRET" not in repr(facts)


def test_a_missing_ssh_directory_is_reported_not_crashed(tmp_path: Path) -> None:
    env = {"PATH": _bin(tmp_path, "ssh", "ssh-add")}

    facts = preflight_ssh(None, run=_Run(), env=env, home=tmp_path / "nowhere", windows=False)

    assert facts["key_files"] == []
    assert any("~/.ssh" in item for item in facts["remediation"])


def test_an_agent_holding_no_keys_is_distinguished_from_no_agent(tmp_path: Path) -> None:
    """``ssh-add -l`` says 1 for "agent, no identities" and 2 for "no agent"."""
    home = _posix_home(tmp_path, "id_ed25519")
    env = {"PATH": _bin(tmp_path, "ssh", "ssh-add"), "SSH_AUTH_SOCK": "/tmp/agent"}

    empty = preflight_ssh(None, run=_Run({"ssh-add -l": (1, "", "")}), env=env, home=home)
    absent = preflight_ssh(None, run=_Run({"ssh-add -l": (2, "", "")}), env=env, home=home)

    assert empty["agent_running"] is True and empty["keys_loaded"] == 0
    assert absent["agent_running"] is False and absent["keys_loaded"] == 0
    assert any("ssh-add ~/.ssh/id_ed25519" in item for item in empty["remediation"])


def test_a_runner_that_cannot_launch_the_tool_is_not_a_loaded_agent(tmp_path: Path) -> None:
    class _Broken(_Run):
        def __call__(self, argv: list[str], *, timeout: float | None = None) -> Any:
            raise OSError("no such executable")

    home = _posix_home(tmp_path, "id_ed25519")
    env = {"PATH": _bin(tmp_path, "ssh", "ssh-add"), "SSH_AUTH_SOCK": "/tmp/agent"}

    facts = preflight_ssh(None, run=_Broken(), env=env, home=home, windows=False)

    assert facts["agent_running"] is False
    assert facts["keys_loaded"] is None


# ── WSL bridge ────────────────────────────────────────────────────────────────


def test_the_wsl_bridge_is_reported_when_its_relay_is_present(tmp_path: Path) -> None:
    home = _posix_home(tmp_path, "id_ed25519")
    env = {
        "PATH": _bin(tmp_path, "ssh.exe", "ssh-add.exe", "wsl.exe", "npiperelay.exe"),
        "SSH_AUTH_SOCK": "/tmp/agent",
    }
    run = _Run(
        {
            "wsl": (0, "/usr/bin/ssh\n", ""),
            "ssh-add -l": (0, "256 SHA256:a x (ED25519)\n", ""),
            "sc query ssh-agent": (0, "STATE : 4  RUNNING", ""),
        }
    )

    facts = preflight_ssh(None, run=run, env=env, home=home, windows=True)

    assert facts["wsl_bridge"]["wsl_available"] is True
    assert facts["wsl_bridge"]["ssh_in_wsl"] is True
    assert facts["wsl_bridge"]["relays"] == ["npiperelay.exe"]


def test_wsl_is_not_claimed_on_a_posix_host(tmp_path: Path) -> None:
    home = _posix_home(tmp_path, "id_ed25519")
    env = {"PATH": _bin(tmp_path, "ssh", "ssh-add"), "SSH_AUTH_SOCK": "/tmp/agent"}

    facts = preflight_ssh(
        None, run=_Run({"ssh-add -l": (1, "", "")}), env=env, home=home, windows=False
    )

    assert facts["wsl_bridge"] == {"wsl_available": False, "ssh_in_wsl": None, "relays": []}


def test_a_windows_host_without_wsl_says_so(tmp_path: Path) -> None:
    home = _posix_home(tmp_path, "id_ed25519")
    env = {"PATH": _bin(tmp_path, "ssh.exe", "ssh-add.exe"), "SSH_AUTH_SOCK": "/tmp/a"}

    facts = preflight_ssh(
        None, run=_Run({"ssh-add -l": (1, "", "")}), env=env, home=home, windows=True
    )

    assert facts["wsl_bridge"]["wsl_available"] is False
    assert facts["wsl_bridge"]["ssh_in_wsl"] is None


# ── Hosts ─────────────────────────────────────────────────────────────────────


def test_each_requested_host_is_probed_in_batch_mode(tmp_path: Path) -> None:
    home = _posix_home(tmp_path, "id_ed25519")
    env = {"PATH": _bin(tmp_path, "ssh", "ssh-add"), "SSH_AUTH_SOCK": "/tmp/agent"}
    run = _Run(
        {
            "ssh-add -l": (0, "256 SHA256:a x (ED25519)\n", ""),
            "ssh -o BatchMode=yes -o ConnectTimeout=5 git@github.com": (
                1,
                "",
                "Hi alice! You've successfully authenticated.\n",
            ),
            "ssh -o BatchMode=yes -o ConnectTimeout=5 deploy@box": (
                255,
                "",
                "Permission denied (publickey).\n",
            ),
        }
    )

    facts = preflight_ssh(
        ["git@github.com", "deploy@box"], run=run, env=env, home=home, windows=False
    )

    assert facts["hosts"]["git@github.com"]["reachable"] is True
    assert facts["hosts"]["deploy@box"]["reachable"] is False
    assert "Permission denied" in facts["hosts"]["deploy@box"]["detail"]
    probes = [tuple(_bare(call)) for call, _ in run.calls if "BatchMode=yes" in call]
    assert ("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "git@github.com", "help") in (
        probes
    )
    assert facts["status"] == "degraded"
    assert any("deploy@box" in item for item in facts["remediation"])


def test_a_host_probe_detail_is_bounded_and_stripped_of_secrets(tmp_path: Path) -> None:
    home = _posix_home(tmp_path, "id_ed25519")
    env = {"PATH": _bin(tmp_path, "ssh", "ssh-add"), "SSH_AUTH_SOCK": "/tmp/agent"}
    noisy = (
        "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAsecret\n"
        "Enter passphrase for key 'hunter2':\n" + "x" * 5000 + "\nfinal line\n"
    )
    run = _Run(
        {
            "ssh-add -l": (0, "256 SHA256:a x (ED25519)\n", ""),
            "ssh -o BatchMode=yes": (255, "", noisy),
        }
    )

    facts = preflight_ssh(["box"], run=run, env=env, home=home, windows=False)

    detail = facts["hosts"]["box"]["detail"]
    assert len(detail) <= 400
    assert "PRIVATE KEY" not in detail
    assert "passphrase" not in detail
    assert "AAAAsecret" not in detail


def test_an_unreachable_probe_that_times_out_is_a_fact_not_a_crash(tmp_path: Path) -> None:
    import subprocess

    class _Timeout(_Run):
        def __call__(self, argv: list[str], *, timeout: float | None = None) -> Any:
            if "BatchMode=yes" in argv:
                raise subprocess.TimeoutExpired(argv, timeout or 5)
            return super().__call__(argv, timeout=timeout)

    home = _posix_home(tmp_path, "id_ed25519")
    env = {"PATH": _bin(tmp_path, "ssh", "ssh-add"), "SSH_AUTH_SOCK": "/tmp/agent"}
    run = _Timeout({"ssh-add -l": (0, "256 SHA256:a x (ED25519)\n", "")})

    facts = preflight_ssh(["slow.example"], run=run, env=env, home=home, windows=False)

    assert facts["hosts"]["slow.example"]["reachable"] is False
    assert "timed out" in facts["hosts"]["slow.example"]["detail"]


def test_hosts_are_validated_before_becoming_a_command_line(tmp_path: Path) -> None:
    env = {"PATH": _bin(tmp_path, "ssh", "ssh-add")}
    for bad in (["-oProxyCommand=rm -rf /tmp"], ["a b"], [""], ["x" * 300], [7]):
        with pytest.raises(ValueError, match="host"):
            preflight_ssh(bad, run=_Run(), env=env, home=tmp_path, windows=False)  # type: ignore[arg-type]


def test_no_hosts_requested_means_no_probes(tmp_path: Path) -> None:
    home = _posix_home(tmp_path, "id_ed25519")
    env = {"PATH": _bin(tmp_path, "ssh", "ssh-add"), "SSH_AUTH_SOCK": "/tmp/agent"}
    run = _Run({"ssh-add -l": (0, "256 SHA256:a x (ED25519)\n", "")})

    facts = preflight_ssh([], run=run, env=env, home=home, windows=False)

    assert facts["hosts"] == {}
    assert not [call for call, _ in run.calls if "BatchMode=yes" in call]


# ── Shape ─────────────────────────────────────────────────────────────────────


def test_the_facts_carry_provenance_in_the_route_preflight_shape(tmp_path: Path) -> None:
    """Same shape family as preflight_routes: host-local discovery, never proof."""
    home = _posix_home(tmp_path, "id_ed25519")
    env = {"PATH": _bin(tmp_path, "ssh", "ssh-add"), "SSH_AUTH_SOCK": "/tmp/agent"}

    facts = preflight_ssh(None, run=_Run({"ssh-add -l": (1, "", "")}), env=env, home=home)

    assert set(facts) == {
        "status",
        "installed",
        "agent_running",
        "agent_service",
        "agent_socket",
        "keys_loaded",
        "key_files",
        "wsl_bridge",
        "hosts",
        "provenance",
        "remediation",
    }
    assert "Host-local discovery" in facts["provenance"]
    assert facts["agent_socket"] is True


def test_every_subprocess_call_carries_a_timeout(tmp_path: Path) -> None:
    """The default runner must never be able to park a session forever."""
    home = _posix_home(tmp_path, "id_ed25519")
    env = {"PATH": _bin(tmp_path, "ssh", "ssh-add", "wsl.exe"), "SSH_AUTH_SOCK": "/tmp/a"}
    run = _Run({"ssh-add -l": (0, "256 SHA256:a x (ED25519)\n", "")})

    preflight_ssh(["box"], run=run, env=env, home=home, windows=True)

    assert run.calls
    assert all(timeout is not None and timeout > 0 for _, timeout in run.calls)
