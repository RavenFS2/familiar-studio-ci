"""The sandbox helper belongs to the environment, not one RPC thread."""

import time

from omnigent.inner.datamodel import OSEnvSpec
from omnigent.inner.os_env import create_os_environment
from tests.inner.sandbox.conftest import run_async


def test_active_helper_survives_completed_request_thread(
    tmp_path, active_sandbox_spec_factory, sandbox_pythonpath_env
):
    environment = create_os_environment(
        OSEnvSpec(type="caller_process", cwd=str(tmp_path), sandbox=active_sandbox_spec_factory())
    )
    try:
        assert run_async(environment.shell("printf first"))["stdout"] == "first"
        process = environment._helper._proc
        # Linux parent-death signals bind to the spawning thread. Give that
        # short-lived RPC thread time to exit before the next operation.
        time.sleep(0.1)
        assert process.poll() is None, "A completed RPC killed the environment's helper"
        assert run_async(environment.shell("printf second"))["stdout"] == "second"
        assert environment._helper._proc is process, "The environment silently replaced its helper"
    finally:
        environment.close()
    assert process.poll() is not None
