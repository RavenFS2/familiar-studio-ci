"""Desktop consent and bind boundaries exercised through real consumers."""

import json

import httpx
import pytest

from omnigent.server import sharing_settings as settings
from omnigent.server.auth import SharingMode


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    monkeypatch.setenv("OMNIGENT_SHARING_MODE", "on")
    monkeypatch.setenv("OMNIGENT_PUBLIC_SHARING", "on")
    monkeypatch.setattr(settings, "resolve_data_dir", lambda: tmp_path)
    (tmp_path / "sharing_mode").write_text("on")
    (tmp_path / "public_sharing").write_text("on")
    return tmp_path


def test_legacy_settings_do_not_imply_desktop_consent(desktop):
    assert settings.read_sharing_mode_override() == SharingMode.OFF
    assert settings.read_public_sharing_override() is False
    assert settings.public_sharing_env_default() is False


@pytest.mark.asyncio
async def test_real_settings_route_requires_confirmation_and_audits(desktop, db_uri):
    from tests.server.routes.test_sessions_sharing_mode import _build_app

    app = _build_app(db_uri, desktop)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        assert app.state.sharing_mode() == SharingMode.OFF
        response = await client.put("/v1/sharing", json={"sharing_mode": "on"})
        assert response.status_code == 400
        response = await client.put(
            "/v1/sharing",
            json={"sharing_mode": "on", "public_sharing": True, "confirm_exposure": True},
        )
        assert response.status_code == 200, response.text
        assert app.state.sharing_mode() == SharingMode.ON
        assert app.state.public_sharing() is True
    entries = [
        json.loads(line)
        for line in (desktop / "desktop-sharing-audit.jsonl").read_text().splitlines()
    ]
    assert entries[-1]["event"] == "desktop_sharing_consent"
    assert entries[-1]["public_sharing"] is True


@pytest.mark.parametrize("raw", ["", "unknown", "null"])
def test_invalid_desktop_override_fails_closed(desktop, raw):
    settings.resolve_sharing_mode_path().write_text(raw)
    settings.resolve_public_sharing_path().write_text(raw)
    settings._cache.clear()
    assert settings.read_sharing_mode_override() == SharingMode.OFF
    assert settings.read_public_sharing_override() is False


def test_cli_refuses_unauthenticated_non_loopback(desktop, monkeypatch):
    import click

    from omnigent.cli import _apply_bind_auth_defaults

    monkeypatch.setenv("OMNIGENT_AUTH_PROVIDER", "header")
    with pytest.raises(click.ClickException, match="loopback"):
        _apply_bind_auth_defaults("0.0.0.0")


@pytest.mark.parametrize(
    "path", ["C:\\", "D:/", "C:\\Users\\Alice", "c:/users/alice/", "\\\\server\\share\\"]
)
def test_windows_broad_workspaces_blocked_on_every_server_os(path):
    from omnigent.server.auth import workspace_sharing_blocked

    assert workspace_sharing_blocked(path)


@pytest.mark.parametrize("path", ["C:\\Users\\Alice\\project", "D:/work/project"])
def test_windows_projects_remain_shareable(path):
    from omnigent.server.auth import workspace_sharing_blocked

    assert not workspace_sharing_blocked(path)
