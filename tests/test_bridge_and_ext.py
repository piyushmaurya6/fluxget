"""Tests for Native Messaging 4-byte stdio framing, FastAPI REST/WS bridge, and MV3 extension validation."""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fluxget.config import FluxConfig
from fluxget.manager import DownloadManager
from fluxget.server import create_app
from fluxget.store import FluxStore
from tests.test_http_server import LocalTestHttpServer


ROOT = Path(__file__).resolve().parents[1]


def encode_native_msg(obj: dict) -> bytes:
    raw = json.dumps(obj).encode("utf-8")
    return struct.pack("<I", len(raw)) + raw


def read_native_msg(stream) -> dict:
    hdr = stream.read(4)
    assert len(hdr) == 4, f"Expected 4-byte native header, got {len(hdr)} bytes"
    length = struct.unpack("<I", hdr)[0]
    body = stream.read(length)
    assert len(body) == length
    return json.loads(body.decode("utf-8"))


def test_extension_manifest_and_js_syntax():
    ext_dir = ROOT / "extension"
    mf = json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))
    assert mf["manifest_version"] == 3
    for perm in ("downloads", "webRequest", "cookies", "contextMenus", "nativeMessaging", "storage"):
        assert perm in mf["permissions"]

    for js_file in [
        ext_dir / "background.js",
        ext_dir / "content.js",
        ext_dir / "captured.js",
        ext_dir / "popup.js",
        ext_dir / "all_links.js",
        ext_dir / "options.js",
        ROOT / "ui" / "app.js",
        ROOT / "ui" / "dialog.js",
    ]:
        res = subprocess.run(["node", "--check", str(js_file)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        assert res.returncode == 0, f"node --check failed on {js_file}: {res.stderr.decode()}"

    # Verify isLiveNewBrowserDownload rejects historical/completed/IDM replay downloads
    bg_path = str(ext_dir / "background.js").replace("\\", "\\\\")
    node_test = f"""
const fs = require("fs");
const src = fs.readFileSync("{bg_path}", "utf8");
const m = src.match(/const WORKER_STARTED_AT_MS[\\s\\S]*?const LIVE_DOWNLOAD_MAX_AGE_MS = \\d+;/);
const fn = src.match(/function isLiveNewBrowserDownload\\([\\s\\S]*?\\n\\}}/);
if (!m || !fn) {{ console.error("Missing guard"); process.exit(1); }}
const chrome = {{ runtime: {{ id: "testext" }} }};
const evalFn = new Function("chrome", m[0] + "\\n" + fn[0] + "\\nreturn isLiveNewBrowserDownload;");
const isLive = evalFn(chrome);
const now = Date.now();
const checks = [
  [!isLive({{ state: "complete", startTime: new Date(now).toISOString() }}, now, now), "reject complete"],
  [!isLive({{ state: "interrupted", startTime: new Date(now).toISOString() }}, now, now), "reject interrupted"],
  [!isLive({{ state: "in_progress", endTime: new Date(now).toISOString(), startTime: new Date(now).toISOString() }}, now, now), "reject endTime"],
  [!isLive({{ state: "in_progress", error: "USER_CANCELED", startTime: new Date(now).toISOString() }}, now, now), "reject error"],
  [!isLive({{ state: "in_progress", startTime: new Date(now - 60000).toISOString() }}, now, now), "reject old startTime"],
  [!isLive({{ state: "in_progress", startTime: new Date(now - 10000).toISOString() }}, now, now), "reject before worker start"],
  [!isLive({{ state: "in_progress", byExtensionId: "otherext", startTime: new Date(now).toISOString() }}, now, now), "reject other extension"],
  [isLive({{ state: "in_progress", startTime: new Date(now).toISOString() }}, now, now), "accept fresh in_progress"],
];
for (const [ok, label] of checks) {{
  if (!ok) {{ console.error("FAILED:", label); process.exit(2); }}
}}
console.log("OK", checks.length);
"""
    r = subprocess.run(["node", "-e", node_test], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert r.returncode == 0, f"isLiveNewBrowserDownload check failed: {r.stderr} {r.stdout}"


@pytest.mark.asyncio
async def test_native_messaging_and_ws_ui_integration(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    dl_dir = tmp_path / "downloads"
    monkeypatch.setenv("FLUXGET_DATA_DIR", str(data_dir))
    monkeypatch.setenv("FLUXGET_DOWNLOAD_DIR", str(dl_dir))

    http_srv = LocalTestHttpServer()
    await http_srv.start()

    cfg = FluxConfig.load()
    # Pick ephemeral port for FastAPI server
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    api_port = s.getsockname()[1]
    s.close()

    cfg.port = api_port
    cfg.save()

    mgr = DownloadManager(cfg=cfg, store=FluxStore())
    app = create_app(mgr)
    uv_cfg = uvicorn.Config(app, host="127.0.0.1", port=api_port, log_level="warning")
    server = uvicorn.Server(uv_cfg)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    import urllib.request
    # Wait for server health
    for _ in range(50):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{api_port}/api/health", timeout=1) as r:
                if r.status == 200:
                    break
        except Exception:
            time.sleep(0.1)

    try:
        # 1. Verify UI HTML & Dialog HTML served at / and /dialog.html
        with urllib.request.urlopen(f"http://127.0.0.1:{api_port}/", timeout=3) as r:
            assert r.status == 200
            html = r.read().decode("utf-8")
            assert "FluxGet" in html
        with urllib.request.urlopen(f"http://127.0.0.1:{api_port}/dialog.html", timeout=3) as r:
            assert r.status == 200
            dhtml = r.read().decode("utf-8")
            assert "view-info" in dhtml and "view-progress" in dhtml

        # 1b. Verify disk-space & PATCH / confirm endpoints
        req_disk = urllib.request.Request(
            f"http://127.0.0.1:{api_port}/api/system/disk-space",
            headers={"X-FluxGet-Token": cfg.api_token},
        )
        with urllib.request.urlopen(req_disk, timeout=3) as r:
            assert r.status == 200
            disk_info = json.loads(r.read().decode("utf-8"))
            assert disk_info["free_bytes"] > 0

        # 2. Verify Native Messaging stdio host subprocess with 4-byte LE framing
        env = os.environ.copy()
        env["FLUXGET_DATA_DIR"] = str(data_dir)
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "native_host" / "fluxget_native_host.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(encode_native_msg({"reqId": "p1", "action": "ping"}))
            proc.stdin.write(encode_native_msg({
                "reqId": "d1",
                "action": "intercept_download",
                "payload": {
                    "url": f"{http_srv.base_url}/rfc5987",
                    "cookies": "sid=test",
                    "referer": "https://example.org",
                    "user_agent": "ChromeTest/1.0",
                },
            }))
            proc.stdin.flush()
            proc.stdin.close()

            resp1 = read_native_msg(proc.stdout)
            assert resp1["reqId"] == "p1" and resp1["ok"] is True

            resp2 = read_native_msg(proc.stdout)
            assert resp2["reqId"] == "d1" and resp2["ok"] is True and resp2["accepted"] is True
            assert "download" in resp2
            proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()

        # 3. Verify WebSocket live stream connects and responds to ping
        import websockets
        async with websockets.connect(f"ws://127.0.0.1:{api_port}/ws?token={cfg.api_token}") as ws:
            init_msg = json.loads(await ws.recv())
            assert init_msg["type"] == "snapshot"
            await ws.send(json.dumps({"action": "ping", "reqId": "ws1"}))
            pong = json.loads(await ws.recv())
            while pong.get("type") != "pong":
                pong = json.loads(await ws.recv())
            assert pong["reqId"] == "ws1"

        # 4. Verify confirm_dialog UI callback event + /confirm + PATCH endpoints
        popup_events = []
        mgr.register_ui_callback(lambda ev, dl: popup_events.append((ev, dl["id"])))
        pending_dl = await mgr.add_download(
            url=f"{http_srv.base_url}/rfc5987",
            filename="confirm-test.bin",
            confirm_dialog=True,
        )
        assert pending_dl.status == "pending_confirm"
        assert ("file_info", pending_dl.id) in popup_events

        patch_req = urllib.request.Request(
            f"http://127.0.0.1:{api_port}/api/downloads/{pending_dl.id}",
            data=json.dumps({"description": "Spec test note"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-FluxGet-Token": cfg.api_token},
            method="PATCH",
        )
        with urllib.request.urlopen(patch_req, timeout=3) as r:
            assert r.status == 200
            patched = json.loads(r.read().decode("utf-8"))["download"]
            assert patched["description"] == "Spec test note"

        conf_req = urllib.request.Request(
            f"http://127.0.0.1:{api_port}/api/downloads/{pending_dl.id}/confirm",
            data=json.dumps({"start_now": True, "filename": "confirmed.bin"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-FluxGet-Token": cfg.api_token},
            method="POST",
        )
        with urllib.request.urlopen(conf_req, timeout=3) as r:
            assert r.status == 200
            confirmed = json.loads(r.read().decode("utf-8"))["download"]
            assert confirmed["filename"] == "confirmed.bin"
            assert confirmed["status"] in ("queued", "probing", "downloading", "completed")
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        await http_srv.stop()
