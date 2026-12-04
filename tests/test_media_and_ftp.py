"""Tests for non-DRM HLS/DASH parsing, DRM rejection, FFmpeg muxing, and FTP PASV/REST download."""

from __future__ import annotations

import asyncio
import hashlib
import json
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fluxget.config import FluxConfig, find_ffprobe
from fluxget.manager import DownloadManager
from fluxget.media_parser import DRMProtectedStreamError, MediaParser
from fluxget.store import FluxStore
from tests.test_engine import sha256_file, wait_for_status
from tests.test_http_server import LocalTestHttpServer, make_deterministic_payload


class MiniFtpServer:
    """Minimal stdlib FTP server supporting USER, PASS, TYPE I, PASV, SIZE, REST, RETR."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self._stop = False
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self.rest_used = False
        self.drop_first_retr = True

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop = True
        try:
            self.sock.close()
        except Exception:
            pass

    def _serve(self) -> None:
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
                threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()
            except Exception:
                break

    def _handle_client(self, conn: socket.socket) -> None:
        data_sock = None
        rest_offset = 0
        try:
            conn.sendall(b"220 MiniFTP Ready\r\n")
            f = conn.makefile("r", encoding="utf-8", errors="ignore")
            for line in f:
                cmd_line = line.strip()
                if not cmd_line:
                    continue
                parts = cmd_line.split(" ", 1)
                cmd = parts[0].upper()
                arg = parts[1].strip() if len(parts) > 1 else ""
                if cmd == "USER":
                    conn.sendall(b"331 User OK\r\n")
                elif cmd == "PASS":
                    conn.sendall(b"230 Login OK\r\n")
                elif cmd == "TYPE":
                    conn.sendall(b"200 Type set\r\n")
                elif cmd == "SIZE":
                    key = arg.lstrip("/")
                    if key in self.files:
                        conn.sendall(f"213 {len(self.files[key])}\r\n".encode())
                    else:
                        conn.sendall(b"550 Not found\r\n")
                elif cmd == "PASV":
                    if data_sock:
                        try:
                            data_sock.close()
                        except Exception:
                            pass
                    data_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    data_sock.bind(("127.0.0.1", 0))
                    data_sock.listen(1)
                    dport = data_sock.getsockname()[1]
                    p1, p2 = divmod(dport, 256)
                    conn.sendall(f"227 Entering Passive Mode (127,0,0,1,{p1},{p2})\r\n".encode())
                elif cmd == "REST":
                    rest_offset = int(arg)
                    if rest_offset > 0:
                        self.rest_used = True
                    conn.sendall(b"350 Restarting\r\n")
                elif cmd == "RETR":
                    key = arg.lstrip("/")
                    if key not in self.files or data_sock is None:
                        conn.sendall(b"550 Not found\r\n")
                        continue
                    conn.sendall(b"150 Opening data connection\r\n")
                    dconn, _ = data_sock.accept()
                    payload = self.files[key][rest_offset:]
                    if self.drop_first_retr and rest_offset == 0:
                        self.drop_first_retr = False
                        dconn.sendall(payload[:65536])
                        dconn.close()
                        conn.sendall(b"426 Connection closed abruptly\r\n")
                    else:
                        dconn.sendall(payload)
                        dconn.close()
                        conn.sendall(b"226 Transfer complete\r\n")
                    rest_offset = 0
                elif cmd == "QUIT":
                    conn.sendall(b"221 Goodbye\r\n")
                    break
                else:
                    conn.sendall(b"200 OK\r\n")
        except Exception:
            pass
        finally:
            if data_sock:
                try:
                    data_sock.close()
                except Exception:
                    pass
            try:
                conn.close()
            except Exception:
                pass


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FLUXGET_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FLUXGET_DOWNLOAD_DIR", str(tmp_path / "downloads"))
    cfg = FluxConfig.load()
    cfg.retry_backoff_base = 0.05
    cfg.retry_max = 4
    cfg.save()
    return cfg


def probe_media_streams(path: str | Path) -> list[str]:
    ffprobe = find_ffprobe()
    res = subprocess.run(
        [ffprobe, "-v", "error", "-show_streams", "-of", "json", str(path)],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    data = json.loads(res.stdout.decode("utf-8"))
    return [s["codec_type"] for s in data.get("streams", [])]


@pytest.mark.asyncio
async def test_hls_and_dash_download_mux(isolated_env):
    srv = LocalTestHttpServer()
    await srv.start()
    mgr = DownloadManager(cfg=isolated_env, store=FluxStore())
    await mgr.start()
    try:
        hls_url = f"{srv.base_url}/media/hls/master.m3u8"
        hls_variants = await mgr.inspect_media(hls_url)
        assert len(hls_variants) >= 1
        dl_hls = await mgr.add_download(
            url=hls_url,
            filename="hls_output.mp4",
            stream_type="hls",
            stream_meta={"variant_meta": hls_variants[0].meta},
            max_connections=4,
        )
        done_hls = await wait_for_status(mgr, dl_hls.id, {"completed"}, timeout=25.0)
        assert Path(done_hls.final_path).exists()
        assert Path(done_hls.final_path).stat().st_size > 1000
        hls_streams = probe_media_streams(done_hls.final_path)
        assert "video" in hls_streams and "audio" in hls_streams

        dash_url = f"{srv.base_url}/media/dash/manifest.mpd"
        dash_variants = await mgr.inspect_media(dash_url)
        assert len(dash_variants) >= 1
        video_variant = next(v for v in dash_variants if v.has_video)
        dl_dash = await mgr.add_download(
            url=dash_url,
            filename="dash_output.mp4",
            stream_type="dash",
            stream_meta={"variant_meta": video_variant.meta},
            max_connections=4,
        )
        done_dash = await wait_for_status(mgr, dl_dash.id, {"completed"}, timeout=25.0)
        assert Path(done_dash.final_path).exists()
        assert Path(done_dash.final_path).stat().st_size > 1000
        dash_streams = probe_media_streams(done_dash.final_path)
        assert "video" in dash_streams and "audio" in dash_streams
    finally:
        await mgr.shutdown()
        await srv.stop()


@pytest.mark.asyncio
async def test_drm_rejection_guard(tmp_path):
    from aiohttp import web

    async def drm_m3u8(_):
        return web.Response(
            text="#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI=\"skd://fairplay\"\n#EXTINF:2.0,\nseg0.ts\n#EXT-X-ENDLIST\n",
            content_type="application/vnd.apple.mpegurl",
        )

    async def drm_mpd(_):
        return web.Response(
            text=(
                '<?xml version="1.0"?>'
                '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" minBufferTime="PT1S">'
                '<Period><AdaptationSet mimeType="video/mp4">'
                '<ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"/>'
                '<Representation id="1" bandwidth="500000"><BaseURL>v.mp4</BaseURL></Representation>'
                '</AdaptationSet></Period></MPD>'
            ),
            content_type="application/dash+xml",
        )

    app = web.Application()
    app.router.add_get("/drm.m3u8", drm_m3u8)
    app.router.add_get("/drm.mpd", drm_mpd)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    parser = MediaParser()
    try:
        with pytest.raises(DRMProtectedStreamError):
            await parser.inspect_manifest(f"http://127.0.0.1:{port}/drm.m3u8")
        with pytest.raises(DRMProtectedStreamError):
            await parser.inspect_manifest(f"http://127.0.0.1:{port}/drm.mpd")
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_ftp_download_and_rest_resume(isolated_env):
    payload = make_deterministic_payload(512 * 1024, b"ftp-test")
    expected_sha = hashlib.sha256(payload).hexdigest()
    ftp_srv = MiniFtpServer({"archive.bin": payload})
    ftp_srv.start()
    mgr = DownloadManager(cfg=isolated_env, store=FluxStore())
    await mgr.start()
    try:
        dl = await mgr.add_download(
            url=f"ftp://127.0.0.1:{ftp_srv.port}/archive.bin",
            filename="archive.bin",
        )
        done = await wait_for_status(mgr, dl.id, {"completed"}, timeout=15.0)
        assert ftp_srv.rest_used is True
        assert sha256_file(done.final_path) == expected_sha
    finally:
        await mgr.shutdown()
        ftp_srv.stop()
