"""Host-local SSH readiness evidence, in the same shape family as route preflight.

What went wrong
---------------

Three SSH failures were found by hand, one at a time, each only after a
git-over-SSH command had already failed mid-task: ``ssh-add`` was not installed,
a key sat at a path nothing was looking at, and the agent was installed but not
running. None of that was visible to the platform. The whole of today's SSH
awareness is one environment variable passed through to child processes
(``SSH_AUTH_SOCK``, in :mod:`omnigent.host.connect` and
:mod:`omnigent.inner.agent_env`), and :func:`~omnigent.runtime.project_preflight
.preflight_routes` checks model routes and nothing else.

This answers the same question for SSH that ``preflight_routes`` answers for
models — *what is actually true on this host, right now* — and returns it in the
same shape family, with the same honesty about what the answer is worth: these
are host-local discovery facts, never a proof that a push will succeed. A host
probe that authenticates tells you the key works for that host at this instant;
it does not tell you the remote will accept the write.

Design constraints
------------------

**Every subprocess is injectable.** ``run`` takes the argv list and a timeout
and returns something with ``returncode`` / ``stdout`` / ``stderr``; the default
is :func:`subprocess.run` with a mandatory timeout, because a preflight that can
block forever is worse than no preflight — it parks the session it was meant to
protect. Any launch failure (``OSError``, a timeout) is recorded as a fact, not
raised.

**Names, never contents.** Key files are reported by filename only. Nothing in
this module reads a key, and the bounded stderr tail from a host probe is
stripped of key material and passphrase prompts before it is returned.

**Missing is a fact.** An absent ``~/.ssh``, an agent that is not running, a
tool that is not installed — each is reported with the remediation that fixes
it, so the answer is actionable instead of merely negative.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

#: The OpenSSH tools this preflight looks for. ``ssh`` alone is not enough: the
#: reported failure was a present ``ssh`` with no ``ssh-add`` beside it, which
#: makes the agent unusable while everything still looks installed.
SSH_TOOLS: tuple[str, ...] = ("ssh", "ssh-add", "ssh-keygen")

#: Windows ships OpenSSH as an optional feature installed here, and it is
#: routinely absent from a non-interactive process's ``PATH``. Looking only at
#: ``PATH`` reports "not installed" on a host where it plainly is.
_WINDOWS_OPENSSH = ("System32", "OpenSSH")

#: Files in ``~/.ssh`` that are configuration or state rather than a key. A
#: public half is excluded too: it is not what an agent loads, and listing both
#: halves doubles the noise without adding a fact.
_NOT_A_KEY = frozenset(
    {"config", "known_hosts", "known_hosts.old", "authorized_keys", "environment"}
)

#: Helpers that bridge a Windows ssh-agent into WSL. Their presence is a hint
#: about how this host is *meant* to be wired, which is the part a human
#: otherwise has to remember.
_WSL_RELAYS: tuple[str, ...] = ("npiperelay.exe", "wsl2-ssh-agent.exe", "wsl-ssh-agent.exe")

#: Per-call ceiling. Every probe is bounded; the host probe gets the longer one
#: because it opens a TCP connection, and its own ``ConnectTimeout`` is set to
#: 5s so the remote side cannot outlast us either.
_TOOL_TIMEOUT = 10.0
_HOST_TIMEOUT = 15.0
_HOST_CONNECT_TIMEOUT = 5

#: How much probe stderr survives into the facts. Enough for the one line that
#: names the cause, far too little to smuggle a key through.
_DETAIL_LIMIT = 400

#: A host argument that could be read as an option would let a caller inject
#: ``ssh`` flags (``-oProxyCommand=…`` runs a command). Hosts are
#: ``[user@]hostname[:port]`` shaped and nothing else.
_HOST = re.compile(r"^[A-Za-z0-9._~@-]{1,255}$")

#: Lines that could carry key material or a secret prompt, dropped from any
#: detail this module returns.
_SECRET_LINE = re.compile(
    r"(BEGIN [A-Z ]*PRIVATE KEY|END [A-Z ]*PRIVATE KEY|passphrase|password|"
    r"secret|token|Enter PIN)",
    re.IGNORECASE,
)

#: stderr that proves authentication worked even though the command "failed" —
#: GitHub and friends refuse the shell but greet you by name first.
_AUTHENTICATED = re.compile(
    r"(successfully authenticated|does not provide shell access|"
    r"You've successfully|Welcome to GitLab)",
    re.IGNORECASE,
)

Runner = Callable[..., Any]


def _default_run(argv: list[str], *, timeout: float | None = None) -> Any:
    """
    Run *argv* with a mandatory timeout, capturing text output.

    :param argv: The command to run.
    :param timeout: Seconds before the child is killed. Never ``None`` in
        practice — every caller in this module passes one.
    :returns: The :class:`subprocess.CompletedProcess`.
    """
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=timeout or _TOOL_TIMEOUT,
        check=False,
    )


def _invoke(run: Runner, argv: list[str], *, timeout: float) -> Any | None:
    """
    Call *run*, turning any launch failure into ``None``.

    A preflight reports what it found. A runner that cannot start the tool, a
    child that outlasts its timeout and a host whose ``ssh`` binary is broken
    are all "could not determine", which is a different answer from "determined
    that it is absent" — and neither is an exception the caller should handle.

    :param run: The injected subprocess-like runner.
    :param argv: Command to run.
    :param timeout: Seconds to allow.
    :returns: The completed process, or ``None`` when it could not run.
    """
    try:
        return run(argv, timeout=timeout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _search_dirs(env: Mapping[str, str], *, windows: bool) -> list[Path]:
    """
    Directories to look for the OpenSSH tools in, in order.

    :param env: The environment whose ``PATH`` (and, on Windows, ``SystemRoot``)
        to read.
    :param windows: Whether this host uses Windows executable layout.
    :returns: Existing candidate directories.
    """
    raw = env.get("PATH") or ""
    dirs = [Path(part) for part in raw.split(os.pathsep) if part.strip()]
    if windows:
        system_root = env.get("SystemRoot") or env.get("SYSTEMROOT")
        if system_root:
            dirs.append(Path(system_root).joinpath(*_WINDOWS_OPENSSH))
    return dirs


def _find(name: str, dirs: list[Path], *, windows: bool) -> str | None:
    """
    Locate an executable by name across *dirs*.

    :param name: Bare tool name, e.g. ``"ssh-add"``.
    :param dirs: Candidate directories, in order.
    :param windows: Whether to also try the ``.exe`` spelling.
    :returns: The absolute path as a string, or ``None``.
    """
    candidates = [name, f"{name}.exe"] if windows else [name]
    for directory in dirs:
        for candidate in candidates:
            try:
                path = directory / candidate
                if path.is_file():
                    return str(path)
            except OSError:
                continue
    return None


def _key_files(home: Path) -> list[str]:
    """
    Name the private keys present under ``~/.ssh``.

    Names only — this module never opens a key file. Configuration and state
    files are excluded, as is each public half: an agent loads the private key,
    so listing the ``.pub`` beside it doubles the output and answers nothing.

    :param home: The user's home directory.
    :returns: Sorted key filenames, empty when there is no ``~/.ssh``.
    """
    try:
        entries = sorted(path for path in (home / ".ssh").iterdir() if path.is_file())
    except OSError:
        return []
    return [
        path.name
        for path in entries
        if path.name not in _NOT_A_KEY and not path.name.endswith(".pub")
    ]


def _agent_service_state(run: Runner, *, windows: bool) -> str | None:
    """
    Read the Windows ``ssh-agent`` service state.

    :param run: The injected subprocess-like runner.
    :param windows: Whether this host has Windows services at all.
    :returns: ``"running"``, ``"stopped"``, or ``None`` when undeterminable
        (not Windows, ``sc`` unavailable, unrecognized output).
    """
    if not windows:
        return None
    completed = _invoke(run, ["sc", "query", "ssh-agent"], timeout=_TOOL_TIMEOUT)
    if completed is None or completed.returncode != 0:
        return None
    text = (completed.stdout or "").upper()
    if "RUNNING" in text:
        return "running"
    if "STOPPED" in text or "STOP_PENDING" in text:
        return "stopped"
    return None


def _agent_keys(run: Runner, ssh_add: str | None) -> tuple[bool | None, int | None]:
    """
    Ask the agent what it holds, by ``ssh-add -l``'s documented exit codes.

    ``0`` means an agent answered and listed identities, ``1`` means an agent
    answered and holds none, ``2`` means no agent could be reached. Collapsing
    1 and 2 into "no keys" is exactly the confusion that made the original
    diagnosis take three attempts, so they stay distinct here.

    :param run: The injected subprocess-like runner.
    :param ssh_add: Resolved path to ``ssh-add``, or ``None`` when absent.
    :returns: ``(agent_reachable, loaded_key_count)``; either is ``None`` when
        it could not be determined.
    """
    if ssh_add is None:
        return None, None
    completed = _invoke(run, [ssh_add, "-l"], timeout=_TOOL_TIMEOUT)
    if completed is None:
        return None, None
    if completed.returncode == 0:
        lines = [line for line in (completed.stdout or "").splitlines() if line.strip()]
        return True, len(lines)
    if completed.returncode == 1:
        return True, 0
    return False, 0


def _wsl_bridge(run: Runner, dirs: list[Path], *, windows: bool) -> dict[str, Any]:
    """
    Report how (or whether) this Windows host bridges SSH into WSL.

    :param run: The injected subprocess-like runner.
    :param dirs: Executable search directories.
    :param windows: Whether this host can have WSL at all.
    :returns: ``{"wsl_available", "ssh_in_wsl", "relays"}``. ``ssh_in_wsl`` is
        ``None`` when the question does not apply or could not be answered.
    """
    if not windows:
        return {"wsl_available": False, "ssh_in_wsl": None, "relays": []}
    wsl = _find("wsl", dirs, windows=True)
    relays = [
        relay for relay in _WSL_RELAYS if _find(relay.removesuffix(".exe"), dirs, windows=True)
    ]
    if wsl is None:
        return {"wsl_available": False, "ssh_in_wsl": None, "relays": relays}
    completed = _invoke(run, [wsl, "--", "which", "ssh"], timeout=_TOOL_TIMEOUT)
    inside: bool | None = None
    if completed is not None:
        inside = completed.returncode == 0 and bool((completed.stdout or "").strip())
    return {"wsl_available": True, "ssh_in_wsl": inside, "relays": relays}


def _detail(text: str) -> str:
    """
    Reduce probe stderr to a bounded, secret-free tail.

    :param text: Raw stderr from a host probe.
    :returns: At most :data:`_DETAIL_LIMIT` characters, with any line that could
        carry key material or a secret prompt removed entirely.
    """
    kept = [
        line.strip()
        for line in (text or "").splitlines()
        if line.strip() and not _SECRET_LINE.search(line)
    ]
    joined = " ".join(kept)
    if len(joined) <= _DETAIL_LIMIT:
        return joined
    return joined[: _DETAIL_LIMIT - 1].rstrip() + "…"


def _probe_host(run: Runner, ssh: str | None, host: str) -> dict[str, Any]:
    """
    Probe one host non-interactively and report what came back.

    ``BatchMode=yes`` guarantees the probe can never sit at a password prompt,
    which is the difference between a preflight and a hang. A non-zero exit is
    not by itself a failure: a correctly authenticated ``git@github.com`` exits
    1 and says so in stderr, which is why the greeting is recognized explicitly
    rather than inferred from the exit code.

    :param run: The injected subprocess-like runner.
    :param ssh: Resolved path to ``ssh``, or ``None`` when absent.
    :param host: The validated ``[user@]hostname`` to probe.
    :returns: ``{"reachable", "exit_code", "detail"}``.
    """
    if ssh is None:
        return {"reachable": False, "exit_code": None, "detail": "no ssh client on this host"}
    argv = [
        ssh,
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={_HOST_CONNECT_TIMEOUT}",
        host,
        "help",
    ]
    try:
        completed = run(argv, timeout=_HOST_TIMEOUT)
    except subprocess.TimeoutExpired:
        return {"reachable": False, "exit_code": None, "detail": "probe timed out"}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"reachable": False, "exit_code": None, "detail": f"probe could not run: {exc!s}"}
    stderr = completed.stderr or ""
    reachable = completed.returncode == 0 or bool(_AUTHENTICATED.search(stderr))
    return {
        "reachable": reachable,
        "exit_code": completed.returncode,
        "detail": _detail(stderr) or _detail(completed.stdout or ""),
    }


def _validated_hosts(hosts: list[str] | None) -> list[str]:
    """
    Check every requested host before it becomes part of a command line.

    :param hosts: The requested hosts, or ``None`` for "probe nothing".
    :returns: The hosts, deduplicated, order preserved.
    :raises ValueError: If the argument is not a list of plain host strings — a
        value that could be read as an ``ssh`` option would let a caller inject
        flags, and ``-oProxyCommand=…`` runs a command.
    """
    if hosts is None:
        return []
    if isinstance(hosts, str) or not isinstance(hosts, (list, tuple)):
        raise ValueError("ssh preflight hosts must be a list of host strings")
    if len(hosts) > 32:
        raise ValueError("ssh preflight accepts at most 32 hosts")
    checked: list[str] = []
    for host in hosts:
        if not isinstance(host, str) or not _HOST.match(host) or host.startswith("-"):
            raise ValueError(f"invalid ssh preflight host: {host!r}")
        if host not in checked:
            checked.append(host)
    return checked


def _remediation(facts: dict[str, Any], home: Path, key_files: list[str]) -> list[str]:
    """
    Turn each negative fact into the one action that fixes it.

    :param facts: The facts gathered so far.
    :param home: The user's home directory, to name the real ``.ssh`` path.
    :param key_files: Key filenames found under ``~/.ssh``.
    :returns: Actionable, ordered remediation lines.
    """
    steps: list[str] = []
    installed = facts["installed"]
    if not installed["ssh"]:
        steps.append(
            "Install OpenSSH: on Windows "
            "`Add-WindowsCapability -Online -Name OpenSSH.Client~~~~0.0.1.0`, "
            "on Debian/Ubuntu `apt install openssh-client`."
        )
    elif not installed["ssh-add"] or not installed["ssh-keygen"]:
        missing = [name for name in SSH_TOOLS if not installed[name]]
        steps.append(
            f"`ssh` is present but {', '.join(missing)} is not: install the full OpenSSH "
            "client package, do not rely on a partial install."
        )
    if not key_files:
        steps.append(
            f"No private key found in ~/.ssh ({home / '.ssh'}): create one with "
            "`ssh-keygen -t ed25519` or point the session at the home directory that holds it."
        )
    if facts["agent_service"] == "stopped":
        steps.append(
            "The Windows ssh-agent service is installed but stopped: "
            "`Set-Service ssh-agent -StartupType Automatic; Start-Service ssh-agent`."
        )
    elif facts["agent_running"] is False:
        steps.append(
            "No ssh-agent answered: start one (`eval $(ssh-agent -s)` on POSIX, "
            "`Start-Service ssh-agent` on Windows) and make SSH_AUTH_SOCK visible to the session."
        )
    elif facts["agent_running"] and facts["keys_loaded"] == 0:
        first = key_files[0] if key_files else "id_ed25519"
        steps.append(f"The agent is running but holds no identity: `ssh-add ~/.ssh/{first}`.")
    for host, result in facts["hosts"].items():
        if not result["reachable"]:
            steps.append(
                f"Host {host} did not authenticate ({result['detail'] or 'no detail'}): "
                "check the key is loaded and that its public half is authorized there."
            )
    return steps


def preflight_ssh(
    hosts: list[str] | None = None,
    *,
    run: Runner | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | str | None = None,
    windows: bool | None = None,
) -> dict[str, Any]:
    """
    Report what is actually true about SSH on this host.

    :param hosts: Hosts to probe non-interactively, e.g.
        ``["git@github.com"]``. ``None`` or ``[]`` probes nothing.
    :param run: Subprocess-like runner ``fn(argv, timeout=…)``; defaults to
        :func:`subprocess.run` with a mandatory timeout. Injected in tests so the
        preflight never shells out during its own verification.
    :param env: Environment to read ``PATH`` / ``SSH_AUTH_SOCK`` / ``SystemRoot``
        from; defaults to the process environment.
    :param home: The user's home directory; defaults to :meth:`Path.home`.
    :param windows: Whether to use the Windows executable and service layout;
        defaults to this process's platform.
    :returns: Facts in the ``preflight_routes`` shape family — ``status``,
        ``installed``, ``agent_running``, ``agent_service``, ``agent_socket``,
        ``keys_loaded``, ``key_files``, ``wsl_bridge``, ``hosts``,
        ``provenance``, ``remediation``.
    :raises ValueError: If *hosts* is not a list of plain host strings.
    """
    runner: Runner = run or _default_run
    environment = os.environ if env is None else env
    home_path = Path(home) if home is not None else Path.home()
    is_windows = os.name == "nt" if windows is None else windows
    requested = _validated_hosts(hosts)

    dirs = _search_dirs(environment, windows=is_windows)
    resolved = {name: _find(name, dirs, windows=is_windows) for name in SSH_TOOLS}
    installed = {name: path is not None for name, path in resolved.items()}
    key_files = _key_files(home_path)

    agent_service = _agent_service_state(runner, windows=is_windows)
    reachable, loaded = _agent_keys(runner, resolved["ssh-add"])
    # A socket variable is a configuration fact, not a running agent: it is
    # frequently set and stale, which is precisely how "the agent is configured"
    # gets mistaken for "the agent is running".
    agent_socket = bool(environment.get("SSH_AUTH_SOCK"))
    if reachable is None and agent_service is not None:
        reachable = agent_service == "running"

    facts: dict[str, Any] = {
        "status": "unknown",
        "installed": installed,
        "agent_running": bool(reachable),
        "agent_service": agent_service,
        "agent_socket": agent_socket,
        "keys_loaded": loaded,
        "key_files": key_files,
        "wsl_bridge": _wsl_bridge(runner, dirs, windows=is_windows),
        "hosts": {host: _probe_host(runner, resolved["ssh"], host) for host in requested},
        "provenance": (
            "Host-local discovery at this instant; a reachable host proves the key "
            "authenticates, never that a later write will be accepted"
        ),
        "remediation": [],
    }
    facts["remediation"] = _remediation(facts, home_path, key_files)
    if not installed["ssh"]:
        facts["status"] = "unavailable"
    elif facts["remediation"]:
        facts["status"] = "degraded"
    else:
        facts["status"] = "ready"
    return facts


__all__ = ["SSH_TOOLS", "preflight_ssh"]
