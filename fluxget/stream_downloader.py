"""Multi-connection adaptive stream downloader (HLS & DASH) with FFmpeg muxing."""

from __future__ import annotations

import asyncio
import inspect
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import aiohttp

from .categorizer import (
    categorize_file,
    infer_filename,
    resolve_destination_path,
    sanitize_filename,
)
from .config import FluxConfig, find_ffmpeg
from .limiter import BandwidthLimiter, QuotaExceededError
from .media_parser import MediaParser
from .models import DownloadRecord, SegmentRecord
from .store import FluxStore

ProgressCallback = Callable[[DownloadRecord], Awaitable[None] | None]


def _concat_files_sync(sources: List[Path], dest: Path) -> None:
    """Concatenate binary segment files sequentially into dest."""
    buf_size = 1024 * 1024
    with open(dest, "wb") as out_f:
        for src in sources:
            if not src.is_file():
                continue
            with open(src, "rb") as in_f:
                while True:
                    chunk = in_f.read(buf_size)
                    if not chunk:
                        break
                    out_f.write(chunk)


def _decrypt_aes128_cbc(data: bytes, key: bytes, iv_hex: str, sequence: int) -> bytes:
    """Decrypt clear-key HLS AES-128-CBC segment payload with PKCS7 unpadding."""
    try:
        from cryptography.hazmat.primitives import padding as sym_padding
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as exc:
        raise RuntimeError(
            "AES-128 HLS decryption requires the 'cryptography' package"
        ) from exc

    if iv_hex:
        cleaned = iv_hex.strip().lower()
        if cleaned.startswith("0x"):
            cleaned = cleaned[2:]
        iv = bytes.fromhex(cleaned.zfill(32))[:16]
    else:
        iv = int(sequence).to_bytes(16, byteorder="big")

    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    decryptor = cipher.decryptor()
    padded = decryptor.update(data) + decryptor.finalize()
    unpadder = sym_padding.PKCS7(128).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


class StreamDownloader:
    """Downloads non-DRM HLS/DASH segments concurrently with pause/resume and FFmpeg muxing."""

    _CHUNK_SIZE = 65536
    _PROGRESS_INTERVAL = 0.25

    def __init__(
        self,
        store: FluxStore,
        cfg: FluxConfig,
        limiter: BandwidthLimiter,
        on_progress: Optional[ProgressCallback] = None,
    ) -> None:
        self.store = store
        self.cfg = cfg
        self.limiter = limiter
        self.on_progress = on_progress
        self.parser = MediaParser()

    async def _emit_progress(self, dl: DownloadRecord) -> None:
        if self.on_progress is None:
            return
        res = self.on_progress(dl)
        if inspect.isawaitable(res):
            await res

    @staticmethod
    async def _watch_stop(
        pause_event: asyncio.Event,
        cancel_event: asyncio.Event,
        stop_event: asyncio.Event,
    ) -> None:
        pause_task = asyncio.create_task(pause_event.wait())
        cancel_task = asyncio.create_task(cancel_event.wait())
        try:
            done, pending = await asyncio.wait(
                {pause_task, cancel_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
            if done:
                stop_event.set()
        except asyncio.CancelledError:
            pause_task.cancel()
            cancel_task.cancel()
            raise

    async def _fetch_binary_to_file(
        self,
        session: aiohttp.ClientSession,
        url: str,
        dest_path: Path,
        byte_range: Optional[Tuple[int, int]],
        dl: DownloadRecord,
        pause_event: asyncio.Event,
        cancel_event: asyncio.Event,
        stop_event: asyncio.Event,
        on_bytes: Optional[Callable[[int], Awaitable[None]]] = None,
        key_info: Optional[Dict[str, Any]] = None,
        key_cache: Optional[Dict[str, bytes]] = None,
    ) -> int:
        """Fetch a single segment or init resource with retries, range support, and rate limiting."""
        tmp_path = dest_path.with_suffix(dest_path.suffix + ".tmp")
        max_attempts = max(1, int(self.cfg.retry_max) + 1)

        for attempt in range(max_attempts):
            if pause_event.is_set() or cancel_event.is_set():
                tmp_path.unlink(missing_ok=True)
                return 0

            req_headers: Dict[str, str] = {}
            expected_len: Optional[int] = None
            if byte_range is not None:
                start_b, end_b = int(byte_range[0]), int(byte_range[1])
                req_headers["Range"] = f"bytes={start_b}-{end_b}"
                expected_len = max(0, end_b - start_b + 1)

            try:
                async with session.get(url, headers=req_headers, allow_redirects=True) as resp:
                    if resp.status >= 500 or resp.status in (408, 429):
                        raise aiohttp.ClientResponseError(
                            resp.request_info,
                            resp.history,
                            status=resp.status,
                            message=f"Transient HTTP {resp.status}",
                        )
                    resp.raise_for_status()

                    need_slice = (
                        byte_range is not None
                        and resp.status == 200
                        and expected_len is not None
                    )

                    if key_info and str(key_info.get("method", "")).upper() == "AES-128":
                        raw_buf = bytearray()
                        async for chunk in resp.content.iter_chunked(self._CHUNK_SIZE):
                            if pause_event.is_set() or cancel_event.is_set():
                                tmp_path.unlink(missing_ok=True)
                                return 0
                            if not chunk:
                                continue
                            await self.limiter.acquire(
                                len(chunk),
                                per_download_bps=dl.speed_limit_bps,
                                cancel_event=stop_event,
                                download_id=dl.id,
                            )
                            if pause_event.is_set() or cancel_event.is_set():
                                tmp_path.unlink(missing_ok=True)
                                return 0
                            raw_buf.extend(chunk)
                            if on_bytes is not None:
                                await on_bytes(len(chunk))

                        payload = bytes(raw_buf)
                        if need_slice and byte_range is not None:
                            payload = payload[int(byte_range[0]) : int(byte_range[1]) + 1]

                        key_uri = str(key_info.get("uri") or "")
                        if key_uri:
                            cache = key_cache if key_cache is not None else {}
                            key_bytes = cache.get(key_uri)
                            if key_bytes is None:
                                async with session.get(key_uri, allow_redirects=True) as kresp:
                                    kresp.raise_for_status()
                                    key_bytes = await kresp.read()
                                cache[key_uri] = key_bytes
                            payload = _decrypt_aes128_cbc(
                                payload,
                                key_bytes,
                                str(key_info.get("iv") or ""),
                                int(key_info.get("sequence") or 0),
                            )
                        tmp_path.write_bytes(payload)
                        os.replace(tmp_path, dest_path)
                        return len(payload)

                    written = 0
                    offset = 0
                    range_start = int(byte_range[0]) if (need_slice and byte_range) else 0
                    range_end = int(byte_range[1]) if (need_slice and byte_range) else -1

                    with open(tmp_path, "wb") as out_f:
                        async for chunk in resp.content.iter_chunked(self._CHUNK_SIZE):
                            if pause_event.is_set() or cancel_event.is_set():
                                out_f.close()
                                tmp_path.unlink(missing_ok=True)
                                return 0
                            if not chunk:
                                continue

                            await self.limiter.acquire(
                                len(chunk),
                                per_download_bps=dl.speed_limit_bps,
                                cancel_event=stop_event,
                                download_id=dl.id,
                            )
                            if pause_event.is_set() or cancel_event.is_set():
                                out_f.close()
                                tmp_path.unlink(missing_ok=True)
                                return 0

                            if need_slice:
                                c_start = offset
                                c_end = offset + len(chunk) - 1
                                offset += len(chunk)
                                ov_start = max(c_start, range_start)
                                ov_end = min(c_end, range_end)
                                if ov_start <= ov_end:
                                    sub = chunk[ov_start - c_start : ov_end - c_start + 1]
                                    out_f.write(sub)
                                    written += len(sub)
                                    if on_bytes is not None:
                                        await on_bytes(len(sub))
                            else:
                                out_f.write(chunk)
                                written += len(chunk)
                                if on_bytes is not None:
                                    await on_bytes(len(chunk))

                    os.replace(tmp_path, dest_path)
                    return written

            except QuotaExceededError:
                tmp_path.unlink(missing_ok=True)
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                tmp_path.unlink(missing_ok=True)
                if attempt + 1 >= max_attempts:
                    raise RuntimeError(
                        f"Failed downloading segment {url}: {exc}"
                    ) from exc
                delay = float(self.cfg.retry_backoff_base) * (2 ** attempt)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                    return 0
                except asyncio.TimeoutError:
                    continue

        return 0

    def _resolve_output_path(self, dl: DownloadRecord) -> Tuple[Path, bool]:
        raw_name = dl.filename or infer_filename(dl.url, mime_type="video/mp4")
        stem, ext = os.path.splitext(raw_name)
        if ext.lower() != ".mp4":
            target_name = sanitize_filename(f"{stem or 'stream'}.mp4")
        else:
            target_name = sanitize_filename(raw_name)

        save_dir = (dl.save_dir or "").strip()
        if not save_dir:
            if self.cfg.auto_categorize:
                cat = categorize_file(target_name, "video/mp4", self.cfg)
                subdir = str(self.cfg.categories.get(cat, {}).get("subdir") or cat)
                save_dir = str(Path(self.cfg.download_dir) / subdir)
            else:
                save_dir = self.cfg.download_dir

        return resolve_destination_path(save_dir, target_name, dl.collision_policy)

    async def _run_ffmpeg_mux(
        self,
        cmd: List[str],
        cancel_event: asyncio.Event,
    ) -> None:
        kwargs: Dict[str, Any] = {
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
        comm_task = asyncio.create_task(proc.communicate())
        cancel_task = asyncio.create_task(cancel_event.wait())
        try:
            done, _ = await asyncio.wait(
                {comm_task, cancel_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancel_task in done and not comm_task.done():
                proc.kill()
                await comm_task
                raise asyncio.CancelledError("Muxing cancelled")
            _, stderr = await comm_task
        finally:
            if not cancel_task.done():
                cancel_task.cancel()

        if proc.returncode != 0:
            err_msg = stderr.decode("utf-8", errors="replace")[-600:]
            raise RuntimeError(
                f"FFmpeg muxing failed (exit {proc.returncode}): {err_msg}"
            )

    async def run(
        self,
        dl: DownloadRecord,
        pause_event: asyncio.Event,
        cancel_event: asyncio.Event,
    ) -> None:
        """Download adaptive stream segments concurrently and mux into MP4."""
        stop_event = asyncio.Event()
        if pause_event.is_set() or cancel_event.is_set():
            stop_event.set()
        watcher = asyncio.create_task(
            self._watch_stop(pause_event, cancel_event, stop_event)
        )

        try:
            dl.status = "probing"
            dl.error_message = ""
            self.store.save_download(dl)
            await self._emit_progress(dl)

            if cancel_event.is_set():
                dl.status = "error"
                dl.error_message = "Cancelled"
                dl.speed_bps = 0.0
                dl.eta_seconds = None
                self.store.save_download(dl)
                await self._emit_progress(dl)
                return
            if pause_event.is_set():
                dl.status = "paused"
                dl.speed_bps = 0.0
                dl.eta_seconds = None
                self.store.save_download(dl)
                await self._emit_progress(dl)
                return

            req_headers = self.parser.build_headers(
                headers=dl.headers,
                cookies=dl.cookies,
                user_agent=dl.user_agent,
                referer=dl.referer or dl.page_url,
            )

            plan = dl.stream_meta.get("plan")
            if not isinstance(plan, dict) or (
                "video_segments" not in plan and "audio_segments" not in plan
            ):
                plan = await self.parser.resolve_stream_plan(
                    url=dl.url,
                    stream_type=dl.stream_type,
                    variant_meta=dl.stream_meta,
                    headers=req_headers,
                    cookies=dl.cookies,
                    user_agent=dl.user_agent,
                )
                dl.stream_meta["plan"] = plan
                self.store.save_download(dl)

            is_fmp4 = bool(plan.get("is_fmp4", False))
            video_init: Optional[Dict[str, Any]] = plan.get("video_init")
            audio_init: Optional[Dict[str, Any]] = plan.get("audio_init")
            video_segments: List[Dict[str, Any]] = list(plan.get("video_segments") or [])
            audio_segments: List[Dict[str, Any]] = list(plan.get("audio_segments") or [])

            if not video_segments and not audio_segments:
                raise ValueError("Stream plan contains no downloadable segments")

            seg_dir = Path(self.cfg.temp_dir) / dl.id
            seg_dir.mkdir(parents=True, exist_ok=True)
            dl.temp_path = str(seg_dir)

            # Build flattened segment job table
            tasks_meta: List[Tuple[int, str, Dict[str, Any], Path]] = []
            for i, seg_spec in enumerate(video_segments):
                tasks_meta.append(
                    (i, "video", seg_spec, seg_dir / f"v_{i:06d}.part")
                )
            v_offset = len(video_segments)
            for j, seg_spec in enumerate(audio_segments):
                tasks_meta.append(
                    (v_offset + j, "audio", seg_spec, seg_dir / f"a_{j:06d}.part")
                )

            total_segs = len(tasks_meta)
            initial_bytes = 0
            initial_completed = 0

            if len(dl.segments) == total_segs:
                for idx, _, _, fpath in tasks_meta:
                    seg_rec = dl.segments[idx]
                    if seg_rec.status == "completed" and fpath.is_file() and fpath.stat().st_size > 0:
                        fsize = fpath.stat().st_size
                        seg_rec.start_byte = 0
                        seg_rec.end_byte = max(0, fsize - 1)
                        seg_rec.current_byte = fsize
                        initial_bytes += fsize
                        initial_completed += 1
                    else:
                        seg_rec.status = "pending"
                        seg_rec.current_byte = 0
            else:
                fresh_segs: List[SegmentRecord] = []
                for idx, _, spec, _ in tasks_meta:
                    br = spec.get("byte_range")
                    end_b = (int(br[1]) - int(br[0])) if br else 0
                    fresh_segs.append(
                        SegmentRecord(
                            id=None,
                            download_id=dl.id,
                            seg_index=idx,
                            start_byte=0,
                            end_byte=max(0, end_b),
                            current_byte=0,
                            status="pending",
                        )
                    )
                dl.segments = fresh_segs
                self.store.replace_segments(dl.id, dl.segments)

            v_init_path = seg_dir / "video_init.bin"
            a_init_path = seg_dir / "audio_init.bin"
            if video_init and v_init_path.is_file():
                initial_bytes += v_init_path.stat().st_size
            if audio_init and a_init_path.is_file():
                initial_bytes += a_init_path.stat().st_size

            dl.downloaded_bytes = initial_bytes
            dl.status = "downloading"
            self.store.save_download(dl)
            await self._emit_progress(dl)

            progress_lock = asyncio.Lock()
            state = {
                "bytes": initial_bytes,
                "window_bytes": 0,
                "window_start": time.monotonic(),
                "last_emit": time.monotonic(),
                "completed_segs": initial_completed,
            }
            key_cache: Dict[str, bytes] = {}
            explicit_total = int(dl.total_bytes) if dl.total_bytes and dl.total_bytes > 0 else 0

            async def _record_bytes(delta: int, seg_rec: Optional[SegmentRecord] = None) -> None:
                if delta <= 0:
                    return
                should_emit = False
                async with progress_lock:
                    state["bytes"] += delta
                    state["window_bytes"] += delta
                    if seg_rec is not None:
                        seg_rec.current_byte += delta
                    dl.downloaded_bytes = state["bytes"]

                    now = time.monotonic()
                    if (now - state["last_emit"]) >= self._PROGRESS_INTERVAL:
                        dt = max(0.05, now - state["window_start"])
                        inst_speed = state["window_bytes"] / dt
                        if dl.speed_bps > 0:
                            dl.speed_bps = 0.35 * inst_speed + 0.65 * dl.speed_bps
                        else:
                            dl.speed_bps = inst_speed
                        state["window_bytes"] = 0
                        state["window_start"] = now
                        state["last_emit"] = now

                        if explicit_total > 0:
                            dl.total_bytes = max(explicit_total, dl.downloaded_bytes)
                        elif state["completed_segs"] > 0:
                            avg = dl.downloaded_bytes / state["completed_segs"]
                            dl.total_bytes = max(dl.downloaded_bytes, int(avg * total_segs))

                        if dl.total_bytes > dl.downloaded_bytes and dl.speed_bps > 0:
                            dl.eta_seconds = (dl.total_bytes - dl.downloaded_bytes) / dl.speed_bps
                        else:
                            dl.eta_seconds = None

                        self.store.update_download_progress(
                            dl.id, dl.downloaded_bytes, dl.segments
                        )
                        should_emit = True

                if should_emit:
                    await self._emit_progress(dl)

            timeout = aiohttp.ClientTimeout(total=None, connect=20, sock_read=30)
            connector = aiohttp.TCPConnector(limit=max(4, dl.max_connections * 2))
            async with aiohttp.ClientSession(
                headers=req_headers, timeout=timeout, connector=connector
            ) as session:
                # Download init segments first if missing
                if video_init and not (v_init_path.is_file() and v_init_path.stat().st_size > 0):
                    await self._fetch_binary_to_file(
                        session=session,
                        url=str(video_init["url"]),
                        dest_path=v_init_path,
                        byte_range=video_init.get("byte_range"),
                        dl=dl,
                        pause_event=pause_event,
                        cancel_event=cancel_event,
                        stop_event=stop_event,
                        on_bytes=lambda n: _record_bytes(n, None),
                    )
                if audio_init and not (a_init_path.is_file() and a_init_path.stat().st_size > 0):
                    await self._fetch_binary_to_file(
                        session=session,
                        url=str(audio_init["url"]),
                        dest_path=a_init_path,
                        byte_range=audio_init.get("byte_range"),
                        dl=dl,
                        pause_event=pause_event,
                        cancel_event=cancel_event,
                        stop_event=stop_event,
                        on_bytes=lambda n: _record_bytes(n, None),
                    )

                sem = asyncio.Semaphore(max(1, int(dl.max_connections)))

                async def _worker(idx: int, spec: Dict[str, Any], fpath: Path) -> None:
                    seg_rec = dl.segments[idx]
                    if seg_rec.status == "completed":
                        return
                    async with sem:
                        if pause_event.is_set() or cancel_event.is_set():
                            return
                        seg_rec.status = "active"
                        seg_rec.current_byte = 0
                        nbytes = await self._fetch_binary_to_file(
                            session=session,
                            url=str(spec["url"]),
                            dest_path=fpath,
                            byte_range=spec.get("byte_range"),
                            dl=dl,
                            pause_event=pause_event,
                            cancel_event=cancel_event,
                            stop_event=stop_event,
                            on_bytes=lambda n, sr=seg_rec: _record_bytes(n, sr),
                            key_info=spec.get("key"),
                            key_cache=key_cache,
                        )
                        if pause_event.is_set() or cancel_event.is_set():
                            if seg_rec.status != "completed":
                                seg_rec.status = "pending"
                            return
                        async with progress_lock:
                            seg_rec.start_byte = 0
                            seg_rec.end_byte = max(0, nbytes - 1)
                            seg_rec.current_byte = nbytes
                            seg_rec.status = "completed"
                            state["completed_segs"] += 1

                pending_tasks = [
                    asyncio.create_task(_worker(idx, spec, fpath))
                    for idx, _, spec, fpath in tasks_meta
                    if dl.segments[idx].status != "completed"
                ]
                if pending_tasks:
                    results = await asyncio.gather(*pending_tasks, return_exceptions=True)
                    for res in results:
                        if isinstance(res, BaseException):
                            raise res

            if cancel_event.is_set():
                dl.speed_bps = 0.0
                dl.eta_seconds = None
                dl.status = "error"
                dl.error_message = "Cancelled"
                self.store.update_download_progress(dl.id, dl.downloaded_bytes, dl.segments)
                self.store.save_download(dl)
                await self._emit_progress(dl)
                return

            if pause_event.is_set():
                dl.speed_bps = 0.0
                dl.eta_seconds = None
                dl.status = "paused"
                self.store.update_download_progress(dl.id, dl.downloaded_bytes, dl.segments)
                self.store.save_download(dl)
                await self._emit_progress(dl)
                return

            # Muxing phase
            dl.status = "muxing"
            dl.speed_bps = 0.0
            dl.eta_seconds = 0.0
            self.store.update_download_progress(dl.id, dl.downloaded_bytes, dl.segments)
            self.store.save_download(dl)
            await self._emit_progress(dl)

            final_path, should_skip = self._resolve_output_path(dl)
            if should_skip:
                existing_size = (
                    os.path.getsize(final_path) if final_path.exists() else dl.downloaded_bytes
                )
                dl.final_path = str(final_path)
                dl.filename = final_path.name
                dl.save_dir = str(final_path.parent)
                dl.total_bytes = existing_size
                dl.downloaded_bytes = existing_size
                dl.status = "completed"
                dl.completed_at = time.time()
                shutil.rmtree(seg_dir, ignore_errors=True)
                self.store.save_download(dl)
                await self._emit_progress(dl)
                return

            final_path.parent.mkdir(parents=True, exist_ok=True)
            v_parts = [fpath for _, kind, _, fpath in tasks_meta if kind == "video"]
            a_parts = [fpath for _, kind, _, fpath in tasks_meta if kind == "audio"]

            ffmpeg_bin = find_ffmpeg()
            cmd: List[str] = [ffmpeg_bin, "-y"]

            if not is_fmp4:
                if v_parts:
                    video_all = seg_dir / "video_all.ts"
                    await asyncio.to_thread(_concat_files_sync, v_parts, video_all)
                    cmd.extend(["-i", str(video_all)])
                if a_parts:
                    audio_all = seg_dir / "audio_all.aac"
                    await asyncio.to_thread(_concat_files_sync, a_parts, audio_all)
                    cmd.extend(["-i", str(audio_all)])
            else:
                if v_parts:
                    v_sources = ([v_init_path] if v_init_path.is_file() else []) + v_parts
                    video_track = seg_dir / "video_track.mp4"
                    await asyncio.to_thread(_concat_files_sync, v_sources, video_track)
                    cmd.extend(["-i", str(video_track)])
                if a_parts:
                    a_sources = ([a_init_path] if a_init_path.is_file() else []) + a_parts
                    audio_track = seg_dir / "audio_track.mp4"
                    await asyncio.to_thread(_concat_files_sync, a_sources, audio_track)
                    cmd.extend(["-i", str(audio_track)])

            cmd.extend(["-c", "copy", "-movflags", "+faststart", str(final_path)])
            await self._run_ffmpeg_mux(cmd, cancel_event)

            if not final_path.is_file() or os.path.getsize(final_path) <= 0:
                raise RuntimeError("FFmpeg produced an empty or missing output file")

            final_size = os.path.getsize(final_path)
            dl.final_path = str(final_path)
            dl.filename = final_path.name
            dl.save_dir = str(final_path.parent)
            dl.mime_type = "video/mp4"
            dl.total_bytes = final_size
            dl.downloaded_bytes = final_size
            dl.speed_bps = 0.0
            dl.eta_seconds = 0.0
            dl.status = "completed"
            dl.completed_at = time.time()

            shutil.rmtree(seg_dir, ignore_errors=True)
            self.store.save_download(dl)
            await self._emit_progress(dl)

        except QuotaExceededError as exc:
            dl.status = "paused"
            dl.error_message = str(exc) or "Hourly quota exceeded"
            dl.speed_bps = 0.0
            dl.eta_seconds = None
            self.store.update_download_progress(dl.id, dl.downloaded_bytes, dl.segments)
            self.store.save_download(dl)
            await self._emit_progress(dl)
            raise
        except asyncio.CancelledError:
            if dl.status not in ("completed", "error"):
                dl.status = "paused"
            dl.speed_bps = 0.0
            dl.eta_seconds = None
            self.store.update_download_progress(dl.id, dl.downloaded_bytes, dl.segments)
            self.store.save_download(dl)
            raise
        except Exception as exc:
            dl.status = "error"
            dl.error_message = str(exc)
            dl.speed_bps = 0.0
            dl.eta_seconds = None
            self.store.update_download_progress(dl.id, dl.downloaded_bytes, dl.segments)
            self.store.save_download(dl)
            await self._emit_progress(dl)
            raise
        finally:
            if not watcher.done():
                watcher.cancel()
                try:
                    await watcher
                except asyncio.CancelledError:
                    pass
            if hasattr(self.limiter, "release_download_bucket"):
                self.limiter.release_download_bucket(dl.id)
