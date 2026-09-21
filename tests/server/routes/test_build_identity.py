"""The server answers for its own provenance, with a fake git and no shelling out."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.orchestration.build_identity import (
    IDENTICAL,
    REBUILD_REQUIRED,
    RESTART_REQUIRED,
    SOURCE_UNKNOWN,
)
from omnigent.server.build_provenance import BuildProvenance
from omnigent.server.routes.build_identity import create_build_identity_router

A = "a" * 40
B = "b" * 40


def _runner(sha=A, *, returncode=0, raises=None):
    calls = []

    def run(args, timeout):
        calls.append((tuple(args), timeout))
        if raises is not None:
            raise raises
        return SimpleNamespace(returncode=returncode, stdout=f"{sha}\n", stderr="")

    run.calls = calls
    return run


def client(provenance):
    app = FastAPI()
    app.include_router(create_build_identity_router(provenance), prefix="/v1")
    return TestClient(app)


def test_endpoint_reports_three_shas_and_the_matching_verdict():
    run = _runner()
    provenance = BuildProvenance(
        repo_path="/src/familiar", run=run, packaged=lambda: A, live=lambda: A
    )
    body = client(provenance).get("/v1/build-identity").json()
    assert (body["source"], body["packaged"], body["live"]) == (A, A, A)
    assert body["matches"] is True and body["rebuild_required"] is False
    assert body["reason_codes"] == [IDENTICAL]
    # git is asked exactly what it needs to be, in the named checkout, bounded.
    assert run.calls[0][0] == ("git", "-C", "/src/familiar", "rev-parse", "HEAD")
    assert run.calls[0][1] == 5


def test_source_ahead_of_package_and_package_ahead_of_process_are_distinguished():
    ahead = BuildProvenance(repo_path="/src", run=_runner(A), packaged=lambda: B, live=lambda: B)
    assert client(ahead).get("/v1/build-identity").json()["reason_codes"] == [REBUILD_REQUIRED]
    stale = BuildProvenance(repo_path="/src", run=_runner(A), packaged=lambda: A, live=lambda: B)
    body = client(stale).get("/v1/build-identity").json()
    assert body["reason_codes"] == [RESTART_REQUIRED]
    assert body["rebuild_required"] is False


@pytest.mark.parametrize(
    "provenance_kwargs",
    [
        {"repo_path": None},
        {"repo_path": "/src", "run": _runner(returncode=128)},
        {"repo_path": "/src", "run": _runner(raises=OSError("git is not installed"))},
        {"repo_path": "/src", "run": _runner(raises=TimeoutError("git hung"))},
        {"repo_path": "/src", "run": _runner("not-a-sha")},
    ],
)
def test_an_unreadable_source_reports_unknown_rather_than_a_false_match(provenance_kwargs):
    provenance = BuildProvenance(packaged=lambda: A, live=lambda: A, **provenance_kwargs)
    body = client(provenance).get("/v1/build-identity").json()
    assert body["source"] is None
    assert body["matches"] is None
    assert SOURCE_UNKNOWN in body["reason_codes"]


def test_source_head_is_cached_so_the_endpoint_cannot_become_a_git_loop():
    run = _runner()
    clock = iter([100.0, 110.0, 129.9, 130.1, 130.2])
    provenance = BuildProvenance(
        repo_path="/src", run=run, packaged=lambda: A, live=lambda: A, clock=lambda: next(clock)
    )
    probe = client(provenance)
    for _ in range(3):
        assert probe.get("/v1/build-identity").json()["source"] == A
    assert len(run.calls) == 1
    # Past the 30 s window the checkout is read again.
    assert probe.get("/v1/build-identity").json()["source"] == A
    assert len(run.calls) == 2


def test_repo_path_comes_from_the_environment_and_is_absent_by_default(monkeypatch):
    monkeypatch.delenv("FAMILIAR_SOURCE_REPO", raising=False)
    assert BuildProvenance().repo_path is None
    monkeypatch.setenv("FAMILIAR_SOURCE_REPO", "/src/familiar")
    assert BuildProvenance().repo_path == "/src/familiar"


def test_packaged_and_live_default_to_the_stamp_and_tolerate_its_absence(monkeypatch, tmp_path):
    import omnigent.server.build_provenance as provenance_module

    monkeypatch.setattr(provenance_module, "_stamp_path", lambda: tmp_path / "_build_info.py")
    monkeypatch.setattr(provenance_module, "_read_build_info", lambda: None)
    provenance = BuildProvenance(repo_path=None)
    assert provenance.packaged_sha() is None and provenance.live_sha() is None

    (tmp_path / "_build_info.py").write_text(
        f'BUILD_TIME_EPOCH: int = 1\nCOMMIT_SHA: str = "{B}"\n', encoding="utf-8"
    )
    monkeypatch.setattr(provenance_module, "_read_build_info", lambda: (1.0, A))
    # The on-disk package and the loaded process are read separately, which is
    # the only way a replaced-but-not-restarted backend is visible at all.
    assert provenance.packaged_sha() == B
    assert provenance.live_sha() == A
    assert client(provenance).get("/v1/build-identity").json()["reason_codes"] == [
        SOURCE_UNKNOWN,
        RESTART_REQUIRED,
    ]

    (tmp_path / "_build_info.py").write_text("COMMIT_SHA: str = ''\n", encoding="utf-8")
    assert provenance.packaged_sha() is None
