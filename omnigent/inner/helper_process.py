"""Keep a helper's spawning thread alive until the helper itself exits."""

from __future__ import annotations

import queue
import subprocess
import threading
from collections.abc import Callable


def spawn_owned_helper(spawn: Callable[[], subprocess.Popen[str]]) -> subprocess.Popen[str]:
    """Preserve Linux parent-death protection across short-lived RPC threads.

    ``PR_SET_PDEATHSIG`` (used by bubblewrap's ``--die-with-parent``) follows
    the spawning *thread*, not the lifetime of its Python process. An RPC
    thread may return while its persistent helper still serves the environment.
    The daemon owner exits only after the helper, so normal environment cleanup
    and abrupt parent-process death both retain their existing containment.
    """
    result: queue.Queue[subprocess.Popen[str] | BaseException] = queue.Queue(maxsize=1)

    def own_process() -> None:
        try:
            process = spawn()
        except BaseException as error:  # noqa: BLE001 - forward every spawn failure, never strand the caller
            result.put(error)
            return
        result.put(process)
        process.wait()

    threading.Thread(target=own_process, name="osenv-helper-owner", daemon=True).start()
    process_or_error = result.get()
    if isinstance(process_or_error, BaseException):
        raise process_or_error
    return process_or_error
