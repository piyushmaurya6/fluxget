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
        assert cfg.clipboard_monitoring is True
        assert __version__ == "1.2.0"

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


def test_extension_bootstrap_and_pairing_preservation(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FLUXGET_DISABLE_AUTO_UPDATE_CHECK", "1")
    monkeypatch.setenv("FLUXGET_DISABLE_AUTOSTART_REGISTRY", "1")
    monkeypatch.setenv("FLUXGET_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FLUXGET_DOWNLOAD_DIR", str(tmp_path / "dl"))

    app_dir = tmp_path / "app"
    app_dir.mkdir(parents=True, exist_ok=True)
    host_exe = app_dir / "FluxGetNativeHost.exe"
    host_exe.write_bytes(b"MZ")
    manifest_file = app_dir / "com.fluxget.native.json"
    manifest_file.write_text(json.dumps({
        "name": "com.fluxget.native",
        "description": "FluxGet Native Messaging Host",
        "path": str(host_exe),
        "type": "stdio",
        "allowed_origins": [
            "chrome-extension://replace-with-your-extension-id/",
            "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/",
        ],
    }), encoding="utf-8")

    monkeypatch.setattr("fluxget.server.get_app_dir", lambda: app_dir)

    import sys
    if sys.platform == "win32":
        import types
        fake_winreg = types.SimpleNamespace(
            HKEY_CURRENT_USER=object(),
            REG_SZ=1,
            CreateKey=lambda *_a, **_kw: __import__("contextlib").nullcontext(object()),
            SetValueEx=lambda *_a, **_kw: None,
        )
        monkeypatch.setitem(sys.modules, "winreg", fake_winreg)

    async def _run():
        cfg = FluxConfig(
            download_dir=str(tmp_path / "dl"),
            temp_dir=str(tmp_path / "parts"),
            api_token="test-token-boot",
        )
        store = FluxStore(tmp_path / "fluxget.db")
        mgr = DownloadManager(cfg=cfg, store=store)
        app = create_app(mgr)
        transport = httpx.ASGITransport(app=app)
        ext_a = "a" * 32
        ext_b = "b" * 32

        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:17890") as client:
            r_ok = await client.get(
                "/api/bootstrap",
                headers={
                    "Host": "127.0.0.1:17890",
                    "Origin": f"chrome-extension://{ext_a}",
                    "X-FluxGet-Extension": "1",
                    "Sec-Fetch-Site": "cross-site",
                },
            )
            assert r_ok.status_code == 200
            assert r_ok.json()["api_token"] == "test-token-boot"

            r_no_hdr = await client.get(
                "/api/bootstrap",
                headers={
                    "Host": "127.0.0.1:17890",
                    "Origin": f"chrome-extension://{ext_a}",
                },
            )
            assert r_no_hdr.status_code == 403

            r_evil = await client.get(
                "/api/bootstrap",
                headers={
                    "Host": "127.0.0.1:17890",
                    "Origin": "https://evil.example",
                    "X-FluxGet-Extension": "1",
                },
            )
            assert r_evil.status_code == 403

            r_reg = await client.post(
                "/api/native/register-extension",
                headers={"X-FluxGet-Token": "test-token-boot"},
                json={"extension_id": ext_b},
            )
            assert r_reg.status_code == 200

        saved = json.loads(manifest_file.read_text(encoding="utf-8"))
        assert f"chrome-extension://{ext_a}/" in saved["allowed_origins"]
        assert f"chrome-extension://{ext_b}/" in saved["allowed_origins"]
        assert "chrome-extension://replace-with-your-extension-id/" not in saved["allowed_origins"]

        iss_text = (Path(__file__).resolve().parents[1] / "installer" / "FluxGet.iss").read_text(encoding="utf-8")
        assert "AppMutex=" not in iss_text
        assert 'Excludes: "com.fluxget.native.json"' in iss_text
        assert "PrepareToInstall" in iss_text
        assert "taskkill.exe" in iss_text
        assert "replace-with-your-extension-id" in iss_text

        await mgr.shutdown()

    asyncio.run(_run())


def test_bulk_ops_clipboard_dedupe_and_mini_error(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FLUXGET_DISABLE_AUTO_UPDATE_CHECK", "1")
    monkeypatch.setenv("FLUXGET_DISABLE_AUTOSTART_REGISTRY", "1")
    monkeypatch.setenv("FLUXGET_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FLUXGET_DOWNLOAD_DIR", str(tmp_path / "dl"))

    from aiohttp import web

    async def _run():
        async def handle_404(_req):
            return web.Response(status=404, text="missing")

        srv = web.Application()
        srv.router.add_get("/missing.zip", handle_404)
        runner = web.AppRunner(srv)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        events = []
        cfg = FluxConfig(
            download_dir=str(tmp_path / "dl"),
            temp_dir=str(tmp_path / "parts"),
            api_token="test-token-bulk",
            show_mini_download_popup=True,
            show_file_info_dialog=True,
            retry_max=0,
        )
        store = FluxStore(tmp_path / "fluxget.db")
        mgr = DownloadManager(cfg=cfg, store=store)
        mgr.register_ui_callback(lambda ev, dl: events.append((ev, dl.get("id"), dl.get("status"))))
        app = create_app(mgr)
        headers = {"X-FluxGet-Token": "test-token-bulk"}
        monkeypatch.setattr("fluxget.server.get_windows_clipboard_text", lambda: "https://example.com/clip-test.zip")

        await mgr.start()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            # 1. Native clipboard endpoint
            rc = await client.get("/api/native/clipboard", headers=headers)
            assert rc.status_code == 200
            assert rc.json()["text"] == "https://example.com/clip-test.zip"

            # 2. Rapid duplicate confirm_dialog deduplication
            dup_url = f"http://127.0.0.1:{port}/dup-file.zip"
            d1 = await mgr.add_download(url=dup_url, auto_start=False, confirm_dialog=True)
            d2 = await mgr.add_download(url=dup_url, auto_start=False, confirm_dialog=True)
            assert d1.id == d2.id
            assert d1.status == "pending_confirm"

            # 3. Bulk action pause/resume/confirm + bulk delete
            p1 = await mgr.add_download(url="https://example.com/a.zip", auto_start=False)
            p2 = await mgr.add_download(url="https://example.com/b.zip", auto_start=False)
            rb_res = await client.post("/api/downloads/bulk-action", headers=headers, json={"ids": [p1.id, p2.id], "action": "pause"})
            assert rb_res.status_code == 200
            rb_del = await client.post("/api/downloads/bulk-delete", headers=headers, json={"ids": [p1.id, p2.id], "delete_files": False})
            assert rb_del.status_code == 200
            assert rb_del.json()["removed"] == 2

            # 4. mini_error emitted on failed download
            err_dl = await mgr.add_download(url=f"http://127.0.0.1:{port}/missing.zip", auto_start=True)
            for _ in range(60):
                rec = mgr.store.get_download(err_dl.id)
                if rec and rec.status in ("error", "expired"):
                    break
                await asyncio.sleep(0.05)
            assert any(e[0] == "mini_error" and e[1] == err_dl.id for e in events)

            # 5. clear-failed removes error + pending_confirm entries
            rcf = await client.post("/api/downloads/clear-failed", headers=headers)
            assert rcf.status_code == 200
            assert rcf.json()["removed"] >= 2
            assert mgr.list_downloads() == []

        await mgr.shutdown()
        await runner.cleanup()

    asyncio.run(_run())
