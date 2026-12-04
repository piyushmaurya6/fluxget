"""Multi-connection HTTP/HTTPS download engine with dynamic segment splitting."""

from __future__ import annotations

import asyncio
import base64
import errno
import inspect
import os
import re
import shutil
import time
from pathlib import Path
from typing import Awaitable, Callable, Dict, Optional, Tuple

import aiohttp

from .categorizer import categorize_file, infer_filename, resolve_destination_path
from .config import FluxConfig
from .limiter import BandwidthLimiter, QuotaExceededError
from .models import DownloadRecord, SegmentRecord
from .segment_scheduler import SegmentScheduler
from .store import FluxStore

ProgressCallback = Optional[Callable[[DownloadRecord], Awaitable[None] | None]]

_CONTENT_RANGE_RE = re.compile(r"bytes\s+\d+-\d+/(\d+|\*)", re.IGNORECASE)
_CONTENT_RANGE_TOTAL_ONLY_RE = re.compile(r"bytes\s+\*/(\d+)", re.IGNORECASE)
_EXPIRED_STATUSES = {401, 403, 404, 410}
_TRANSIENT_STATUSES = {429, 500, 502, 503, 504}
_CHUNK_SIZE = 65536


class _TransientHttpError(Exception):
    def __init__(self, status: int, reason: str = "") -> None:
        super().__init__(f"HTTP {status}: {reason}".strip())
        self.status = status
        self.reason = reason


class _ExpiredHttpError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"Download link expired (HTTP {status}). Use Refresh Address to resume.")
        self.status = status


class _FatalHttpError(Exception):
    def __init__(self, status: int, reason: str = "") -> None:
        super().__init__(f"HTTP {status}: {reason}".strip())
        self.status = status


def _parse_content_range_total(header_val: str) -> int:
    if not header_val:
        return -1
    m = _CONTENT_RANGE_RE.search(header_val)
    if m:
        total_str = m.group(1)
        return int(total_str) if total_str.isdigit() else -1
    m2 = _CONTENT_RANGE_TOTAL_ONLY_RE.search(header_val)
    if m2:
        return int(m2.group(1))
    return -1


def _atomic_move(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(src, dst)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        tmp_dst = dst.with_name(f".{dst.name}.fluxtmp")
        try:
            shutil.copy2(src, tmp_dst)
            os.replace(tmp_dst, dst)
        finally:
            if tmp_dst.exists():
                tmp_dst.unlink(missing_ok=True)
        src.unlink(missing_ok=True)


async def _read_chunk_cancellable(
    stream: aiohttp.StreamReader,
    chunk_size: int,
    abort_event: asyncio.Event,
) -> Optional[bytes]:
    """Read a chunk from aiohttp stream, returning None immediately if abort_event fires."""
    if abort_event.is_set():
        return None
    read_task = asyncio.create_task(stream.read(chunk_size))
    abort_task = asyncio.create_task(abort_event.wait())
    try:
        done, pending = await asyncio.wait(
            {read_task, abort_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for p in pending:
            p.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if abort_task in done and abort_event.is_set():
            return None
        return read_task.result()
    except BaseException:
        for t in (read_task, abort_task):
            if not t.done():
                t.cancel()
        await asyncio.gather(read_task, abort_task, return_exceptions=True)
        raise


async def _sleep_interruptible(seconds: float, abort_event: asyncio.Event) -> None:
    if seconds <= 0 or abort_event.is_set():
        return
    try:
        await asyncio.wait_for(abort_event.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


class HttpDownloader:
    """HTTP/HTTPS download engine supporting segmented range downloads and resume."""

    def __init__(
        self,
        store: FluxStore,
        cfg: FluxConfig,
        limiter: BandwidthLimiter,
        on_progress: ProgressCallback = None,
    ) -> None:
        self._store = store
        self._cfg = cfg
        self._limiter = limiter
        self._on_progress = on_progress

    async def _emit_progress(self, dl: DownloadRecord) -> None:
        if self._on_progress is None:
            return
        res = self._on_progress(dl)
        if inspect.isawaitable(res):
            await res

    @staticmethod
    def _build_headers(dl: DownloadRecord) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        lower_keys: Dict[str, str] = {}
        for k, v in (dl.headers or {}).items():
            kl = k.lower()
            if kl in ("range", "if-range", "accept-encoding"):
                continue
            headers[k] = v
            lower_keys[kl] = k

        if dl.cookies and "cookie" not in lower_keys:
            headers["Cookie"] = dl.cookies
        if dl.referer and "referer" not in lower_keys:
            headers["Referer"] = dl.referer
        if "user-agent" not in lower_keys:
            headers["User-Agent"] = dl.user_agent or "FluxGet/1.0"
        headers["Accept-Encoding"] = "identity"
        return headers

    @staticmethod
    def _decode_body(dl: DownloadRecord) -> Optional[bytes]:
        if dl.method.upper() != "GET" and dl.post_body_b64:
            return base64.b64decode(dl.post_body_b64)
        return None

    def _resolve_paths(
        self,
        dl: DownloadRecord,
        content_disposition: str = "",
    ) -> Tuple[Path, bool]:
        dl.filename = infer_filename(
            dl.final_url or dl.url,
            content_disposition=content_disposition,
            mime_type=dl.mime_type,
            explicit_filename=dl.filename,
        )
        if self._cfg.auto_categorize and (not dl.category or dl.category == "General"):
            dl.category = categorize_file(dl.filename, dl.mime_type, self._cfg)

        if not dl.save_dir:
            if self._cfg.auto_categorize:
                cat_info = self._cfg.categories.get(dl.category, {})
                subdir = str(cat_info.get("subdir", dl.category))
                dl.save_dir = str(Path(self._cfg.download_dir) / subdir) if subdir else self._cfg.download_dir
            else:
                dl.save_dir = self._cfg.download_dir

        policy = dl.collision_policy or self._cfg.default_collision_policy
        final_path, should_skip = resolve_destination_path(dl.save_dir, dl.filename, policy)
        dl.final_path = str(final_path)
        dl.filename = final_path.name
        return final_path, should_skip

    async def run(
        self,
        dl: DownloadRecord,
        pause_event: asyncio.Event,
        cancel_event: asyncio.Event,
    ) -> None:
        if cancel_event.is_set():
            return
        if pause_event.is_set():
            dl.status = "paused"
            dl.speed_bps = 0.0
            dl.eta_seconds = None
            self._store.save_download(dl)
            await self._emit_progress(dl)
            return

        stop_event = asyncio.Event()
        abort_event = asyncio.Event()

        async def _watch_abort() -> None:
            waiters = [
                asyncio.create_task(pause_event.wait()),
                asyncio.create_task(cancel_event.wait()),
                asyncio.create_task(stop_event.wait()),
            ]
            try:
                _, pending = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
                abort_event.set()
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
            except asyncio.CancelledError:
                for t in waiters:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*waiters, return_exceptions=True)

        watch_task = asyncio.create_task(_watch_abort())
        base_headers = self._build_headers(dl)
        body = self._decode_body(dl)
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=60)

        try:
            async with aiohttp.ClientSession(timeout=timeout, auto_decompress=False) as session:
                dl.status = "probing"
                dl.error_message = ""
                dl.speed_bps = 0.0
                dl.eta_seconds = None
                self._store.save_download(dl)
                await self._emit_progress(dl)

                is_resuming = (
                    bool(dl.segments)
                    and dl.supports_range
                    and bool(dl.temp_path)
                    and Path(dl.temp_path).exists()
                    and dl.total_bytes > 0
                )

                if is_resuming:
                    handled = await self._run_resume(
                        session, dl, base_headers, pause_event, cancel_event, stop_event, abort_event
                    )
                    if handled:
                        return

                await self._run_fresh(
                    session, dl, base_headers, body, pause_event, cancel_event, stop_event, abort_event
                )
        finally:
            stop_event.set()
            if not watch_task.done():
                watch_task.cancel()
            await asyncio.gather(watch_task, return_exceptions=True)
            self._limiter.release_download_bucket(dl.id)

    async def _run_resume(
        self,
        session: aiohttp.ClientSession,
        dl: DownloadRecord,
        base_headers: Dict[str, str],
        pause_event: asyncio.Event,
        cancel_event: asyncio.Event,
        stop_event: asyncio.Event,
        abort_event: asyncio.Event,
    ) -> bool:
        """Validate and resume an existing segmented download. Returns True if handled completely."""
        for seg in dl.segments:
            if seg.status != "completed":
                seg.status = "completed" if seg.remaining == 0 else "pending"

        temp_path = Path(dl.temp_path)
        if not dl.final_path:
            self._resolve_paths(dl)

        if all(s.status == "completed" or s.remaining == 0 for s in dl.segments):
            _atomic_move(temp_path, Path(dl.final_path))
            dl.status = "completed"
            dl.downloaded_bytes = dl.total_bytes
            dl.completed_at = time.time()
            dl.speed_bps = 0.0
            dl.eta_seconds = None
            self._store.replace_segments(dl.id, dl.segments)
            self._store.save_download(dl)
            await self._emit_progress(dl)
            return True

        first_seg = next((s for s in sorted(dl.segments, key=lambda x: x.seg_index) if s.remaining > 0), dl.segments[0])
        probe_headers = dict(base_headers)
        probe_headers["Range"] = f"bytes={first_seg.current_byte}-{dl.total_bytes - 1}"
        validator = dl.etag or dl.last_modified
        if validator:
            probe_headers["If-Range"] = validator

        target_url = dl.final_url or dl.url
        for attempt in range(self._cfg.retry_max + 1):
            if abort_event.is_set():
                if pause_event.is_set():
                    dl.status = "paused"
                    self._store.save_download(dl)
                    await self._emit_progress(dl)
                return True
            try:
                async with session.request(dl.method.upper(), target_url, headers=probe_headers) as resp:
                    if resp.status in _EXPIRED_STATUSES:
                        dl.status = "expired"
                        dl.error_message = (
                            f"Download link expired (HTTP {resp.status}). Use Refresh Address to resume."
                        )
                        self._store.save_download(dl)
                        await self._emit_progress(dl)
                        return True

                    if resp.status in _TRANSIENT_STATUSES:
                        raise _TransientHttpError(resp.status, resp.reason or "")

                    if resp.status == 200:
                        # Server ignored Range or If-Range did not match -> reset and stream from 0.
                        dl.segments = []
                        self._store.replace_segments(dl.id, [])
                        dl.downloaded_bytes = 0
                        dl.supports_range = False
                        dl.final_url = str(resp.url)
                        dl.etag = resp.headers.get("ETag", "")
                        dl.last_modified = resp.headers.get("Last-Modified", "")
                        ct = resp.headers.get("Content-Type", "")
                        if ct:
                            dl.mime_type = ct
                        cl = resp.headers.get("Content-Length", "")
                        dl.total_bytes = int(cl) if cl.isdigit() else -1
                        await self._stream_single_response(
                            resp, dl, temp_path, pause_event, cancel_event, abort_event
                        )
                        return True

                    if resp.status == 416:
                        # Range unsatisfiable (file likely changed on server) -> fall back to fresh probe.
                        dl.segments = []
                        self._store.replace_segments(dl.id, [])
                        dl.downloaded_bytes = 0
                        dl.supports_range = False
                        return False

                    if resp.status != 206:
                        raise _FatalHttpError(resp.status, resp.reason or "")

                    dl.final_url = str(resp.url)
                    remote_total = _parse_content_range_total(resp.headers.get("Content-Range", ""))
                    if remote_total > 0 and remote_total != dl.total_bytes:
                        dl.segments = []
                        self._store.replace_segments(dl.id, [])
                        dl.downloaded_bytes = 0
                        return False
                break
            except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError, _TransientHttpError) as exc:
                if abort_event.is_set():
                    break
                if attempt >= self._cfg.retry_max:
                    dl.status = "error"
                    dl.error_message = str(exc) or type(exc).__name__
                    self._store.save_download(dl)
                    await self._emit_progress(dl)
                    return True
                await _sleep_interruptible(self._cfg.retry_backoff_base * (2 ** attempt), abort_event)
            except _FatalHttpError as exc:
                dl.status = "error"
                dl.error_message = str(exc)
                self._store.save_download(dl)
                await self._emit_progress(dl)
                return True

        if abort_event.is_set():
            if pause_event.is_set():
                dl.status = "paused"
                self._store.save_download(dl)
                await self._emit_progress(dl)
            return True

        await self._run_segmented(
            session, dl, base_headers, temp_path, pause_event, cancel_event, stop_event, abort_event
        )
        return True

    async def _run_fresh(
        self,
        session: aiohttp.ClientSession,
        dl: DownloadRecord,
        base_headers: Dict[str, str],
        body: Optional[bytes],
        pause_event: asyncio.Event,
        cancel_event: asyncio.Event,
        stop_event: asyncio.Event,
        abort_event: asyncio.Event,
    ) -> None:
        method = dl.method.upper()
        use_range_probe = method == "GET"
        target_url = dl.final_url or dl.url

        for attempt in range(self._cfg.retry_max + 1):
            if abort_event.is_set():
                if pause_event.is_set():
                    dl.status = "paused"
                    self._store.save_download(dl)
                    await self._emit_progress(dl)
                return

            req_headers = dict(base_headers)
            if use_range_probe:
                req_headers["Range"] = "bytes=0-0"

            try:
                async with session.request(method, target_url, headers=req_headers, data=body) as resp:
                    if resp.status in _EXPIRED_STATUSES:
                        if dl.downloaded_bytes > 0:
                            dl.status = "expired"
                            dl.error_message = (
                                f"Download link expired (HTTP {resp.status}). Use Refresh Address to resume."
                            )
                        else:
                            dl.status = "error"
                            dl.error_message = f"HTTP {resp.status}: {resp.reason or ''}".strip()
                        self._store.save_download(dl)
                        await self._emit_progress(dl)
                        return

                    if resp.status == 416 and use_range_probe:
                        cr = resp.headers.get("Content-Range", "")
                        if _parse_content_range_total(cr) == 0:
                            dl.final_url = str(resp.url)
                            dl.mime_type = resp.headers.get("Content-Type", "") or dl.mime_type
                            final_path, should_skip = self._resolve_paths(
                                dl, resp.headers.get("Content-Disposition", "")
                            )
                            if not should_skip:
                                final_path.parent.mkdir(parents=True, exist_ok=True)
                                final_path.write_bytes(b"")
                            dl.total_bytes = 0
                            dl.downloaded_bytes = 0
                            dl.status = "completed"
                            dl.completed_at = time.time()
                            self._store.save_download(dl)
                            await self._emit_progress(dl)
                            return
                        use_range_probe = False
                        continue

                    if resp.status in _TRANSIENT_STATUSES:
                        raise _TransientHttpError(resp.status, resp.reason or "")

                    if resp.status not in (200, 206):
                        raise _FatalHttpError(resp.status, resp.reason or "")

                    cd = resp.headers.get("Content-Disposition", "")
                    ct = resp.headers.get("Content-Type", "")
                    dl.final_url = str(resp.url)
                    dl.mime_type = ct or dl.mime_type
                    dl.etag = resp.headers.get("ETag", "")
                    dl.last_modified = resp.headers.get("Last-Modified", "")
                    content_range = resp.headers.get("Content-Range", "")
                    content_length = resp.headers.get("Content-Length", "")

                    final_path, should_skip = self._resolve_paths(dl, content_disposition=cd)
                    if should_skip:
                        dl.status = "completed"
                        dl.completed_at = time.time()
                        self._store.save_download(dl)
                        await self._emit_progress(dl)
                        return

                    Path(self._cfg.temp_dir).mkdir(parents=True, exist_ok=True)
                    temp_path = Path(self._cfg.temp_dir) / f"{dl.id}.fluxpart"
                    dl.temp_path = str(temp_path)

                    total_bytes = _parse_content_range_total(content_range) if resp.status == 206 else -1
                    if resp.status == 206 and total_bytes > 0:
                        dl.supports_range = True
                        dl.total_bytes = total_bytes
                        with open(temp_path, "wb") as f:
                            f.truncate(total_bytes)
                        # Close probe response before launching worker connections.
                        break

                    if resp.status == 206 and total_bytes == 0:
                        final_path.parent.mkdir(parents=True, exist_ok=True)
                        final_path.write_bytes(b"")
                        dl.total_bytes = 0
                        dl.downloaded_bytes = 0
                        dl.status = "completed"
                        dl.completed_at = time.time()
                        self._store.save_download(dl)
                        await self._emit_progress(dl)
                        return

                    # 200 OK (or 206 without known total length) -> single-stream directly.
                    dl.supports_range = False
                    dl.total_bytes = int(content_length) if content_length.isdigit() else -1
                    completed = await self._stream_single_response(
                        resp, dl, temp_path, pause_event, cancel_event, abort_event
                    )
                    if completed or abort_event.is_set() or dl.status in ("paused", "completed", "expired", "error"):
                        return
                    raise ConnectionError("Stream interrupted before completion")

            except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError, _TransientHttpError) as exc:
                if abort_event.is_set():
                    if pause_event.is_set():
                        dl.status = "paused"
                        self._store.save_download(dl)
                        await self._emit_progress(dl)
                    return
                if attempt >= self._cfg.retry_max:
                    dl.status = "error"
                    dl.error_message = str(exc) or type(exc).__name__
                    self._store.save_download(dl)
                    await self._emit_progress(dl)
                    return
                await _sleep_interruptible(self._cfg.retry_backoff_base * (2 ** attempt), abort_event)
            except _FatalHttpError as exc:
                dl.status = "error"
                dl.error_message = str(exc)
                self._store.save_download(dl)
                await self._emit_progress(dl)
                return

        if dl.supports_range and dl.total_bytes > 0:
            await self._run_segmented(
                session,
                dl,
                base_headers,
                Path(dl.temp_path),
                pause_event,
                cancel_event,
                stop_event,
                abort_event,
            )

    async def _stream_single_response(
        self,
        resp: aiohttp.ClientResponse,
        dl: DownloadRecord,
        temp_path: Path,
        pause_event: asyncio.Event,
        cancel_event: asyncio.Event,
        abort_event: asyncio.Event,
    ) -> bool:
        """Stream a non-segmented 200 OK response directly to temp_path."""
        temp_path.parent.mkdir(parents=True, exist_ok=True)
        dl.status = "downloading"
        dl.downloaded_bytes = 0
        self._store.save_download(dl)
        await self._emit_progress(dl)

        downloaded = 0
        last_flush = time.monotonic()
        last_bytes = 0
        speed_ema = 0.0
        fh = open(temp_path, "wb")
        try:
            while True:
                if abort_event.is_set():
                    break
                chunk = await _read_chunk_cancellable(resp.content, _CHUNK_SIZE, abort_event)
                if chunk is None:
                    break
                if not chunk:
                    # EOF reached.
                    fh.close()
                    if dl.total_bytes > 0 and downloaded < dl.total_bytes:
                        return False
                    _atomic_move(temp_path, Path(dl.final_path))
                    dl.downloaded_bytes = downloaded
                    if dl.total_bytes < 0:
                        dl.total_bytes = downloaded
                    dl.status = "completed"
                    dl.completed_at = time.time()
                    dl.speed_bps = 0.0
                    dl.eta_seconds = None
                    self._store.save_download(dl)
                    await self._emit_progress(dl)
                    return True

                try:
                    await self._limiter.acquire(
                        len(chunk),
                        per_download_bps=dl.speed_limit_bps,
                        cancel_event=abort_event,
                        download_id=dl.id,
                    )
                except QuotaExceededError:
                    dl.status = "paused"
                    dl.error_message = "Hourly bandwidth quota reached"
                    dl.downloaded_bytes = downloaded
                    dl.speed_bps = 0.0
                    dl.eta_seconds = None
                    self._store.save_download(dl)
                    await self._emit_progress(dl)
                    return False

                if abort_event.is_set():
                    break

                fh.write(chunk)
                downloaded += len(chunk)
                now = time.monotonic()
                dt = now - last_flush
                if dt >= 0.2:
                    inst_speed = (downloaded - last_bytes) / dt
                    speed_ema = inst_speed if speed_ema <= 0 else (0.35 * inst_speed + 0.65 * speed_ema)
                    dl.downloaded_bytes = downloaded
                    dl.speed_bps = speed_ema
                    dl.eta_seconds = (
                        (dl.total_bytes - downloaded) / speed_ema
                        if dl.total_bytes > 0 and speed_ema > 0
                        else None
                    )
                    self._store.update_download_progress(dl.id, downloaded, [])
                    await self._emit_progress(dl)
                    last_flush = now
                    last_bytes = downloaded
        finally:
            if not fh.closed:
                fh.close()

        dl.downloaded_bytes = downloaded
        dl.speed_bps = 0.0
        dl.eta_seconds = None
        if pause_event.is_set():
            dl.status = "paused"
            self._store.save_download(dl)
            await self._emit_progress(dl)
        elif cancel_event.is_set():
            self._store.save_download(dl)
        return False

    async def _run_segmented(
        self,
        session: aiohttp.ClientSession,
        dl: DownloadRecord,
        base_headers: Dict[str, str],
        temp_path: Path,
        pause_event: asyncio.Event,
        cancel_event: asyncio.Event,
        stop_event: asyncio.Event,
        abort_event: asyncio.Event,
    ) -> None:
        scheduler = SegmentScheduler(
            download_id=dl.id,
            total_bytes=dl.total_bytes,
            segments=dl.segments or None,
            min_split_size=self._cfg.min_split_size,
        )
        dl.segments = scheduler.get_segments()
        self._store.replace_segments(dl.id, dl.segments)
        dl.status = "downloading"
        dl.downloaded_bytes = scheduler.total_downloaded()
        self._store.save_download(dl)
        await self._emit_progress(dl)

        max_conn = max(1, dl.max_connections or self._cfg.max_connections_per_download)
        possible_splits = max(1, dl.total_bytes // max(1, self._cfg.min_split_size))
        num_workers = max(1, min(max_conn, possible_splits))

        target_url = dl.final_url or dl.url
        quota_hit = False
        worker_error_status: Optional[str] = None
        worker_error_msg: str = ""
        expired_http_code: Optional[int] = None
        error_lock = asyncio.Lock()

        async def _record_error(status: str, message: str, http_code: Optional[int] = None) -> None:
            nonlocal worker_error_status, worker_error_msg, expired_http_code
            async with error_lock:
                if worker_error_status is None:
                    worker_error_status = status
                    worker_error_msg = message
                if http_code is not None and expired_http_code is None:
                    expired_http_code = http_code
            stop_event.set()

        async def _worker() -> None:
            nonlocal quota_hit
            fh = open(temp_path, "r+b")
            try:
                seg: Optional[SegmentRecord] = await scheduler.claim_next()
                while seg is not None and not abort_event.is_set():
                    attempt = 0
                    while seg is not None and not abort_event.is_set():
                        seg_end = scheduler.get_end_byte(seg.seg_index)
                        if seg.current_byte > seg_end:
                            await scheduler.mark_completed(seg.seg_index)
                            seg = await scheduler.claim_next()
                            break

                        req_headers = dict(base_headers)
                        # Open-to-EOF range request so stream adoption works without reconnecting.
                        req_headers["Range"] = f"bytes={seg.current_byte}-{dl.total_bytes - 1}"

                        try:
                            async with session.get(target_url, headers=req_headers) as resp:
                                if resp.status in _EXPIRED_STATUSES:
                                    err_status = (
                                        "expired"
                                        if (scheduler.total_downloaded() > 0 or dl.downloaded_bytes > 0)
                                        else "error"
                                    )
                                    msg = (
                                        f"Download link expired (HTTP {resp.status}). Use Refresh Address to resume."
                                        if err_status == "expired"
                                        else f"HTTP {resp.status}: {resp.reason or ''}".strip()
                                    )
                                    await scheduler.mark_paused_or_pending(seg.seg_index)
                                    await _record_error(err_status, msg, http_code=resp.status)
                                    return

                                if resp.status in _TRANSIENT_STATUSES:
                                    raise _TransientHttpError(resp.status, resp.reason or "")

                                if resp.status not in (200, 206):
                                    await scheduler.mark_paused_or_pending(seg.seg_index)
                                    await _record_error("error", f"HTTP {resp.status}: {resp.reason or ''}".strip())
                                    return

                                if resp.status == 200 and seg.current_byte != 0:
                                    await scheduler.mark_paused_or_pending(seg.seg_index)
                                    await _record_error("error", "Server stopped supporting byte-range requests")
                                    return

                                adopted_or_done = False
                                while True:
                                    if abort_event.is_set():
                                        await scheduler.mark_paused_or_pending(seg.seg_index)
                                        return

                                    seg_end = scheduler.get_end_byte(seg.seg_index)
                                    if seg.current_byte > seg_end:
                                        adopted = await scheduler.try_adopt_adjacent(seg)
                                        if adopted is not None:
                                            seg = adopted
                                            continue
                                        await scheduler.mark_completed(seg.seg_index)
                                        adopted_or_done = True
                                        break

                                    chunk = await _read_chunk_cancellable(resp.content, _CHUNK_SIZE, abort_event)
                                    if chunk is None:
                                        await scheduler.mark_paused_or_pending(seg.seg_index)
                                        return

                                    if not chunk:
                                        seg_end = scheduler.get_end_byte(seg.seg_index)
                                        if seg.current_byte <= seg_end:
                                            raise ConnectionError("Unexpected EOF before segment end")
                                        adopted = await scheduler.try_adopt_adjacent(seg)
                                        if adopted is not None:
                                            seg = adopted
                                            continue
                                        await scheduler.mark_completed(seg.seg_index)
                                        adopted_or_done = True
                                        break

                                    # Re-check end_byte after awaiting network I/O in case another worker split us.
                                    seg_end = scheduler.get_end_byte(seg.seg_index)
                                    if seg.current_byte > seg_end:
                                        adopted = await scheduler.try_adopt_adjacent(seg)
                                        if adopted is not None:
                                            seg = adopted
                                            seg_end = scheduler.get_end_byte(seg.seg_index)
                                        else:
                                            await scheduler.mark_completed(seg.seg_index)
                                            adopted_or_done = True
                                            break

                                    max_allowed = seg_end - seg.current_byte + 1
                                    reached_end = False
                                    if len(chunk) >= max_allowed:
                                        chunk = chunk[:max_allowed]
                                        reached_end = True

                                    try:
                                        await self._limiter.acquire(
                                            len(chunk),
                                            per_download_bps=dl.speed_limit_bps,
                                            cancel_event=abort_event,
                                            download_id=dl.id,
                                        )
                                    except QuotaExceededError:
                                        quota_hit = True
                                        await scheduler.mark_paused_or_pending(seg.seg_index)
                                        stop_event.set()
                                        return

                                    if abort_event.is_set():
                                        await scheduler.mark_paused_or_pending(seg.seg_index)
                                        return

                                    fh.seek(seg.current_byte)
                                    fh.write(chunk)
                                    seg.current_byte += len(chunk)
                                    dl.downloaded_bytes = scheduler.total_downloaded()
                                    attempt = 0

                                    if reached_end:
                                        adopted = await scheduler.try_adopt_adjacent(seg)
                                        if adopted is not None:
                                            seg = adopted
                                            continue
                                        await scheduler.mark_completed(seg.seg_index)
                                        adopted_or_done = True
                                        break

                                if adopted_or_done:
                                    seg = await scheduler.claim_next()
                                    break

                        except (
                            aiohttp.ClientError,
                            asyncio.TimeoutError,
                            ConnectionError,
                            _TransientHttpError,
                        ) as exc:
                            if abort_event.is_set():
                                await scheduler.mark_paused_or_pending(seg.seg_index)
                                return
                            attempt += 1
                            if attempt > self._cfg.retry_max:
                                await scheduler.mark_paused_or_pending(seg.seg_index)
                                await _record_error("error", str(exc) or type(exc).__name__)
                                return
                            backoff = self._cfg.retry_backoff_base * (2 ** (attempt - 1))
                            await _sleep_interruptible(backoff, abort_event)

                    if abort_event.is_set() and seg is not None:
                        await scheduler.mark_paused_or_pending(seg.seg_index)
                        return
            finally:
                fh.close()

        async def _progress_loop() -> None:
            last_time = time.monotonic()
            last_downloaded = scheduler.total_downloaded()
            speed_ema = 0.0
            try:
                while not abort_event.is_set():
                    await _sleep_interruptible(0.2, abort_event)
                    if abort_event.is_set():
                        break
                    now = time.monotonic()
                    dt = max(1e-6, now - last_time)
                    downloaded = scheduler.total_downloaded()
                    inst_speed = max(0.0, (downloaded - last_downloaded) / dt)
                    speed_ema = inst_speed if speed_ema <= 0 else (0.35 * inst_speed + 0.65 * speed_ema)
                    last_time = now
                    last_downloaded = downloaded

                    segs = scheduler.get_segments()
                    dl.segments = segs
                    dl.downloaded_bytes = downloaded
                    dl.speed_bps = speed_ema
                    dl.eta_seconds = (
                        max(0.0, (dl.total_bytes - downloaded) / speed_ema)
                        if dl.total_bytes > 0 and speed_ema > 0
                        else None
                    )
                    if any(s.id is None for s in segs):
                        self._store.replace_segments(dl.id, segs)
                    else:
                        self._store.update_download_progress(dl.id, downloaded, segs)
                    await self._emit_progress(dl)
            except asyncio.CancelledError:
                pass

        progress_task = asyncio.create_task(_progress_loop())
        workers = [asyncio.create_task(_worker()) for _ in range(num_workers)]
        try:
            await asyncio.gather(*workers)
        finally:
            stop_event.set()
            if not progress_task.done():
                progress_task.cancel()
            await asyncio.gather(progress_task, return_exceptions=True)

        dl.segments = scheduler.get_segments()
        dl.downloaded_bytes = scheduler.total_downloaded()
        dl.speed_bps = 0.0
        dl.eta_seconds = None

        if quota_hit:
            dl.status = "paused"
            dl.error_message = "Hourly bandwidth quota reached"
            self._store.replace_segments(dl.id, dl.segments)
            self._store.save_download(dl)
            await self._emit_progress(dl)
        elif cancel_event.is_set():
            self._store.replace_segments(dl.id, dl.segments)
            self._store.save_download(dl)
        elif pause_event.is_set():
            dl.status = "paused"
            self._store.replace_segments(dl.id, dl.segments)
            self._store.save_download(dl)
            await self._emit_progress(dl)
        elif worker_error_status is not None:
            if expired_http_code is not None and dl.downloaded_bytes > 0:
                dl.status = "expired"
                dl.error_message = (
                    f"Download link expired (HTTP {expired_http_code}). Use Refresh Address to resume."
                )
            else:
                dl.status = worker_error_status
                dl.error_message = worker_error_msg
            self._store.replace_segments(dl.id, dl.segments)
            self._store.save_download(dl)
            await self._emit_progress(dl)
        elif scheduler.is_all_completed():
            _atomic_move(temp_path, Path(dl.final_path))
            dl.status = "completed"
            dl.downloaded_bytes = dl.total_bytes
            dl.completed_at = time.time()
            self._store.replace_segments(dl.id, dl.segments)
            self._store.save_download(dl)
            await self._emit_progress(dl)
        else:
            dl.status = "error"
            dl.error_message = dl.error_message or "Download did not complete all segments"
            self._store.replace_segments(dl.id, dl.segments)
            self._store.save_download(dl)
            await self._emit_progress(dl)
