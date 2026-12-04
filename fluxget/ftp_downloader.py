"""FTP and FTPS download engine with PASV, REST resume, throttling, and retries."""

from __future__ import annotations

import asyncio
import ftplib
import inspect
import socket
import threading
import time
from pathlib import Path
from typing import Awaitable, Callable, Optional, Tuple
from urllib.parse import unquote, urlparse

from .categorizer import categorize_file, infer_filename, resolve_destination_path
from .config import FluxConfig
from .downloader import _atomic_move, _sleep_interruptible
from .limiter import BandwidthLimiter, QuotaExceededError
from .models import DownloadRecord
from .store import FluxStore

ProgressCallback = Optional[Callable[[DownloadRecord], Awaitable[None] | None]]

_CHUNK_SIZE = 65536


class FtpDownloader:
    """FTP/FTPS download engine running ftplib in an executor with async throttling."""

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

    def _resolve_paths(self, dl: DownloadRecord) -> Tuple[Path, bool]:
        dl.filename = infer_filename(
            dl.final_url or dl.url,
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

        loop = asyncio.get_running_loop()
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

        Path(self._cfg.temp_dir).mkdir(parents=True, exist_ok=True)
        temp_path = Path(dl.temp_path) if dl.temp_path else (Path(self._cfg.temp_dir) / f"{dl.id}.fluxpart")
        dl.temp_path = str(temp_path)

        if not dl.final_path:
            final_path, should_skip = self._resolve_paths(dl)
            if should_skip:
                dl.status = "completed"
                dl.completed_at = time.time()
                self._store.save_download(dl)
                await self._emit_progress(dl)
                stop_event.set()
                await asyncio.gather(watch_task, return_exceptions=True)
                return

        dl.status = "probing"
        dl.error_message = ""
        dl.speed_bps = 0.0
        dl.eta_seconds = None
        self._store.save_download(dl)
        await self._emit_progress(dl)

        state_lock = threading.Lock()
        shared = {
            "downloaded": int(temp_path.stat().st_size) if temp_path.exists() else 0,
            "total": dl.total_bytes,
            "downloading": False,
        }

        async def _progress_loop() -> None:
            last_time = time.monotonic()
            with state_lock:
                last_bytes = shared["downloaded"]
            speed_ema = 0.0
            try:
                while not abort_event.is_set():
                    await _sleep_interruptible(0.2, abort_event)
                    if abort_event.is_set():
                        break
                    with state_lock:
                        cur_bytes = shared["downloaded"]
                        cur_total = shared["total"]
                        is_dl = shared["downloading"]
                    if not is_dl:
                        continue
                    now = time.monotonic()
                    dt = max(1e-6, now - last_time)
                    inst_speed = max(0.0, (cur_bytes - last_bytes) / dt)
                    speed_ema = inst_speed if speed_ema <= 0 else (0.35 * inst_speed + 0.65 * speed_ema)
                    last_time = now
                    last_bytes = cur_bytes

                    dl.status = "downloading"
                    dl.total_bytes = cur_total
                    dl.downloaded_bytes = cur_bytes
                    dl.speed_bps = speed_ema
                    dl.eta_seconds = (
                        max(0.0, (cur_total - cur_bytes) / speed_ema)
                        if cur_total > 0 and speed_ema > 0
                        else None
                    )
                    self._store.update_download_progress(dl.id, cur_bytes, [])
                    await self._emit_progress(dl)
            except asyncio.CancelledError:
                pass

        def _ftp_transfer_sync() -> str:
            """Execute one FTP/FTPS transfer attempt in an executor thread.

            Returns: "completed" | "paused" | "cancelled" | "quota"
            """
            parsed = urlparse(dl.final_url or dl.url)
            scheme = parsed.scheme.lower()
            host = parsed.hostname or ""
            port = parsed.port or 21
            username = unquote(parsed.username) if parsed.username else "anonymous"
            password = unquote(parsed.password) if parsed.password else "anonymous@"
            remote_path = unquote(parsed.path) or "/"

            ftp = ftplib.FTP_TLS() if scheme == "ftps" else ftplib.FTP()
            conn: Optional[socket.socket] = None
            fh = None
            try:
                ftp.connect(host, port, timeout=30)
                ftp.login(username, password)
                if isinstance(ftp, ftplib.FTP_TLS):
                    ftp.prot_p()
                ftp.set_pasv(True)
                ftp.voidcmd("TYPE I")

                try:
                    remote_size = ftp.size(remote_path)
                    total_size = int(remote_size) if remote_size is not None else -1
                except ftplib.all_errors:
                    total_size = -1

                offset = temp_path.stat().st_size if temp_path.exists() else 0
                if total_size >= 0 and offset > total_size:
                    offset = 0

                dl.supports_range = True
                with state_lock:
                    shared["total"] = total_size
                    shared["downloaded"] = offset
                    shared["downloading"] = True

                if total_size >= 0 and offset == total_size:
                    return "completed"

                cmd = f"RETR {remote_path}"
                if offset > 0:
                    try:
                        conn = ftp.transfercmd(cmd, rest=offset)
                    except ftplib.error_perm:
                        offset = 0
                        with state_lock:
                            shared["downloaded"] = 0
                        conn = ftp.transfercmd(cmd)
                else:
                    conn = ftp.transfercmd(cmd)

                conn.settimeout(0.5)
                mode = "ab" if offset > 0 else "wb"
                fh = open(temp_path, mode)
                if offset > 0:
                    fh.seek(offset)

                downloaded = offset
                while True:
                    if cancel_event.is_set():
                        return "cancelled"
                    if pause_event.is_set() or abort_event.is_set():
                        return "paused"

                    try:
                        chunk = conn.recv(_CHUNK_SIZE)
                    except socket.timeout:
                        continue

                    if not chunk:
                        break

                    try:
                        fut = asyncio.run_coroutine_threadsafe(
                            self._limiter.acquire(
                                len(chunk),
                                per_download_bps=dl.speed_limit_bps,
                                cancel_event=abort_event,
                                download_id=dl.id,
                            ),
                            loop,
                        )
                        fut.result()
                    except QuotaExceededError:
                        return "quota"

                    if cancel_event.is_set():
                        return "cancelled"
                    if pause_event.is_set() or abort_event.is_set():
                        return "paused"

                    fh.write(chunk)
                    downloaded += len(chunk)
                    with state_lock:
                        shared["downloaded"] = downloaded

                fh.close()
                fh = None
                conn.close()
                conn = None

                try:
                    ftp.voidresp()
                except ftplib.all_errors:
                    if total_size > 0 and downloaded < total_size:
                        raise

                if total_size > 0 and downloaded < total_size:
                    raise ConnectionError(f"Incomplete FTP transfer ({downloaded}/{total_size} bytes)")

                return "completed"
            finally:
                if fh is not None and not fh.closed:
                    fh.close()
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                try:
                    ftp.close()
                except Exception:
                    pass

        progress_task = asyncio.create_task(_progress_loop())
        try:
            outcome = "error"
            last_error = ""
            for attempt in range(self._cfg.retry_max + 1):
                if cancel_event.is_set():
                    outcome = "cancelled"
                    break
                if pause_event.is_set():
                    outcome = "paused"
                    break

                try:
                    outcome = await loop.run_in_executor(None, _ftp_transfer_sync)
                    break
                except ftplib.error_perm as exc:
                    msg = str(exc)
                    # Permanent errors (e.g. 530 login failed, 550 file unavailable) should not retry blindly.
                    last_error = msg
                    outcome = "error"
                    break
                except (*ftplib.all_errors, TimeoutError, ConnectionError) as exc:
                    last_error = str(exc) or type(exc).__name__
                    if cancel_event.is_set():
                        outcome = "cancelled"
                        break
                    if pause_event.is_set():
                        outcome = "paused"
                        break
                    if attempt >= self._cfg.retry_max:
                        outcome = "error"
                        break
                    await _sleep_interruptible(self._cfg.retry_backoff_base * (2 ** attempt), abort_event)

            with state_lock:
                final_downloaded = shared["downloaded"]
                final_total = shared["total"]

            dl.downloaded_bytes = final_downloaded
            if final_total >= 0:
                dl.total_bytes = final_total
            dl.speed_bps = 0.0
            dl.eta_seconds = None

            if outcome == "completed":
                _atomic_move(temp_path, Path(dl.final_path))
                if dl.total_bytes < 0:
                    dl.total_bytes = final_downloaded
                dl.status = "completed"
                dl.completed_at = time.time()
                self._store.save_download(dl)
                await self._emit_progress(dl)
            elif outcome == "quota":
                dl.status = "paused"
                dl.error_message = "Hourly bandwidth quota reached"
                self._store.save_download(dl)
                await self._emit_progress(dl)
            elif outcome == "paused":
                dl.status = "paused"
                self._store.save_download(dl)
                await self._emit_progress(dl)
            elif outcome == "cancelled":
                self._store.save_download(dl)
            else:
                dl.status = "error"
                dl.error_message = last_error or "FTP transfer failed"
                self._store.save_download(dl)
                await self._emit_progress(dl)
        finally:
            stop_event.set()
            if not progress_task.done():
                progress_task.cancel()
            if not watch_task.done():
                watch_task.cancel()
            await asyncio.gather(progress_task, watch_task, return_exceptions=True)
            self._limiter.release_download_bucket(dl.id)
