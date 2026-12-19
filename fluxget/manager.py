"""Central DownloadManager coordinating downloaders, queues, stats, and live events."""

from __future__ import annotations

import asyncio
import collections
import inspect
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Set
from urllib.parse import urlparse

from . import __version__
from .categorizer import categorize_file, infer_filename
from .config import FluxConfig, normalize_theme, sync_windows_autostart
from .downloader import HttpDownloader, _parse_content_range_total
from .ftp_downloader import FtpDownloader
from .limiter import BandwidthLimiter, QuotaExceededError
from .media_parser import DRMProtectedStreamError, MediaParser
from .models import DownloadRecord, MediaVariant, QueueRecord
from .queue_manager import ACTIVE_STATUSES, QueueManager
from .store import FluxStore
from .stream_downloader import StreamDownloader
from .updater import check_github_release

SubscriberCallback = Callable[[Dict[str, Any]], Any]
UiEventCallback = Callable[[str, Dict[str, Any]], Any]


class DownloadManager:
    """Orchestrates HTTP/FTP/HLS/DASH downloads, queues, bandwidth limits, and WebSocket events."""

    PROGRESS_THROTTLE_SECONDS = 0.25
    STATS_INTERVAL_SECONDS = 1.0

    def __init__(
        self,
        cfg: Optional[FluxConfig] = None,
        store: Optional[FluxStore] = None,
    ) -> None:
        self.cfg = cfg or FluxConfig.load()
        self.store = store or FluxStore()
        self.limiter = BandwidthLimiter(
            self.store,
            global_bps=self.cfg.global_speed_limit_bps,
            hourly_quota_bytes=self.cfg.hourly_quota_bytes,
        )
        self.http_downloader = HttpDownloader(self.store, self.cfg, self.limiter, on_progress=self._on_progress)
        self.ftp_downloader = FtpDownloader(self.store, self.cfg, self.limiter, on_progress=self._on_progress)
        self.media_parser = MediaParser()
        self.stream_downloader = StreamDownloader(self.store, self.cfg, self.limiter, on_progress=self._on_progress)
        self.queue_manager = QueueManager(self.store)

        self._tasks: Dict[str, asyncio.Task[None]] = {}
        self._pause_events: Dict[str, asyncio.Event] = {}
        self._cancel_events: Dict[str, asyncio.Event] = {}
        self._active_downloads: Dict[str, DownloadRecord] = {}

        self._subscribers: Set[SubscriberCallback] = set()
        self._ui_callbacks: Set[UiEventCallback] = set()
        self._last_progress_emit: Dict[str, float] = {}
        self._last_status_emit: Dict[str, str] = {}
        self._emit_seq: Dict[str, int] = {}
        self._speed_history: Deque[Dict[str, Any]] = collections.deque(maxlen=60)

        self._refresh_mode: Optional[Dict[str, Any]] = None
        self._last_update_check: Optional[Dict[str, Any]] = None
        self._dispatch_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        self._scheduler_task: Optional[asyncio.Task[None]] = None
        self._stats_task: Optional[asyncio.Task[None]] = None
        self._update_task: Optional[asyncio.Task[None]] = None
        self._started = False
        self._closed = False

    # ---------- Lifecycle ----------

    async def start(self) -> None:
        """Recover stale interrupted rows and start scheduler + stats ticker loops."""
        if self._started:
            return
        self._started = True
        self._stop_event.clear()

        for dl in self.store.list_downloads():
            if dl.status in ACTIVE_STATUSES:
                dl.status = "paused"
                dl.speed_bps = 0.0
                dl.eta_seconds = None
                self.store.save_download(dl)

        self._scheduler_task = asyncio.create_task(
            self.queue_manager.run_scheduler(
                self._stop_event,
                on_transition=self._on_queue_transition,
                on_tick=self.dispatch_queues,
            ),
            name="fluxget-scheduler",
        )
        self._stats_task = asyncio.create_task(
            self._stats_loop(),
            name="fluxget-stats",
        )
        if (
            self.cfg.auto_check_updates
            and os.environ.get("FLUXGET_DISABLE_AUTO_UPDATE_CHECK") != "1"
        ):
            self._update_task = asyncio.create_task(
                self._startup_update_check(),
                name="fluxget-update-check",
            )
        await self.dispatch_queues()

    async def shutdown(self) -> None:
        """Gracefully pause active tasks, stop background loops, and close the SQLite store."""
        if self._closed:
            return
        self._closed = True
        self._started = False
        self._stop_event.set()

        for bg_task in (self._scheduler_task, self._stats_task, self._update_task):
            if bg_task and not bg_task.done():
                bg_task.cancel()
        for bg_task in (self._scheduler_task, self._stats_task, self._update_task):
            if bg_task:
                try:
                    await bg_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass

        for dl_id, pause_ev in list(self._pause_events.items()):
            pause_ev.set()

        loop = asyncio.get_running_loop()
        running_tasks = [t for t in self._tasks.values() if not t.done() and t.get_loop() is loop]
        if running_tasks:
            _, pending = await asyncio.wait(running_tasks, timeout=4.0)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        for dl in self.store.list_downloads():
            if dl.status in ACTIVE_STATUSES:
                dl.status = "paused"
                dl.speed_bps = 0.0
                dl.eta_seconds = None
                self.store.save_download(dl)

        self.store.close()

    # ---------- Subscriptions & Events ----------

    def subscribe(self, cb: SubscriberCallback) -> None:
        self._subscribers.add(cb)

    def unsubscribe(self, cb: SubscriberCallback) -> None:
        self._subscribers.discard(cb)

    def register_ui_callback(self, cb: UiEventCallback) -> None:
        self._ui_callbacks.add(cb)

    def unregister_ui_callback(self, cb: UiEventCallback) -> None:
        self._ui_callbacks.discard(cb)

    def _emit_ui_event(self, event_type: str, dl: Optional[DownloadRecord] = None) -> None:
        if not self._ui_callbacks:
            return
        payload = dl.to_dict() if dl is not None else {}
        for cb in list(self._ui_callbacks):
            try:
                res = cb(event_type, payload)
                if inspect.isawaitable(res):
                    try:
                        loop = asyncio.get_running_loop()
                        loop.create_task(res)
                    except RuntimeError:
                        pass
            except Exception:
                pass

    async def _broadcast(self, event: Dict[str, Any]) -> None:
        if event.get("type") != "progress":
            dl_obj = event.get("download")
            if isinstance(dl_obj, dict) and dl_obj.get("id"):
                dl_id = str(dl_obj["id"])
                self._emit_seq[dl_id] = self._emit_seq.get(dl_id, 0) + 1
        if not self._subscribers:
            return
        for cb in list(self._subscribers):
            try:
                res = cb(event)
                if inspect.isawaitable(res):
                    await res
            except Exception:
                self._subscribers.discard(cb)

    async def _emit_progress_if_latest(
        self, dl_id: str, seq: int, expected_status: str, event: Dict[str, Any]
    ) -> None:
        if self._emit_seq.get(dl_id) != seq:
            return
        active = self._active_downloads.get(dl_id)
        if active is None or active.status != expected_status:
            return
        await self._broadcast(event)

    def _schedule_broadcast(self, event: Dict[str, Any]) -> None:
        if not self._subscribers:
            return
        try:
            loop = asyncio.get_running_loop()
            if event.get("type") == "progress":
                dl_obj = event.get("download") or {}
                dl_id = str(dl_obj.get("id", ""))
                if dl_id:
                    seq = self._emit_seq.get(dl_id, 0) + 1
                    self._emit_seq[dl_id] = seq
                    loop.create_task(
                        self._emit_progress_if_latest(
                            dl_id, seq, str(dl_obj.get("status", "")), event
                        )
                    )
                    return
            loop.create_task(self._broadcast(event))
        except RuntimeError:
            pass

    def _on_progress(self, dl: DownloadRecord) -> None:
        self._active_downloads[dl.id] = dl
        now = time.monotonic()
        last_ts = self._last_progress_emit.get(dl.id, 0.0)
        prev_status = self._last_status_emit.get(dl.id)
        if prev_status != dl.status or (now - last_ts) >= self.PROGRESS_THROTTLE_SECONDS:
            self._last_progress_emit[dl.id] = now
            self._last_status_emit[dl.id] = dl.status
            self._schedule_broadcast({"type": "progress", "download": dl.to_dict()})

    async def _stats_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                total_speed = sum(
                    float(dl.speed_bps or 0.0)
                    for dl in self._active_downloads.values()
                    if dl.status in ACTIVE_STATUSES
                )
                self._speed_history.append({
                    "ts": round(time.time(), 2),
                    "speed_bps": round(total_speed, 2),
                })
                if self._subscribers:
                    await self._broadcast({"type": "stats", "stats": self.get_stats()})
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.STATS_INTERVAL_SECONDS)
            except asyncio.TimeoutError:
                continue

    async def _on_queue_transition(self, queue: QueueRecord, action: str) -> None:
        if action == "stopped":
            await self._pause_queue_active_downloads(queue.id)
        await self._broadcast({"type": "queue_updated", "queue": queue.to_dict(), "action": action})
        if action == "started":
            await self.dispatch_queues()

    # ---------- Stream Type & Downloads CRUD ----------

    @staticmethod
    def detect_stream_type(url: str, mime_type: str = "", explicit: str = "") -> str:
        exp = (explicit or "").strip().lower()
        if exp and exp != "auto":
            return exp
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
        if scheme in ("ftp", "ftps"):
            return "ftp"
        path_low = parsed.path.lower()
        mime_low = (mime_type or "").split(";")[0].strip().lower()
        if path_low.endswith(".m3u8") or mime_low in ("application/vnd.apple.mpegurl", "application/x-mpegurl"):
            return "hls"
        if path_low.endswith(".mpd") or mime_low == "application/dash+xml":
            return "dash"
        return "direct"

    async def add_download(
        self,
        url: str,
        filename: str = "",
        save_dir: str = "",
        category: str = "",
        description: str = "",
        headers: Optional[Dict[str, str]] = None,
        cookies: str = "",
        user_agent: str = "FluxGet/1.0",
        referer: str = "",
        page_url: str = "",
        method: str = "GET",
        post_body_b64: str = "",
        mime_type: str = "",
        total_bytes: int = -1,
        max_connections: Optional[int] = None,
        speed_limit_bps: int = 0,
        queue_id: str = "",
        stream_type: str = "",
        stream_meta: Optional[Dict[str, Any]] = None,
        collision_policy: str = "",
        auto_start: bool = True,
        confirm_dialog: bool = False,
    ) -> DownloadRecord:
        clean_url = (url or "").strip()
        if not clean_url:
            raise ValueError("Download URL is required")
        scheme = urlparse(clean_url).scheme.lower()
        if scheme not in ("http", "https", "ftp", "ftps"):
            raise ValueError(f"Unsupported URL scheme: {scheme or 'none'}")

        if confirm_dialog:
            now_ts = time.time()
            for existing in self.list_downloads():
                if (
                    existing.status == "pending_confirm"
                    and existing.url == clean_url
                    and (now_ts - float(existing.created_at or 0)) <= 5.0
                ):
                    return existing

        resolved_stream_type = self.detect_stream_type(clean_url, mime_type=mime_type, explicit=stream_type)
        resolved_name = infer_filename(
            clean_url,
            mime_type=mime_type,
            explicit_filename=filename,
        )
        if resolved_stream_type in ("hls", "dash") and not filename:
            low = resolved_name.lower()
            if low.endswith(".m3u8") or low.endswith(".mpd"):
                stem = os.path.splitext(resolved_name)[0] or "stream"
                resolved_name = f"{stem}.mp4"

        resolved_category = (category or "").strip()
        if not resolved_category:
            resolved_category = categorize_file(resolved_name, mime_type, self.cfg) if self.cfg.auto_categorize else "General"

        resolved_save_dir = (save_dir or "").strip()
        if not resolved_save_dir:
            if self.cfg.auto_categorize:
                cat_info = self.cfg.categories.get(resolved_category, {})
                subdir = str(cat_info.get("subdir") or resolved_category)
                resolved_save_dir = str(Path(self.cfg.download_dir) / subdir)
            else:
                resolved_save_dir = self.cfg.download_dir
        Path(resolved_save_dir).mkdir(parents=True, exist_ok=True)
        Path(self.cfg.temp_dir).mkdir(parents=True, exist_ok=True)

        resolved_queue = (queue_id or "").strip()
        if not resolved_queue or self.store.get_queue(resolved_queue) is None:
            if resolved_stream_type in ("hls", "dash") and self.store.get_queue("media") is not None:
                resolved_queue = "media"
            else:
                resolved_queue = "main"

        dl_id = uuid.uuid4().hex[:12]
        temp_path = str(Path(self.cfg.temp_dir) / f"{dl_id}.fluxpart")
        conns = int(max_connections) if max_connections is not None else self.cfg.max_connections_per_download
        conns = max(1, min(32, conns))

        skip_cats = {str(c).strip().lower() for c in (self.cfg.skip_dialog_categories or [])}
        should_prompt_info = (
            bool(confirm_dialog)
            and bool(self._ui_callbacks)
            and bool(self.cfg.show_file_info_dialog)
            and resolved_category.lower() not in skip_cats
        )
        initial_status = "pending_confirm" if should_prompt_info else ("queued" if auto_start else "paused")

        dl = DownloadRecord(
            id=dl_id,
            url=clean_url,
            referer=referer or "",
            page_url=page_url or "",
            filename=resolved_name,
            save_dir=resolved_save_dir,
            temp_path=temp_path,
            category=resolved_category,
            description=description or "",
            mime_type=mime_type or "",
            total_bytes=int(total_bytes) if total_bytes is not None and int(total_bytes) >= 0 else -1,
            headers=dict(headers or {}),
            cookies=cookies or "",
            user_agent=user_agent or "FluxGet/1.0",
            method=(method or "GET").upper(),
            post_body_b64=post_body_b64 or "",
            status=initial_status,
            max_connections=conns,
            speed_limit_bps=max(0, int(speed_limit_bps or 0)),
            queue_id=resolved_queue,
            stream_type=resolved_stream_type,
            stream_meta=dict(stream_meta or {}),
            collision_policy=(collision_policy or self.cfg.default_collision_policy or "rename"),
        )
        self.store.save_download(dl)
        await self._broadcast({"type": "added", "download": dl.to_dict()})

        if confirm_dialog:
            await self._broadcast({
                "type": "captured",
                "download": dl.to_dict(),
                "needs_confirm": should_prompt_info,
            })
            if self.cfg.bring_to_front_on_capture:
                self._emit_ui_event("show_main", dl)

        if should_prompt_info:
            if resolved_stream_type == "direct" and urlparse(clean_url).scheme.lower() in ("http", "https"):
                asyncio.create_task(self._probe_pending_download(dl.id))
            self._emit_ui_event("file_info", dl)
            return dl

        if auto_start:
            await self.dispatch_queues()
            return self.get_download(dl.id) or dl
        return dl

    async def _probe_pending_download(self, download_id: str) -> None:
        dl = self.get_download(download_id)
        if dl is None or dl.status != "pending_confirm":
            return
        try:
            import aiohttp
            headers = self.http_downloader._build_headers(dl)
            timeout = aiohttp.ClientTimeout(total=10, sock_connect=6, sock_read=6)
            async with aiohttp.ClientSession(timeout=timeout, auto_decompress=False) as session:
                total_bytes = dl.total_bytes
                supports_range = dl.supports_range
                mime_type = dl.mime_type
                cd_header = ""
                final_url = str(dl.final_url or dl.url)

                try:
                    async with session.head(dl.url, headers=headers, allow_redirects=True) as resp:
                        final_url = str(resp.url)
                        if resp.status < 400:
                            cl = resp.headers.get("Content-Length")
                            if cl and cl.isdigit():
                                total_bytes = int(cl)
                            supports_range = "bytes" in (resp.headers.get("Accept-Ranges") or "").lower()
                            mime_type = (resp.headers.get("Content-Type") or mime_type).split(";")[0].strip()
                            cd_header = resp.headers.get("Content-Disposition") or ""
                except Exception:
                    pass

                if total_bytes <= 0:
                    try:
                        probe_headers = dict(headers)
                        probe_headers["Range"] = "bytes=0-0"
                        async with session.get(final_url, headers=probe_headers, allow_redirects=True) as resp:
                            final_url = str(resp.url)
                            if resp.status in (200, 206):
                                if resp.status == 206:
                                    supports_range = True
                                    cr_total = _parse_content_range_total(resp.headers.get("Content-Range") or "")
                                    if cr_total > 0:
                                        total_bytes = cr_total
                                elif resp.headers.get("Content-Length", "").isdigit():
                                    total_bytes = int(resp.headers["Content-Length"])
                                mime_type = (resp.headers.get("Content-Type") or mime_type).split(";")[0].strip()
                                cd_header = cd_header or (resp.headers.get("Content-Disposition") or "")
                    except Exception:
                        pass

            latest = self.store.get_download(download_id)
            if latest is None or latest.status != "pending_confirm":
                return
            if total_bytes > 0:
                latest.total_bytes = total_bytes
            latest.supports_range = supports_range
            if mime_type:
                latest.mime_type = mime_type
            if final_url:
                latest.final_url = final_url
            if cd_header:
                inferred = infer_filename(final_url or latest.url, content_disposition=cd_header, mime_type=latest.mime_type)
                if inferred:
                    latest.filename = inferred
            self.store.save_download(latest)
            await self._broadcast({"type": "updated", "download": latest.to_dict()})
        except Exception:
            pass

    async def confirm_download(
        self,
        download_id: str,
        *,
        filename: str = "",
        save_dir: str = "",
        category: str = "",
        queue_id: str = "",
        description: str = "",
        start_now: bool = True,
        skip_category_future: bool = False,
    ) -> DownloadRecord:
        dl = self.get_download(download_id)
        if dl is None:
            raise KeyError(f"Download not found: {download_id}")

        if filename.strip():
            dl.filename = os.path.basename(filename.strip()) or dl.filename
        if category.strip():
            dl.category = category.strip()
        if save_dir.strip():
            dl.save_dir = save_dir.strip()
            Path(dl.save_dir).mkdir(parents=True, exist_ok=True)
        if queue_id.strip() and self.store.get_queue(queue_id.strip()) is not None:
            dl.queue_id = queue_id.strip()
        if description is not None:
            dl.description = str(description)

        if skip_category_future and dl.category:
            existing_skips = list(self.cfg.skip_dialog_categories or [])
            if dl.category not in existing_skips:
                existing_skips.append(dl.category)
                self.cfg.skip_dialog_categories = existing_skips
                self.cfg.save()
                self._schedule_broadcast({"type": "settings", "settings": self.cfg.to_public_dict()})

        dl.status = "queued" if start_now else "paused"
        dl.error_message = ""
        self.store.save_download(dl)
        await self._broadcast({"type": "updated", "download": dl.to_dict()})

        if start_now:
            await self.dispatch_queues()
            updated = self.get_download(dl.id) or dl
            if dl.id not in self._tasks and self.cfg.show_progress_dialog:
                self._emit_ui_event("progress", updated)
            return updated
        return dl

    async def update_download_properties(self, download_id: str, patch: Dict[str, Any]) -> DownloadRecord:
        dl = self.get_download(download_id)
        if dl is None:
            raise KeyError(f"Download not found: {download_id}")
        if "filename" in patch and str(patch["filename"]).strip():
            dl.filename = os.path.basename(str(patch["filename"]).strip()) or dl.filename
        if "url" in patch and str(patch["url"]).strip():
            dl.url = str(patch["url"]).strip()
        if "save_dir" in patch and str(patch["save_dir"]).strip():
            dl.save_dir = str(patch["save_dir"]).strip()
            Path(dl.save_dir).mkdir(parents=True, exist_ok=True)
        if "category" in patch and str(patch["category"]).strip():
            dl.category = str(patch["category"]).strip()
        if "queue_id" in patch and str(patch["queue_id"]).strip():
            if self.store.get_queue(str(patch["queue_id"]).strip()) is not None:
                dl.queue_id = str(patch["queue_id"]).strip()
        if "description" in patch:
            dl.description = str(patch["description"] or "")
        if "max_connections" in patch and patch["max_connections"] is not None:
            dl.max_connections = max(1, min(32, int(patch["max_connections"])))
        if "speed_limit_bps" in patch and patch["speed_limit_bps"] is not None:
            dl.speed_limit_bps = max(0, int(patch["speed_limit_bps"]))
        self.store.save_download(dl)
        await self._broadcast({"type": "updated", "download": dl.to_dict()})
        return dl

    async def pause_all_active(self) -> List[DownloadRecord]:
        paused: List[DownloadRecord] = []
        for dl in self.list_downloads():
            if dl.status in ACTIVE_STATUSES or dl.status == "queued":
                paused.append(await self.pause_download(dl.id))
        return paused

    async def resume_all_paused(self) -> List[DownloadRecord]:
        resumed: List[DownloadRecord] = []
        for dl in self.list_downloads():
            if dl.status in ("paused", "error"):
                dl.status = "queued"
                dl.error_message = ""
                self.store.save_download(dl)
                await self._broadcast({"type": "updated", "download": dl.to_dict()})
                resumed.append(dl)
        if resumed:
            await self.dispatch_queues()
        return resumed

    async def clear_completed(self) -> int:
        completed_ids = [dl.id for dl in self.list_downloads() if dl.status == "completed"]
        for dl_id in completed_ids:
            await self.delete_download(dl_id, delete_file=False)
        return len(completed_ids)

    async def add_batch(
        self,
        items: List[Dict[str, Any]],
        queue_id: str = "",
        save_dir: str = "",
        category: str = "",
        collision_policy: str = "",
        auto_start: bool = True,
    ) -> List[DownloadRecord]:
        created: List[DownloadRecord] = []
        for raw in items:
            if not isinstance(raw, dict) or not raw.get("url"):
                continue
            item_auto_start = raw.get("auto_start", auto_start)
            dl = await self.add_download(
                url=str(raw["url"]),
                filename=str(raw.get("filename") or ""),
                save_dir=str(raw.get("save_dir") or save_dir or ""),
                category=str(raw.get("category") or category or ""),
                headers=raw.get("headers") if isinstance(raw.get("headers"), dict) else None,
                cookies=str(raw.get("cookies") or raw.get("cookie") or ""),
                user_agent=str(raw.get("user_agent") or "FluxGet/1.0"),
                referer=str(raw.get("referer") or ""),
                page_url=str(raw.get("page_url") or ""),
                method=str(raw.get("method") or "GET"),
                post_body_b64=str(raw.get("post_body_b64") or ""),
                mime_type=str(raw.get("mime_type") or ""),
                max_connections=raw.get("max_connections"),
                speed_limit_bps=int(raw.get("speed_limit_bps") or 0),
                queue_id=str(raw.get("queue_id") or queue_id or ""),
                stream_type=str(raw.get("stream_type") or ""),
                stream_meta=raw.get("stream_meta") if isinstance(raw.get("stream_meta"), dict) else None,
                collision_policy=str(raw.get("collision_policy") or collision_policy or ""),
                auto_start=False,
            )
            if not item_auto_start:
                dl.status = "paused"
                self.store.save_download(dl)
            created.append(dl)

        if auto_start and created:
            await self.dispatch_queues()
            refreshed: List[DownloadRecord] = []
            for dl in created:
                refreshed.append(self.get_download(dl.id) or dl)
            return refreshed
        return created

    def list_downloads(self) -> List[DownloadRecord]:
        records = self.store.list_downloads()
        result: List[DownloadRecord] = []
        for dl in records:
            live = self._active_downloads.get(dl.id)
            result.append(live if live is not None else dl)
        return result

    def get_download(self, download_id: str) -> Optional[DownloadRecord]:
        live = self._active_downloads.get(download_id)
        if live is not None:
            return live
        return self.store.get_download(download_id)

    # ---------- Control Actions ----------

    async def pause_download(self, download_id: str) -> DownloadRecord:
        dl = self.get_download(download_id)
        if dl is None:
            raise KeyError(f"Download not found: {download_id}")

        await self._stop_active_task(download_id, cancel=False)

        latest = self.store.get_download(download_id) or dl
        if latest.status != "completed":
            latest.status = "paused"
            latest.speed_bps = 0.0
            latest.eta_seconds = None
            self.store.save_download(latest)
        await self._broadcast({"type": "updated", "download": latest.to_dict()})
        await self.dispatch_queues()
        return latest

    async def resume_download(self, download_id: str) -> DownloadRecord:
        dl = self.get_download(download_id)
        if dl is None:
            raise KeyError(f"Download not found: {download_id}")

        if download_id in self._tasks and not self._tasks[download_id].done():
            return dl
        if dl.status == "completed":
            return dl

        dl.status = "queued"
        dl.error_message = ""
        dl.speed_bps = 0.0
        dl.eta_seconds = None
        self.store.save_download(dl)
        await self._broadcast({"type": "updated", "download": dl.to_dict()})
        await self.dispatch_queues()
        return self.get_download(download_id) or dl

    async def retry_download(self, download_id: str) -> DownloadRecord:
        dl = self.get_download(download_id)
        if dl is None:
            raise KeyError(f"Download not found: {download_id}")

        await self._stop_active_task(download_id, cancel=False)
        latest = self.store.get_download(download_id) or dl

        if latest.status == "completed":
            latest.downloaded_bytes = 0
            latest.completed_at = None
            latest.segments = []
            self.store.replace_segments(latest.id, [])

        latest.status = "queued"
        latest.error_message = ""
        latest.speed_bps = 0.0
        latest.eta_seconds = None
        self.store.save_download(latest)
        await self._broadcast({"type": "updated", "download": latest.to_dict()})
        await self.dispatch_queues()
        return self.get_download(download_id) or latest

    async def delete_download(self, download_id: str, delete_file: bool = False) -> bool:
        dl = self.get_download(download_id)
        if dl is None:
            raise KeyError(f"Download not found: {download_id}")

        await self._stop_active_task(download_id, cancel=True)

        if dl.temp_path:
            temp_p = Path(dl.temp_path)
            if temp_p.is_file():
                temp_p.unlink(missing_ok=True)
        seg_dir = Path(self.cfg.temp_dir) / download_id
        if seg_dir.is_dir():
            shutil.rmtree(seg_dir, ignore_errors=True)

        if delete_file and dl.final_path:
            final_p = Path(dl.final_path)
            if final_p.is_file():
                final_p.unlink(missing_ok=True)

        self._active_downloads.pop(download_id, None)
        self._last_progress_emit.pop(download_id, None)
        self._last_status_emit.pop(download_id, None)
        self._emit_seq.pop(download_id, None)
        self.store.delete_download(download_id)
        await self._broadcast({"type": "deleted", "id": download_id})
        await self.dispatch_queues()
        return True

    async def bulk_delete(self, download_ids: List[str], delete_files: bool = False) -> int:
        removed = 0
        seen: set[str] = set()
        for raw_id in download_ids or []:
            dl_id = str(raw_id or "").strip()
            if not dl_id or dl_id in seen:
                continue
            seen.add(dl_id)
            try:
                ok = await self.delete_download(dl_id, delete_file=delete_files)
                if ok:
                    removed += 1
            except KeyError:
                continue
        return removed

    async def bulk_action(self, download_ids: List[str], action: str) -> List[DownloadRecord]:
        act = str(action or "").strip().lower()
        results: List[DownloadRecord] = []
        seen: set[str] = set()
        for raw_id in download_ids or []:
            dl_id = str(raw_id or "").strip()
            if not dl_id or dl_id in seen:
                continue
            seen.add(dl_id)
            dl = self.get_download(dl_id)
            if dl is None:
                continue
            try:
                if act == "pause":
                    if dl.status in ACTIVE_STATUSES or dl.status == "queued":
                        results.append(await self.pause_download(dl_id))
                elif act == "resume":
                    if dl.status in ("paused", "queued"):
                        results.append(await self.resume_download(dl_id))
                elif act == "retry":
                    if dl.status in ("error", "expired", "paused"):
                        results.append(await self.retry_download(dl_id))
                elif act == "confirm":
                    if dl.status == "pending_confirm":
                        results.append(await self.confirm_download(dl_id, start_now=True))
            except (KeyError, ValueError):
                continue
        return results

    async def clear_failed(self) -> int:
        targets = [
            d.id
            for d in self.list_downloads()
            if d.status in ("error", "expired", "pending_confirm")
        ]
        return await self.bulk_delete(targets, delete_files=False)

    async def refresh_url(
        self,
        download_id: str,
        new_url: str,
        cookies: str = "",
        headers: Optional[Dict[str, str]] = None,
        user_agent: str = "",
        referer: str = "",
    ) -> DownloadRecord:
        dl = self.get_download(download_id)
        if dl is None:
            raise KeyError(f"Download not found: {download_id}")
        clean_url = (new_url or "").strip()
        if not clean_url:
            raise ValueError("New URL is required")

        await self._stop_active_task(download_id, cancel=False)
        latest = self.store.get_download(download_id) or dl

        latest.url = clean_url
        latest.final_url = ""
        if cookies:
            latest.cookies = cookies
        if headers:
            latest.headers = {**(latest.headers or {}), **headers}
        if user_agent:
            latest.user_agent = user_agent
        if referer:
            latest.referer = referer

        latest.status = "queued"
        latest.error_message = ""
        latest.speed_bps = 0.0
        latest.eta_seconds = None
        self.store.save_download(latest)

        if self._refresh_mode and self._refresh_mode.get("download_id") == download_id:
            self.clear_refresh_mode()

        await self._broadcast({"type": "updated", "download": latest.to_dict()})
        await self.dispatch_queues()
        return self.get_download(download_id) or latest

    # ---------- Refresh Mode ----------

    def arm_refresh_mode(self, download_id: str) -> Dict[str, Any]:
        dl = self.store.get_download(download_id)
        if dl is None:
            raise KeyError(f"Download not found: {download_id}")
        self._refresh_mode = {
            "download_id": dl.id,
            "filename": dl.filename,
            "url": dl.url,
            "page_url": dl.page_url,
            "referer": dl.referer,
            "armed_at": time.time(),
        }
        self._schedule_broadcast({"type": "refresh_mode", "refresh_mode": dict(self._refresh_mode)})
        return dict(self._refresh_mode)

    def get_refresh_mode(self) -> Optional[Dict[str, Any]]:
        return dict(self._refresh_mode) if self._refresh_mode else None

    def clear_refresh_mode(self) -> None:
        self._refresh_mode = None
        self._schedule_broadcast({"type": "refresh_mode", "refresh_mode": None})

    # ---------- Queue Controls ----------

    async def start_queue(self, queue_id: str) -> QueueRecord:
        q = self.queue_manager.start_queue(queue_id)
        await self._broadcast({"type": "queue_updated", "queue": q.to_dict(), "action": "started"})
        await self.dispatch_queues()
        return q

    async def stop_queue(self, queue_id: str) -> QueueRecord:
        q = self.queue_manager.stop_queue(queue_id)
        await self._pause_queue_active_downloads(queue_id)
        await self._broadcast({"type": "queue_updated", "queue": q.to_dict(), "action": "stopped"})
        return q

    async def _pause_queue_active_downloads(self, queue_id: str) -> None:
        active_in_queue = [
            dl_id
            for dl_id, dl in list(self._active_downloads.items())
            if dl.queue_id == queue_id
        ]
        for dl_id in active_in_queue:
            await self._stop_active_task(dl_id, cancel=False)
            latest = self.store.get_download(dl_id)
            if latest and latest.status != "completed":
                latest.status = "paused"
                latest.speed_bps = 0.0
                latest.eta_seconds = None
                self.store.save_download(latest)
                await self._broadcast({"type": "updated", "download": latest.to_dict()})

    # ---------- Task Dispatch & Execution ----------

    async def dispatch_queues(self) -> None:
        if self._closed or self._stop_event.is_set():
            return
        async with self._dispatch_lock:
            downloads = self.list_downloads()
            active_ids = {dl_id for dl_id, t in self._tasks.items() if not t.done()}
            to_start = self.queue_manager.select_next_to_start(downloads, active_ids=active_ids)
            for dl in to_start:
                if dl.id in self._tasks and not self._tasks[dl.id].done():
                    continue
                dl.status = "probing"
                dl.error_message = ""
                self.store.save_download(dl)
                self._launch_download(dl)

    def _launch_download(self, dl: DownloadRecord) -> None:
        pause_ev = asyncio.Event()
        cancel_ev = asyncio.Event()
        self._pause_events[dl.id] = pause_ev
        self._cancel_events[dl.id] = cancel_ev
        self._active_downloads[dl.id] = dl
        if self.cfg.show_progress_dialog:
            self._emit_ui_event("progress", dl)
        if getattr(self.cfg, "show_mini_download_popup", True):
            self._emit_ui_event("mini_progress", dl)
        task = asyncio.create_task(
            self._run_download_task(dl, pause_ev, cancel_ev),
            name=f"fluxget-dl-{dl.id}",
        )
        self._tasks[dl.id] = task

    async def _run_download_task(
        self,
        dl: DownloadRecord,
        pause_ev: asyncio.Event,
        cancel_ev: asyncio.Event,
    ) -> None:
        try:
            await self._broadcast({"type": "updated", "download": dl.to_dict()})
            if dl.stream_type == "ftp":
                await self.ftp_downloader.run(dl, pause_ev, cancel_ev)
            elif dl.stream_type in ("hls", "dash"):
                await self.stream_downloader.run(dl, pause_ev, cancel_ev)
            else:
                await self.http_downloader.run(dl, pause_ev, cancel_ev)
        except QuotaExceededError as exc:
            dl.status = "paused"
            dl.error_message = str(exc) or "Hourly quota exceeded"
            dl.speed_bps = 0.0
            dl.eta_seconds = None
            self.store.save_download(dl)
        except asyncio.CancelledError:
            if dl.status in ACTIVE_STATUSES:
                dl.status = "paused"
                dl.speed_bps = 0.0
                dl.eta_seconds = None
                self.store.save_download(dl)
        except Exception as exc:
            dl.status = "error"
            dl.error_message = str(exc)
            dl.speed_bps = 0.0
            dl.eta_seconds = None
            self.store.save_download(dl)
        finally:
            self._tasks.pop(dl.id, None)
            self._pause_events.pop(dl.id, None)
            self._cancel_events.pop(dl.id, None)
            self._active_downloads.pop(dl.id, None)
            self._last_progress_emit.pop(dl.id, None)
            self._last_status_emit.pop(dl.id, None)
            self._emit_seq[dl.id] = self._emit_seq.get(dl.id, 0) + 1

            if not self._closed:
                latest = self.store.get_download(dl.id)
                if latest is not None:
                    if latest.status in ACTIVE_STATUSES:
                        latest.status = "paused" if not cancel_ev.is_set() else "paused"
                        latest.speed_bps = 0.0
                        latest.eta_seconds = None
                        self.store.save_download(latest)
                    await self._broadcast({"type": "updated", "download": latest.to_dict()})
                    if latest.status == "completed" and self.cfg.show_complete_dialog:
                        self._emit_ui_event("complete", latest)
                    if latest.status == "completed" and getattr(self.cfg, "show_mini_download_popup", True):
                        self._emit_ui_event("mini_complete", latest)
                    if latest.status in ("error", "expired") and getattr(self.cfg, "show_mini_download_popup", True):
                        self._emit_ui_event("mini_error", latest)
                if not self._stop_event.is_set():
                    asyncio.create_task(self.dispatch_queues())

    async def _stop_active_task(self, download_id: str, cancel: bool = False) -> None:
        task = self._tasks.get(download_id)
        if not task or task.done():
            return
        if cancel:
            ev = self._cancel_events.get(download_id)
            if ev:
                ev.set()
        else:
            ev = self._pause_events.get(download_id)
            if ev:
                ev.set()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
        except asyncio.TimeoutError:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        except Exception:
            pass

    # ---------- GitHub Updates ----------

    async def _startup_update_check(self) -> None:
        try:
            await asyncio.sleep(4.5)
            if self._stop_event.is_set():
                return
            result = await self.check_for_updates(force=False)
            if result.get("update_available") and self._subscribers:
                await self._broadcast({"type": "update_status", "update": result})
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def check_for_updates(self, force: bool = False, repo: Optional[str] = None) -> Dict[str, Any]:
        target_repo = (repo if repo is not None else self.cfg.github_repo) or "piyushmaurya6/fluxget"
        target_repo = target_repo.strip()
        now = time.time()
        if (
            not force
            and self._last_update_check is not None
            and self._last_update_check.get("repo") == target_repo
            and (now - float(self._last_update_check.get("checked_at") or 0)) < 1800
        ):
            return dict(self._last_update_check)
        result = await check_github_release(target_repo, __version__)
        self._last_update_check = dict(result)
        return result

    # ---------- Media, Settings, Stats ----------

    async def inspect_media(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        cookies: str = "",
        user_agent: str = "FluxGet/1.0",
    ) -> List[MediaVariant]:
        return await self.media_parser.inspect_manifest(
            url,
            headers=headers,
            cookies=cookies,
            user_agent=user_agent,
        )

    def update_settings(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        allowed_fields = {
            "download_dir",
            "temp_dir",
            "max_connections_per_download",
            "min_split_size",
            "retry_max",
            "retry_backoff_base",
            "global_speed_limit_bps",
            "hourly_quota_bytes",
            "default_collision_policy",
            "auto_categorize",
            "theme",
            "layout_mode",
            "github_repo",
            "auto_check_updates",
            "bring_to_front_on_capture",
            "row_density",
            "toolbar_size",
            "show_menu_bar",
            "show_details_strip",
            "show_file_info_dialog",
            "show_progress_dialog",
            "show_complete_dialog",
            "show_mini_download_popup",
            "start_with_windows",
            "prefetch_in_dialog",
            "skip_dialog_categories",
            "sound_on_complete",
            "min_capture_size_kb",
            "clipboard_monitoring",
            "close_to_tray",
            "proxy_mode",
            "proxy_url",
            "monitored_extensions",
            "categories",
        }
        prev_repo = self.cfg.github_repo
        for key, value in updates.items():
            if key in allowed_fields and hasattr(self.cfg, key):
                setattr(self.cfg, key, value)

        self.cfg.theme = normalize_theme(self.cfg.theme)
        if self.cfg.layout_mode not in ("list", "cards"):
            self.cfg.layout_mode = "list"
        if str(self.cfg.github_repo or "").strip() != prev_repo:
            self._last_update_check = None
        self.cfg.github_repo = str(self.cfg.github_repo or "piyushmaurya6/fluxget").strip() or "piyushmaurya6/fluxget"
        self.cfg.max_connections_per_download = max(1, min(32, int(self.cfg.max_connections_per_download)))
        self.cfg.min_split_size = max(16 * 1024, int(self.cfg.min_split_size))
        self.cfg.retry_max = max(0, int(self.cfg.retry_max))
        self.cfg.global_speed_limit_bps = max(0, int(self.cfg.global_speed_limit_bps))
        self.cfg.hourly_quota_bytes = max(0, int(self.cfg.hourly_quota_bytes))
        self.cfg.show_mini_download_popup = bool(getattr(self.cfg, "show_mini_download_popup", True))
        self.cfg.start_with_windows = bool(getattr(self.cfg, "start_with_windows", True))
        if "start_with_windows" in updates:
            sync_windows_autostart(self.cfg.start_with_windows)
        self.cfg.save()

        self.limiter.set_global_limit(self.cfg.global_speed_limit_bps)
        self.limiter.set_hourly_quota(self.cfg.hourly_quota_bytes)
        public_cfg = self.cfg.to_public_dict()
        self._schedule_broadcast({"type": "settings", "settings": public_cfg})
        return public_cfg

    def get_stats(self) -> Dict[str, Any]:
        downloads = self.list_downloads()
        counts = {
            "active": 0,
            "queued": 0,
            "paused": 0,
            "completed": 0,
            "error": 0,
            "expired": 0,
        }
        total_speed = 0.0
        for dl in downloads:
            if dl.status in ACTIVE_STATUSES:
                counts["active"] += 1
                total_speed += float(dl.speed_bps or 0.0)
            elif dl.status in counts:
                counts[dl.status] += 1

        return {
            "total_speed_bps": round(total_speed, 2),
            "active_count": counts["active"],
            "queued_count": counts["queued"],
            "paused_count": counts["paused"],
            "completed_count": counts["completed"],
            "error_count": counts["error"],
            "expired_count": counts["expired"],
            "total_count": len(downloads),
            "speed_history": list(self._speed_history),
            "quota": self.limiter.get_quota_status(),
            "global_speed_limit_bps": self.cfg.global_speed_limit_bps,
            "hourly_quota_bytes": self.cfg.hourly_quota_bytes,
            "refresh_mode": self.get_refresh_mode(),
        }
