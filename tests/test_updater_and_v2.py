"""Tests for FluxGet GitHub Releases updater and v2.0 UI/settings endpoints."""

from __future__ import annotations

import asyncio
import json
import urllib.error
from pathlib import Path
from unittest.mock import patch

import httpx

from fluxget import __version__
from fluxget.config import FluxConfig, VALID_THEMES
from fluxget.manager import DownloadManager
from fluxget.server import create_app
from fluxget.store import FluxStore
from fluxget.updater import check_github_release, is_newer_version, parse_version, select_windows_asset


class _FakeResp:
    def __init__(self, body: dict):
        self._raw = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def test_version_comparison():
    assert parse_version("v1.0.1") > parse_version("1.0.0")
    assert parse_version("1.0.0") > parse_version("1.0.0-beta.2")
    assert is_newer_version("v1.2.0", "1.0.0") is True
    assert is_newer_version("1.0.0", "1.0.0") is False
    assert is_newer_version("0.9.9", "1.0.0") is False


def test_select_windows_asset_priority():
    assets = [
        {"name": "FluxGet-Chrome-Extension.zip", "browser_download_url": "https://example.com/ext.zip", "size": 10},
        {"name": "FluxGet-Portable-win64.zip", "browser_download_url": "https://example.com/port.zip", "size": 20},
        {"name": "FluxGet-Setup-1.2.0.exe", "browser_download_url": "https://example.com/setup.exe", "size": 30},
    ]
    picked = select_windows_asset(assets)
    assert picked is not None
    assert picked["name"] == "FluxGet-Setup-1.2.0.exe"


def test_check_github_release_mocked_responses():
    payload = {
        "tag_name": "v9.9.0",
        "name": "FluxGet v9.9.0",
        "body": "Modern release notes",
        "published_at": "2026-12-01T12:00:00Z",
        "html_url": "https://github.com/fluxget/fluxget/releases/tag/v9.9.0",
        "assets": [
            {"name": "FluxGet-Setup-9.9.0.exe", "browser_download_url": "https://github.com/fluxget/fluxget/releases/download/v9.9.0/FluxGet-Setup-9.9.0.exe", "size": 123456}
        ],
    }

    with patch("urllib.request.urlopen", return_value=_FakeResp(payload)):
        res = asyncio.run(check_github_release("fluxget/fluxget", __version__))
    assert res["status"] == "update_available"
    assert res["update_available"] is True
    assert res["latest_version"] == "9.9.0"
    assert res["installer_name"] == "FluxGet-Setup-9.9.0.exe"

    # 404 -> no_releases, never raises
    err404 = urllib.error.HTTPError("https://api.github.com/x", 404, "Not Found", {}, None)
    with patch("urllib.request.urlopen", side_effect=err404):
        res_404 = asyncio.run(check_github_release("fluxget/fluxget", __version__))
    assert res_404["status"] == "no_releases"
    assert res_404["update_available"] is False


def test_v2_static_assets_and_theme_settings(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FLUXGET_DISABLE_AUTO_UPDATE_CHECK", "1")
    monkeypatch.setenv("FLUXGET_DISABLE_AUTOSTART_REGISTRY", "1")
    monkeypatch.setenv("FLUXGET_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FLUXGET_DOWNLOAD_DIR", str(tmp_path / "dl"))

    async def _run():
        cfg = FluxConfig(
            download_dir=str(tmp_path / "dl"),
            temp_dir=str(tmp_path / "parts"),
            api_token="test-token-v2",
        )
        assert cfg.start_with_windows is True
        assert cfg.show_mini_download_popup is True
        assert __version__ == "1.1.0"

        store = FluxStore(tmp_path / "fluxget.db")
        mgr = DownloadManager(cfg=cfg, store=store)
        app = create_app(mgr)
        headers = {"X-FluxGet-Token": "test-token-v2"}

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            for path in ("/", "/mini-popup.html", "/styles.css", "/app.js", "/icons.js", "/theme-tokens.css", "/theme-tokens.json"):
                r = await client.get(path)
                assert r.status_code == 200, f"{path} failed with {r.status_code}"
                if path == "/mini-popup.html":
                    assert "btn-close-popup" in r.text
                    assert "FluxMiniPopup" in r.text
                    assert "theme-tokens.css" in r.text

            sync_calls = []
            monkeypatch.setattr("fluxget.manager.sync_windows_autostart", lambda val: sync_calls.append(val) or True)

            r_toggle = await client.put(
                "/api/settings",
                headers=headers,
                json={"start_with_windows": False, "show_mini_download_popup": False},
            )
            assert r_toggle.status_code == 200
            toggled = r_toggle.json()["settings"]
            assert toggled["start_with_windows"] is False
            assert toggled["show_mini_download_popup"] is False
            assert sync_calls == [False]

            r_toggle_on = await client.put(
                "/api/settings",
                headers=headers,
                json={"start_with_windows": True, "show_mini_download_popup": True},
            )
            assert r_toggle_on.status_code == 200
            assert r_toggle_on.json()["settings"]["start_with_windows"] is True
            assert sync_calls == [False, True]

            for th in VALID_THEMES:
                r = await client.put("/api/settings", headers=headers, json={"theme": th, "layout_mode": "cards", "github_repo": "octocat/fluxget"})
                assert r.status_code == 200
                data = r.json()["settings"]
                assert data["theme"] == th
                assert data["layout_mode"] == "cards"
                assert data["github_repo"] == "octocat/fluxget"

            fake_rel = {
                "tag_name": f"v{__version__}",
                "name": f"FluxGet v{__version__}",
                "body": "Current release",
                "html_url": "https://github.com/octocat/fluxget/releases/latest",
                "assets": [],
            }
            with patch("urllib.request.urlopen", return_value=_FakeResp(fake_rel)):
                ur = await client.get("/api/updates/check?force=1", headers=headers)
                assert ur.status_code == 200
                upd = ur.json()["update"]
                assert upd["status"] == "up_to_date"
                assert upd["update_available"] is False

        await mgr.shutdown()

    asyncio.run(_run())


def test_mini_popup_ui_events(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FLUXGET_DISABLE_AUTO_UPDATE_CHECK", "1")
    monkeypatch.setenv("FLUXGET_DISABLE_AUTOSTART_REGISTRY", "1")
    monkeypatch.setenv("FLUXGET_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FLUXGET_DOWNLOAD_DIR", str(tmp_path / "dl"))

    from aiohttp import web

    async def _run():
        payload = b"FluxGet v1.1.0 mini popup verification payload " * 64

        async def handle_file(_req):
            return web.Response(body=payload, headers={"Content-Disposition": 'attachment; filename="mini_test.bin"'})

        srv = web.Application()
        srv.router.add_get("/mini_test.bin", handle_file)
        runner = web.AppRunner(srv)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        events = []
        cfg = FluxConfig(
            download_dir=str(tmp_path / "dl"),
            temp_dir=str(tmp_path / "parts"),
            api_token="test-token-mini",
            show_mini_download_popup=True,
        )
        store = FluxStore(tmp_path / "fluxget.db")
        mgr = DownloadManager(cfg=cfg, store=store)
        mgr.register_ui_callback(lambda ev, dl: events.append((ev, dl.get("id"), dl.get("status"))))
        await mgr.start()

        dl = await mgr.add_download(url=f"http://127.0.0.1:{port}/mini_test.bin", auto_start=True)
        for _ in range(50):
            rec = mgr.store.get_download(dl.id)
            if rec and rec.status == "completed":
                break
            await asyncio.sleep(0.05)

        ev_names = [e[0] for e in events]
        assert "mini_progress" in ev_names
        assert "mini_complete" in ev_names

        events.clear()
        mgr.update_settings({"show_mini_download_popup": False})
        dl2 = await mgr.add_download(url=f"http://127.0.0.1:{port}/mini_test.bin", auto_start=True)
        for _ in range(50):
            rec = mgr.store.get_download(dl2.id)
            if rec and rec.status == "completed":
                break
            await asyncio.sleep(0.05)

        ev_names2 = [e[0] for e in events]
        assert "mini_progress" not in ev_names2
        assert "mini_complete" not in ev_names2

        await mgr.shutdown()
        await runner.cleanup()

    asyncio.run(_run())
