"""Deadline-bound local candidate processes, without inherited provider secrets."""

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path


class Candidate:
    def __init__(self, workspace: Path, scratch: Path, timeout_s: float):
        self.workspace = workspace.resolve()
        self.scratch = scratch.resolve()
        self.scratch.mkdir(parents=True, exist_ok=False)
        self.deadline = time.monotonic() + timeout_s
        self.sequence = 0

    def remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Acceptance deadline expired")
        return remaining

    @contextlib.contextmanager
    def launch(self, script: str, args: tuple = ()):
        target = self.workspace / script
        if not target.is_file():
            raise FileNotFoundError("Required candidate entry point missing")
        self.remaining()
        env = {
            k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE") if k in os.environ
        }
        env.update(
            {
                "PATH": str(Path(sys.executable).parent),
                "PYTHONIOENCODING": "utf-8",
                "PYTHONDONTWRITEBYTECODE": "1",
                "HOME": str(self.scratch),
                "USERPROFILE": str(self.scratch),
                "APPDATA": str(self.scratch),
                "LOCALAPPDATA": str(self.scratch),
                "XDG_CONFIG_HOME": str(self.scratch),
                "TEMP": str(self.scratch),
                "TMP": str(self.scratch),
                "TMPDIR": str(self.scratch),
            }
        )
        self.sequence += 1
        output = self.scratch / f"process-{self.sequence}.stdout"
        errors = self.scratch / f"process-{self.sequence}.stderr"
        kwargs = (
            {"creationflags": subprocess.CREATE_NO_WINDOW}
            if os.name == "nt"
            else {"start_new_session": True}
        )
        with output.open("wb") as stdout, errors.open("wb") as stderr:
            process = subprocess.Popen(
                [sys.executable, "-B", str(target), *map(str, args)],
                cwd=self.workspace,
                env=env,
                stdin=subprocess.PIPE,
                stdout=stdout,
                stderr=stderr,
                **kwargs,
            )
            try:
                yield process, output
            finally:
                if process.poll() is None:
                    if os.name == "nt":
                        subprocess.run(
                            [
                                str(Path(os.environ["SYSTEMROOT"]) / "System32/taskkill.exe"),
                                "/PID",
                                str(process.pid),
                                "/T",
                                "/F",
                            ],
                            capture_output=True,
                            timeout=5,
                            check=False,
                            creationflags=subprocess.CREATE_NO_WINDOW,
                        )
                    else:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=5)
                if process.stdin:
                    process.stdin.close()

    def json_call(self, script: str, args: tuple = (), payload: dict | None = None) -> tuple:
        with self.launch(script, args) as (process, output):
            process.communicate(
                input=json.dumps(payload).encode("utf-8") if payload is not None else b"",
                timeout=self.remaining(),
            )
            with output.open("rb") as source:
                raw = source.read(65537)
            if len(raw) > 65536:
                raise ValueError("Candidate output exceeds contract limit")
            return process.returncode, json.loads(raw)
