"""Tests for speed limits, hourly quota, categorization, RFC 5987, collision policies, queues, and import/export."""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fluxget.categorizer import categorize_file, infer_filename, parse_content_disposition, resolve_destination_path, sanitize_filename
from fluxget.config import FluxConfig
from fluxget.manager import DownloadManager
from fluxget.queue_manager import QueueManager
from fluxget.store import FluxStore
from tests.test_engine import sha256_file, wait_for_status
from tests.test_http_server import LocalTestHttpServer


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FLUXGET_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FLUXGET_DOWNLOAD_DIR", str(tmp_path / "downloads"))
    cfg = FluxConfig.load()
    cfg.retry_backoff_base = 0.05
    cfg.save()
    return cfg


def test_categorization_rfc5987_and_collisions(isolated_env, tmp_path):
    assert parse_content_disposition("attachment; filename*=UTF-8''Report%202026%20%28Final%29.pdf") == "Report 2026 (Final).pdf"
    assert sanitize_filename("CON.txt") == "_CON.txt"
    assert sanitize_filename('bad<>:"|?*name.zip') == "bad_______name.zip"
    assert sanitize_filename(r"C:\folder\sub/name.zip") == "name.zip"

    assert categorize_file("movie.mp4", "", isolated_env) == "Video"
    assert categorize_file("setup.msi", "", isolated_env) == "Programs"
    assert categorize_file("album.flac", "", isolated_env) == "Music"
    assert categorize_file("bundle.7z", "", isolated_env) == "Compressed"
    assert categorize_file("spec.docx", "", isolated_env) == "Documents"
    assert categorize_file("unknown_file", "video/webm", isolated_env) == "Video"

    save_dir = tmp_path / "col"
    save_dir.mkdir()
    (save_dir / "file.zip").write_bytes(b"existing")
    p_ren, skip_ren = resolve_destination_path(str(save_dir), "file.zip", "rename")
    assert not skip_ren and p_ren.name == "file (1).zip"
    p_ovr, skip_ovr = resolve_destination_path(str(save_dir), "file.zip", "overwrite")
    assert not skip_ovr and p_ovr.name == "file.zip"
    _, skip_skp = resolve_destination_path(str(save_dir), "file.zip", "skip")
    assert skip_skp is True


@pytest.mark.asyncio
async def test_speed_limit_and_hourly_quota(isolated_env):
    srv = LocalTestHttpServer()
    await srv.start()
    isolated_env.global_speed_limit_bps = 256 * 1024  # 256 KB/s
    isolated_env.save()
    mgr = DownloadManager(cfg=isolated_env, store=FluxStore())
    await mgr.start()
    try:
        t0 = time.monotonic()
        dl = await mgr.add_download(
            url=f"{srv.base_url}/no-range",  # 1 MB
            filename="throttled1mb.bin",
            max_connections=2,
        )
        done = await wait_for_status(mgr, dl.id, {"completed"}, timeout=20.0)
        elapsed = time.monotonic() - t0
        assert sha256_file(done.final_path) == srv.payload_1mb_sha256
        # At 256 KB/s (with initial burst up to 256 KB or 1s window), 1 MB takes >= 2.0s
        assert elapsed >= 1.8, f"Speed limiter did not throttle sufficiently (elapsed={elapsed:.2f}s)"

        # Now enforce hourly quota cap smaller than 1 MB so next download pauses on quota
        mgr.limiter.set_global_limit(0)
        mgr.limiter.set_hourly_quota(1100 * 1024)  # already used ~1 MB, allow < 100 KB more
        dl2 = await mgr.add_download(
            url=f"{srv.base_url}/no-range",
            filename="quota_hit.bin",
            max_connections=1,
        )
        paused_q = await wait_for_status(mgr, dl2.id, {"paused"}, timeout=10.0)
        assert "quota" in paused_q.error_message.lower()
    finally:
        await mgr.shutdown()
        await srv.stop()


@pytest.mark.asyncio
async def test_queues_scheduler_and_import_export(isolated_env):
    store = FluxStore()
    qm = QueueManager(store)
    q = qm.create_queue("Batch Q", max_concurrent=2, is_running=False)
    assert q.max_concurrent == 2

    # Import .ef2, .txt, .json
    ef2 = "<\nhttps://example.com/a.zip\nreferer: https://example.com/\ncookie: c=1\n>\n<\nhttps://example.com/b.mp4\n>\n"
    parsed_ef2 = qm.import_links(ef2, "ef2")
    assert len(parsed_ef2) == 2
    assert parsed_ef2[0]["referer"] == "https://example.com/"
    assert parsed_ef2[0]["cookies"] == "c=1"

    parsed_txt = qm.import_links("# comment\nhttps://example.com/1.exe\nhttps://example.com/2.pdf\n", "txt")
    assert len(parsed_txt) == 2

    mgr = DownloadManager(cfg=isolated_env, store=store)
    await mgr.start()
    try:
        items = await mgr.add_batch(parsed_ef2, queue_id=q.id, auto_start=False)
        assert len(items) == 2
        exported_ef2 = qm.export_links(items, "ef2")
        assert "https://example.com/a.zip" in exported_ef2
        assert "referer: https://example.com/" in exported_ef2
        exported_json = qm.export_links(items, "json")
        assert "https://example.com/b.mp4" in exported_json
        assert len(qm.import_links(exported_json, "json")) == 2
    finally:
        await mgr.shutdown()
