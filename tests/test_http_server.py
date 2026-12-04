"""Reusable local aiohttp test server for FluxGet automated tests."""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Dict, Optional, Tuple

from aiohttp import web

from fluxget.config import find_ffmpeg


def make_deterministic_payload(size: int, seed: bytes = b"fluxget-seed") -> bytes:
    """Create a deterministic pseudo-random byte payload of exact size."""
    out = bytearray()
    counter = 0
    while len(out) < size:
        h = hashlib.sha256(seed + counter.to_bytes(4, "little")).digest()
        out.extend(h)
        counter += 1
    return bytes(out[:size])


class LocalTestHttpServer:
    """In-process aiohttp server supporting Range/206, throttling, drops, 403 expiry, auth checks, HLS, and DASH."""

    def __init__(self) -> None:
        self.app = web.Application()
        self.runner: Optional[web.AppRunner] = None
        self.site: Optional[web.TCPSite] = None
        self.port: int = 0
        self.base_url: str = ""

        self.payload_4mb = make_deterministic_payload(4 * 1024 * 1024, b"4mb")
        self.payload_4mb_sha256 = hashlib.sha256(self.payload_4mb).hexdigest()

        self.payload_1mb = make_deterministic_payload(1024 * 1024, b"1mb")
        self.payload_1mb_sha256 = hashlib.sha256(self.payload_1mb).hexdigest()

        self.drop_counter: int = 0
        self.expired_bytes_served: int = 0
        self.range_requests_seen: int = 0
        self.if_range_headers_seen: list[str] = []
        self.last_auth_headers: Dict[str, str] = {}
        self.media_dir = Path(tempfile.mkdtemp(prefix="fluxget_test_media_"))

        self._setup_routes()

    def _setup_routes(self) -> None:
        self.app.router.add_get("/ranged-throttled", self.handle_ranged_throttled)
        self.app.router.add_get("/no-range", self.handle_no_range)
        self.app.router.add_get("/chunked-no-length", self.handle_chunked_no_length)
        self.app.router.add_get("/drop-twice", self.handle_drop_twice)
        self.app.router.add_get("/expired-old", self.handle_expired_old)
        self.app.router.add_get("/expired-fresh", self.handle_expired_fresh)
        self.app.router.add_get("/auth-echo", self.handle_auth_echo)
        self.app.router.add_get("/rfc5987", self.handle_rfc5987)
        self.app.router.add_get("/media/{tail:.*}", self.handle_media_file)

    async def start(self) -> None:
        self._build_synthetic_hls_and_dash()
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await self.site.start()
        sockets = self.site._server.sockets  # type: ignore[union-attr]
        self.port = sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{self.port}"

    async def stop(self) -> None:
        if self.runner:
            await self.runner.cleanup()
        shutil.rmtree(self.media_dir, ignore_errors=True)

    def _build_synthetic_hls_and_dash(self) -> None:
        ffmpeg = find_ffmpeg()
        src_mp4 = self.media_dir / "src.mp4"
        subprocess.run(
            [
                ffmpeg, "-y",
                "-f", "lavfi", "-i", "testsrc=size=320x240:rate=24:duration=2",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=2",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "64k",
                str(src_mp4),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        # HLS master + variant playlist
        hls_dir = self.media_dir / "hls"
        hls_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                ffmpeg, "-y", "-i", str(src_mp4),
                "-c", "copy", "-hls_time", "1", "-hls_list_size", "0",
                "-hls_segment_filename", str(hls_dir / "seg_%03d.ts"),
                str(hls_dir / "v720.m3u8"),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        (hls_dir / "master.m3u8").write_text(
            "#EXTM3U\n"
            "#EXT-X-VERSION:3\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=320x240,CODECS=\"avc1.42e01e,mp4a.40.2\"\n"
            "v720.m3u8\n",
            encoding="utf-8",
        )

        # DASH MPD with separate video + audio fMP4 segments
        dash_dir = self.media_dir / "dash"
        dash_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                ffmpeg, "-y", "-i", str(src_mp4),
                "-map", "0:v:0", "-map", "0:a:0",
                "-c", "copy", "-f", "dash", "-seg_duration", "1",
                "-init_seg_name", "init-$RepresentationID$.m4s",
                "-media_seg_name", "chunk-$RepresentationID$-$Number%05d$.m4s",
                "manifest.mpd",
            ],
            cwd=str(dash_dir),
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def _parse_range(self, req: web.Request, total: int) -> Optional[Tuple[int, int]]:
        rng = req.headers.get("Range")
        if not rng or not rng.startswith("bytes="):
            return None
        spec = rng[6:].split(",")[0].strip()
        start_s, _, end_s = spec.partition("-")
        start = int(start_s) if start_s else 0
        end = int(end_s) if end_s else total - 1
        end = min(end, total - 1)
        return start, end

    async def handle_ranged_throttled(self, req: web.Request) -> web.StreamResponse:
        data = self.payload_4mb
        total = len(data)
        etag = '"flux-4mb-v1"'
        if_range = req.headers.get("If-Range")
        if if_range:
            self.if_range_headers_seen.append(if_range)

        rng = self._parse_range(req, total)
        if rng is None:
            return web.Response(
                body=data,
                headers={
                    "Accept-Ranges": "bytes",
                    "ETag": etag,
                    "Content-Length": str(total),
                    "Content-Type": "application/octet-stream",
                },
            )

        start, end = rng
        self.range_requests_seen += 1
        # Fast probe response for bytes=0-0
        if start == 0 and end == 0:
            return web.Response(
                status=206,
                body=data[0:1],
                headers={
                    "Accept-Ranges": "bytes",
                    "ETag": etag,
                    "Content-Range": f"bytes 0-0/{total}",
                    "Content-Length": "1",
                    "Content-Type": "application/octet-stream",
                },
            )

        resp = web.StreamResponse(
            status=206,
            headers={
                "Accept-Ranges": "bytes",
                "ETag": etag,
                "Content-Range": f"bytes {start}-{end}/{total}",
                "Content-Length": str(end - start + 1),
                "Content-Type": "application/octet-stream",
            },
        )
        await resp.prepare(req)
        pos = start
        chunk_sz = 32768
        while pos <= end:
            nxt = min(pos + chunk_sz, end + 1)
            await resp.write(data[pos:nxt])
            pos = nxt
            await asyncio.sleep(0.008)  # Per-connection throttle so multi-conn splits & accelerates
        await resp.write_eof()
        return resp

    async def handle_no_range(self, req: web.Request) -> web.Response:
        return web.Response(
            status=200,
            body=self.payload_1mb,
            headers={
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(self.payload_1mb)),
            },
        )

    async def handle_chunked_no_length(self, req: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, headers={"Content-Type": "application/octet-stream"})
        await resp.prepare(req)
        data = self.payload_1mb
        for i in range(0, len(data), 65536):
            await resp.write(data[i:i + 65536])
        await resp.write_eof()
        return resp

    async def handle_drop_twice(self, req: web.Request) -> web.StreamResponse:
        data = self.payload_1mb
        total = len(data)
        rng = self._parse_range(req, total)
        if rng is None:
            return web.Response(body=data, headers={"Accept-Ranges": "bytes"})
        start, end = rng
        if start == 0 and end == 0:
            return web.Response(
                status=206,
                body=data[0:1],
                headers={
                    "Accept-Ranges": "bytes",
                    "Content-Range": f"bytes 0-0/{total}",
                    "Content-Length": "1",
                },
            )
        self.drop_counter += 1
        resp = web.StreamResponse(
            status=206,
            headers={
                "Accept-Ranges": "bytes",
                "Content-Range": f"bytes {start}-{end}/{total}",
                "Content-Length": str(end - start + 1),
            },
        )
        await resp.prepare(req)
        # Drop abruptly mid-stream on first 2 requests
        if self.drop_counter <= 2 and (end - start + 1) > 65536:
            await resp.write(data[start:start + 32768])
            if req.transport is not None:
                req.transport.close()
            return resp
        await resp.write(data[start:end + 1])
        await resp.write_eof()
        return resp

    async def handle_expired_old(self, req: web.Request) -> web.StreamResponse:
        data = self.payload_1mb
        total = len(data)
        rng = self._parse_range(req, total)
        if rng is None:
            return web.Response(status=403, text="Link expired")
        start, end = rng
        if start == 0 and end == 0:
            return web.Response(
                status=206,
                body=data[0:1],
                headers={
                    "Accept-Ranges": "bytes",
                    "ETag": '"exp-v1"',
                    "Content-Range": f"bytes 0-0/{total}",
                    "Content-Length": "1",
                },
            )
        if self.expired_bytes_served >= 256 * 1024:
            return web.Response(status=403, text="Token expired")
        # Only let the first worker (start == 0) serve 256 KB; delay secondary workers slightly so bytes land first
        if start > 0:
            await asyncio.sleep(0.15)
            return web.Response(status=403, text="Token expired")
        cutoff = min(end, start + 256 * 1024 - 1)
        resp = web.StreamResponse(
            status=206,
            headers={
                "Accept-Ranges": "bytes",
                "ETag": '"exp-v1"',
                "Content-Range": f"bytes {start}-{end}/{total}",
                "Content-Length": str(end - start + 1),
            },
        )
        await resp.prepare(req)
        pos = start
        while pos <= cutoff:
            nxt = min(pos + 32768, cutoff + 1)
            chunk = data[pos:nxt]
            self.expired_bytes_served += len(chunk)
            await resp.write(chunk)
            pos = nxt
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        if req.transport is not None:
            req.transport.close()
        return resp

    async def handle_expired_fresh(self, req: web.Request) -> web.StreamResponse:
        if req.headers.get("Cookie") != "session=fresh123" or req.headers.get("Authorization") != "Bearer fresh-tok":
            return web.Response(status=403, text="Missing fresh credentials")
        data = self.payload_1mb
        total = len(data)
        rng = self._parse_range(req, total)
        if rng is None:
            return web.Response(body=data, headers={"Accept-Ranges": "bytes", "ETag": '"exp-v1"'})
        start, end = rng
        return web.Response(
            status=206,
            body=data[start:end + 1],
            headers={
                "Accept-Ranges": "bytes",
                "ETag": '"exp-v1"',
                "Content-Range": f"bytes {start}-{end}/{total}",
                "Content-Length": str(end - start + 1),
            },
        )

    async def handle_auth_echo(self, req: web.Request) -> web.Response:
        cookie = req.headers.get("Cookie", "")
        referer = req.headers.get("Referer", "")
        ua = req.headers.get("User-Agent", "")
        auth = req.headers.get("Authorization", "")
        self.last_auth_headers = {
            "Cookie": cookie,
            "Referer": referer,
            "User-Agent": ua,
            "Authorization": auth,
        }
        if cookie != "sid=secret_cookie" or referer != "https://portal.example/page" or ua != "CustomBrowser/9.0" or auth != "Bearer abc123":
            return web.Response(status=403, text="Forbidden")
        data = self.payload_1mb[:128 * 1024]
        total = len(data)
        rng = self._parse_range(req, total)
        if rng is None:
            return web.Response(body=data, headers={"Accept-Ranges": "bytes"})
        start, end = rng
        return web.Response(
            status=206,
            body=data[start:end + 1],
            headers={
                "Accept-Ranges": "bytes",
                "Content-Range": f"bytes {start}-{end}/{total}",
                "Content-Length": str(end - start + 1),
            },
        )

    async def handle_rfc5987(self, req: web.Request) -> web.Response:
        return web.Response(
            body=b"hello rfc5987",
            headers={
                "Content-Type": "application/zip",
                "Content-Disposition": "attachment; filename=\"fallback.zip\"; filename*=UTF-8''Report%20Final%20%282026%29.zip",
            },
        )

    async def handle_media_file(self, req: web.Request) -> web.Response:
        tail = req.match_info["tail"]
        target = (self.media_dir / tail).resolve()
        if not str(target).startswith(str(self.media_dir.resolve())) or not target.is_file():
            return web.Response(status=404, text="Not found")
        ct = "application/octet-stream"
        if target.suffix == ".m3u8":
            ct = "application/vnd.apple.mpegurl"
        elif target.suffix == ".mpd":
            ct = "application/dash+xml"
        elif target.suffix == ".ts":
            ct = "video/mp2t"
        elif target.suffix == ".m4s":
            ct = "video/iso.segment"
        return web.Response(body=target.read_bytes(), content_type=ct)
