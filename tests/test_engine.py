"""Tests for dynamic segmentation, Range fallback, pause/resume, drop recovery, URL refresh, auth headers, and speed/quota limits."""

from __future__ import annotations

import asyncio
import hashlib
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fluxget.config import FluxConfig
from fluxget.manager import DownloadManager
from fluxget.store import FluxStore
from tests.test_http_server import LocalTestHttpServer


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


async def wait_for_status(mgr: DownloadManager, dl_id: str, targets: set[str], timeout: float = 20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        dl = mgr.get_download(dl_id)
        if dl and dl.status in targets:
            return dl
        await asyncio.sleep(0.08)
    dl = mgr.get_download(dl_id)
    raise AssertionError(f"Timed out waiting for {targets}; current status={dl.status if dl else None}, err={dl.error_message if dl else None}")


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    dl_dir = tmp_path / "downloads"
    monkeypatch.setenv("FLUXGET_DATA_DIR", str(data_dir))
    monkeypatch.setenv("FLUXGET_DOWNLOAD_DIR", str(dl_dir))
    cfg = FluxConfig.load()
    cfg.retry_backoff_base = 0.05
    cfg.retry_max = 4
    cfg.min_split_size = 128 * 1024
    cfg.save()
    return cfg


@pytest.mark.asyncio
async def test_dynamic_multiconn_segmentation(isolated_env):
    srv = LocalTestHttpServer()
    await srv.start()
    mgr = DownloadManager(cfg=isolated_env, store=FluxStore())
    await mgr.start()
    try:
        dl = await mgr.add_download(
            url=f"{srv.base_url}/ranged-throttled",
            filename="big4mb.bin",
            max_connections=6,
        )
        done = await wait_for_status(mgr, dl.id, {"completed"}, timeout=25.0)
        assert done.supports_range is True
        assert done.total_bytes == len(srv.payload_4mb)
        assert len(done.segments) >= 4, f"Expected dynamic splitting >= 4 segments, got {len(done.segments)}"
        assert sha256_file(done.final_path) == srv.payload_4mb_sha256
    finally:
        await mgr.shutdown()
        await srv.stop()


@pytest.mark.asyncio
async def test_range_fallback_200_and_chunked(isolated_env):
    srv = LocalTestHttpServer()
    await srv.start()
    mgr = DownloadManager(cfg=isolated_env, store=FluxStore())
    await mgr.start()
    try:
        dl1 = await mgr.add_download(url=f"{srv.base_url}/no-range", filename="norange.bin", max_connections=4)
        dl2 = await mgr.add_download(url=f"{srv.base_url}/chunked-no-length", filename="chunked.bin", max_connections=4)
        done1 = await wait_for_status(mgr, dl1.id, {"completed"}, timeout=15.0)
        done2 = await wait_for_status(mgr, dl2.id, {"completed"}, timeout=15.0)
        assert done1.supports_range is False
        assert sha256_file(done1.final_path) == srv.payload_1mb_sha256
        assert sha256_file(done2.final_path) == srv.payload_1mb_sha256
    finally:
        await mgr.shutdown()
        await srv.stop()


@pytest.mark.asyncio
async def test_pause_restart_resume_and_if_range(isolated_env):
    srv = LocalTestHttpServer()
    await srv.start()
    mgr1 = DownloadManager(cfg=isolated_env, store=FluxStore())
    await mgr1.start()
    dl_id = ""
    try:
        dl = await mgr1.add_download(
            url=f"{srv.base_url}/ranged-throttled",
            filename="paused4mb.bin",
            max_connections=4,
        )
        dl_id = dl.id
        # Let some bytes download
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            cur = mgr1.get_download(dl_id)
            if cur and cur.downloaded_bytes >= 256 * 1024:
                break
            await asyncio.sleep(0.05)
        paused = await mgr1.pause_download(dl_id)
        await wait_for_status(mgr1, dl_id, {"paused"}, timeout=5.0)
        paused = mgr1.get_download(dl_id)
        assert paused is not None
        assert 0 < paused.downloaded_bytes < len(srv.payload_4mb)
        assert Path(paused.temp_path).exists()
    finally:
        await mgr1.shutdown()

    # Simulate fresh process restart reloading from SQLite
    mgr2 = DownloadManager(cfg=isolated_env, store=FluxStore())
    await mgr2.start()
    try:
        reloaded = mgr2.get_download(dl_id)
        assert reloaded is not None
        assert reloaded.status == "paused"
        assert reloaded.downloaded_bytes > 0
        await mgr2.resume_download(dl_id)
        done = await wait_for_status(mgr2, dl_id, {"completed"}, timeout=25.0)
        assert sha256_file(done.final_path) == srv.payload_4mb_sha256
        assert any(h == '"flux-4mb-v1"' for h in srv.if_range_headers_seen)
    finally:
        await mgr2.shutdown()
        await srv.stop()


@pytest.mark.asyncio
async def test_drop_recovery(isolated_env):
    srv = LocalTestHttpServer()
    await srv.start()
    mgr = DownloadManager(cfg=isolated_env, store=FluxStore())
    await mgr.start()
    try:
        dl = await mgr.add_download(
            url=f"{srv.base_url}/drop-twice",
            filename="dropped1mb.bin",
            max_connections=2,
        )
        done = await wait_for_status(mgr, dl.id, {"completed"}, timeout=15.0)
        assert srv.drop_counter >= 2
        assert sha256_file(done.final_path) == srv.payload_1mb_sha256
    finally:
        await mgr.shutdown()
        await srv.stop()


@pytest.mark.asyncio
async def test_expired_url_and_refresh_address(isolated_env):
    srv = LocalTestHttpServer()
    await srv.start()
    mgr = DownloadManager(cfg=isolated_env, store=FluxStore())
    await mgr.start()
    try:
        dl = await mgr.add_download(
            url=f"{srv.base_url}/expired-old",
            filename="expired1mb.bin",
            max_connections=2,
        )
        exp = await wait_for_status(mgr, dl.id, {"expired"}, timeout=15.0)
        assert exp.downloaded_bytes > 0
        assert Path(exp.temp_path).exists()

        await mgr.refresh_url(
            exp.id,
            new_url=f"{srv.base_url}/expired-fresh",
            cookies="session=fresh123",
            headers={"Authorization": "Bearer fresh-tok"},
        )
        done = await wait_for_status(mgr, exp.id, {"completed"}, timeout=15.0)
        assert sha256_file(done.final_path) == srv.payload_1mb_sha256
    finally:
        await mgr.shutdown()
        await srv.stop()


@pytest.mark.asyncio
async def test_auth_cookie_referer_ua_forwarding(isolated_env):
    srv = LocalTestHttpServer()
    await srv.start()
    mgr = DownloadManager(cfg=isolated_env, store=FluxStore())
    await mgr.start()
    try:
        dl = await mgr.add_download(
            url=f"{srv.base_url}/auth-echo",
            filename="authecho.bin",
            cookies="sid=secret_cookie",
            referer="https://portal.example/page",
            user_agent="CustomBrowser/9.0",
            headers={"Authorization": "Bearer abc123"},
            max_connections=2,
        )
        done = await wait_for_status(mgr, dl.id, {"completed"}, timeout=10.0)
        assert sha256_file(done.final_path) == hashlib.sha256(srv.payload_1mb[:128 * 1024]).hexdigest()
        assert srv.last_auth_headers["Cookie"] == "sid=secret_cookie"
        assert srv.last_auth_headers["Referer"] == "https://portal.example/page"
        assert srv.last_auth_headers["User-Agent"] == "CustomBrowser/9.0"
        assert srv.last_auth_headers["Authorization"] == "Bearer abc123"
    finally:
        await mgr.shutdown()
        await srv.stop()
