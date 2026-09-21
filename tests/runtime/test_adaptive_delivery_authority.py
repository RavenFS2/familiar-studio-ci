"""An empty writer scope means read-only, never implicit project-root authority."""

from types import SimpleNamespace

from omnigent.runtime.project_authority import authorize_project_tool


def test_independent_review_without_specialization_cannot_write(tmp_path, monkeypatch):
    snapshot = {
        "root_session_id": "root",
        "phase": "ready",
        "members": [{"id": "review", "role": "worker", "session_id": "review", "scope": ""}],
        "reservations": {"r": {"member_id": "review", "session_id": "review", "status": "bound"}},
    }
    monkeypatch.setattr(
        "omnigent.runtime.project_authority.ProjectGovernanceStore",
        lambda _: SimpleNamespace(get_for_session=lambda _: snapshot),
    )
    source = SimpleNamespace(
        storage_location="sqlite://",
        get_conversation=lambda _: SimpleNamespace(workspace=str(tmp_path)),
    )
    conv = SimpleNamespace(workspace=str(tmp_path))
    assert authorize_project_tool(
        source, "review", "Write", {"file_path": "file.py"}, conversation=conv
    )
    assert (
        authorize_project_tool(
            source, "review", "sys_os_read", {"path": "file.py"}, conversation=conv
        )
        is None
    )
