"""Isolated live FluxGet + local HTTP/HLS/DASH/Video QA sandbox for browser auditing."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import socket
import sys
import tempfile
from pathlib import Path

import uvicorn
from aiohttp import web

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fluxget.config import FluxConfig
from fluxget.manager import DownloadManager
from fluxget.server import create_app
from tests.test_http_server import LocalTestHttpServer


def _pick_free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="fluxget_qa_sandbox_"))
    data_dir = tmp / "data"
    dl_dir = tmp / "downloads"
    os.environ["FLUXGET_DATA_DIR"] = str(data_dir)
    os.environ["FLUXGET_DOWNLOAD_DIR"] = str(dl_dir)

    http_srv = LocalTestHttpServer()

    async def handle_drm_m3u8(_: web.Request) -> web.Response:
        return web.Response(
            text='#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://fairplay"\n#EXTINF:2.0,\nseg0.ts\n#EXT-X-ENDLIST\n',
            content_type="application/vnd.apple.mpegurl",
        )

    async def handle_test_video_page(_: web.Request) -> web.Response:
        html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>FluxGet QA Video Page</title></head>
<body style="background:#111;color:#eee;font-family:sans-serif;padding:32px;">
  <h1>QA Video Player</h1>
  <video id="qa-video" width="640" height="360" controls src="{http_srv.base_url}/media/src.mp4"></video>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    async def handle_favicon(_: web.Request) -> web.Response:
        return web.Response(status=204)

    http_srv.app.router.add_get("/drm.m3u8", handle_drm_m3u8)
    http_srv.app.router.add_get("/test-video-page", handle_test_video_page)
    http_srv.app.router.add_get("/favicon.ico", handle_favicon)
    await http_srv.start()

    app_port = _pick_free_port()
    cfg = FluxConfig.load()
    cfg.port = app_port
    cfg.min_split_size = 128 * 1024
    cfg.retry_backoff_base = 0.05
    cfg.save()

    mgr = DownloadManager(cfg=cfg)
    app = create_app(mgr)
    uv_cfg = uvicorn.Config(app, host="127.0.0.1", port=app_port, log_level="warning", log_config=None, access_log=False)
    server = uvicorn.Server(uv_cfg)
    serve_task = asyncio.create_task(server.serve())

    # Wait briefly for server startup
    for _ in range(50):
        if server.started:
            break
        await asyncio.sleep(0.05)

    info = {
        "app_url": f"http://127.0.0.1:{app_port}",
        "api_token": cfg.api_token,
        "test_http_url": http_srv.base_url,
        "sandbox_dir": str(tmp),
        "urls": {
            "ranged_4mb": f"{http_srv.base_url}/ranged-throttled",
            "no_range_1mb": f"{http_srv.base_url}/no-range",
            "expired_old": f"{http_srv.base_url}/expired-old",
            "expired_fresh": f"{http_srv.base_url}/expired-fresh",
            "hls_master": f"{http_srv.base_url}/media/hls/master.m3u8",
            "dash_mpd": f"{http_srv.base_url}/media/dash/manifest.mpd",
            "drm_m3u8": f"{http_srv.base_url}/drm.m3u8",
            "video_page": f"{http_srv.base_url}/test-video-page",
        },
    }
    print(json.dumps(info), flush=True)

    stop_ev = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, stop_ev.set)
            except NotImplementedError:
                pass

    try:
        while not stop_ev.is_set() and not serve_task.done():
            await asyncio.sleep(0.25)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(serve_task, timeout=5.0)
        except Exception:
            pass
        await http_srv.stop()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
