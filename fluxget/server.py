"""FastAPI REST & WebSocket server and static UI host for FluxGet."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from . import __version__
from .manager import DownloadManager
from .media_parser import DRMProtectedStreamError
from .runtime import get_app_dir, get_resource_path, get_windows_clipboard_text, is_frozen


class DownloadCreateRequest(BaseModel):
    url: str
    filename: str = ""
    save_dir: str = ""
    category: str = ""
    description: str = ""
    headers: Dict[str, str] = Field(default_factory=dict)
    cookies: str = ""
    cookie: str = ""
    user_agent: str = "FluxGet/1.0"
    referer: str = ""
    page_url: str = ""
    method: str = "GET"
    post_body_b64: str = ""
    mime_type: str = ""
    total_bytes: int = -1
    max_connections: Optional[int] = None
    speed_limit_bps: int = 0
    queue_id: str = ""
    stream_type: str = ""
    stream_meta: Dict[str, Any] = Field(default_factory=dict)
    collision_policy: str = ""
    auto_start: bool = True
    confirm_dialog: bool = False
    source: str = ""


class DownloadConfirmRequest(BaseModel):
    filename: str = ""
    save_dir: str = ""
    category: str = ""
    queue_id: str = ""
    description: str = ""
    start_now: bool = True
    skip_category_future: bool = False


class BatchDownloadRequest(BaseModel):
    items: Optional[List[Dict[str, Any]]] = None
    links: Optional[List[Dict[str, Any]]] = None
    downloads: Optional[List[Dict[str, Any]]] = None
    queue_id: str = ""
    save_dir: str = ""
    category: str = ""
    collision_policy: str = ""
    auto_start: bool = True


class BulkDeleteRequest(BaseModel):
    ids: List[str] = Field(default_factory=list)
    delete_files: bool = False


class BulkActionRequest(BaseModel):
    ids: List[str] = Field(default_factory=list)
    action: str = ""


class RefreshUrlRequest(BaseModel):
    new_url: Optional[str] = None
    url: Optional[str] = None
    cookies: str = ""
    headers: Optional[Dict[str, str]] = None
    user_agent: str = ""
    referer: str = ""


class MediaInspectRequest(BaseModel):
    url: str
    headers: Dict[str, str] = Field(default_factory=dict)
    cookies: str = ""
    user_agent: str = "FluxGet/1.0"


class QueueCreateRequest(BaseModel):
    id: Optional[str] = None
    name: str
    max_concurrent: int = 4
    is_running: bool = True
    schedule: Optional[Dict[str, Any]] = None


class QueueUpdateRequest(BaseModel):
    name: Optional[str] = None
    max_concurrent: Optional[int] = None
    is_running: Optional[bool] = None
    schedule: Optional[Dict[str, Any]] = None


class ImportLinksRequest(BaseModel):
    content: str
    format: str = "auto"
    fmt: Optional[str] = None
    queue_id: str = ""
    save_dir: str = ""
    category: str = ""
    collision_policy: str = ""
    auto_start: bool = True


def create_app(
    manager: DownloadManager,
    on_show_window: Optional[Callable[[], None]] = None,
    on_popup_event: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
) -> FastAPI:
    """Create and configure the FluxGet FastAPI application."""
    if on_popup_event is not None:
        manager.register_ui_callback(on_popup_event)

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI):
        await manager.start()
        try:
            yield
        finally:
            await manager.shutdown()

    app = FastAPI(title="FluxGet Download Accelerator", version=__version__, lifespan=lifespan)

    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^(http://(127\.0\.0\.1|localhost)(:\d+)?|(chrome-extension|extension)://.*)$",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    def _verify_token(token: Optional[str]) -> bool:
        expected = manager.cfg.api_token or ""
        provided = token or ""
        return bool(expected) and secrets.compare_digest(provided, expected)

    def require_auth(request: Request) -> None:
        token = request.headers.get("x-fluxget-token") or request.query_params.get("token")
        if not _verify_token(token):
            raise HTTPException(status_code=401, detail="Unauthorized")

    def _check_localhost_bootstrap(request: Request) -> None:
        host = (request.headers.get("host") or "").strip().lower()
        hostname = host.split(":", 1)[0]
        if not (host.startswith("127.0.0.1") or host.startswith("localhost")):
            raise HTTPException(status_code=403, detail="Forbidden")
        if hostname not in ("127.0.0.1", "localhost"):
            raise HTTPException(status_code=403, detail="Forbidden")

        origin = (request.headers.get("origin") or "").strip().lower()
        if origin:
            is_ext_origin = bool(
                re.fullmatch(r"chrome-extension://[a-p]{32}", origin)
                or re.fullmatch(r"extension://[a-z0-9-]+", origin)
            )
            if is_ext_origin and (request.headers.get("x-fluxget-extension") or "").strip() == "1":
                return

            parsed = urlparse(origin)
            if (
                parsed.scheme != "http"
                or (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost")
                or parsed.netloc != host
            ):
                raise HTTPException(status_code=403, detail="Forbidden")

        sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        if sec_fetch_site == "cross-site":
            raise HTTPException(status_code=403, detail="Forbidden")

    # ---------- Health & Bootstrap ----------

    @app.get("/api/health")
    async def health() -> Dict[str, Any]:
        return {"status": "ok", "version": __version__}

    @app.get("/api/bootstrap")
    async def bootstrap(request: Request) -> Dict[str, Any]:
        _check_localhost_bootstrap(request)
        return {"port": manager.cfg.port, "api_token": manager.cfg.api_token}

    # ---------- Downloads ----------

    @app.get("/api/downloads", dependencies=[Depends(require_auth)])
    async def list_downloads(
        status: Optional[str] = None,
        category: Optional[str] = None,
        queue_id: Optional[str] = None,
        search: Optional[str] = None,
    ) -> Dict[str, Any]:
        downloads = manager.list_downloads()
        if status:
            downloads = [d for d in downloads if d.status == status]
        if category:
            downloads = [d for d in downloads if d.category.lower() == category.lower()]
        if queue_id:
            downloads = [d for d in downloads if d.queue_id == queue_id]
        if search:
            q = search.lower()
            downloads = [d for d in downloads if q in d.filename.lower() or q in d.url.lower()]
        return {"downloads": [d.to_dict() for d in downloads]}

    @app.post("/api/downloads", dependencies=[Depends(require_auth)])
    async def create_download(payload: DownloadCreateRequest) -> Dict[str, Any]:
        try:
            dl = await manager.add_download(
                url=payload.url,
                filename=payload.filename,
                save_dir=payload.save_dir,
                category=payload.category,
                description=payload.description,
                headers=payload.headers,
                cookies=payload.cookies or payload.cookie,
                user_agent=payload.user_agent,
                referer=payload.referer,
                page_url=payload.page_url,
                method=payload.method,
                post_body_b64=payload.post_body_b64,
                mime_type=payload.mime_type,
                total_bytes=payload.total_bytes,
                max_connections=payload.max_connections,
                speed_limit_bps=payload.speed_limit_bps,
                queue_id=payload.queue_id,
                stream_type=payload.stream_type,
                stream_meta=payload.stream_meta,
                collision_policy=payload.collision_policy,
                auto_start=payload.auto_start,
                confirm_dialog=bool(payload.confirm_dialog or payload.source == "browser_intercept"),
            )
            return {"download": dl.to_dict()}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/downloads/batch", dependencies=[Depends(require_auth)])
    async def create_batch_downloads(payload: BatchDownloadRequest) -> Dict[str, Any]:
        raw_items = payload.items or payload.links or payload.downloads or []
        try:
            created = await manager.add_batch(
                raw_items,
                queue_id=payload.queue_id,
                save_dir=payload.save_dir,
                category=payload.category,
                collision_policy=payload.collision_policy,
                auto_start=payload.auto_start,
            )
            return {"downloads": [d.to_dict() for d in created], "count": len(created)}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/downloads/{download_id}", dependencies=[Depends(require_auth)])
    async def get_download(download_id: str) -> Dict[str, Any]:
        dl = manager.get_download(download_id)
        if dl is None:
            raise HTTPException(status_code=404, detail="Download not found")
        return {"download": dl.to_dict()}

    @app.delete("/api/downloads/{download_id}", dependencies=[Depends(require_auth)])
    async def delete_download(download_id: str, delete_file: bool = Query(False)) -> Dict[str, Any]:
        try:
            await manager.delete_download(download_id, delete_file=delete_file)
            return {"ok": True, "id": download_id}
        except KeyError:
            raise HTTPException(status_code=404, detail="Download not found")

    @app.post("/api/downloads/{download_id}/pause", dependencies=[Depends(require_auth)])
    async def pause_download(download_id: str) -> Dict[str, Any]:
        try:
            dl = await manager.pause_download(download_id)
            return {"download": dl.to_dict()}
        except KeyError:
            raise HTTPException(status_code=404, detail="Download not found")

    @app.post("/api/downloads/{download_id}/resume", dependencies=[Depends(require_auth)])
    async def resume_download(download_id: str) -> Dict[str, Any]:
        try:
            dl = await manager.resume_download(download_id)
            return {"download": dl.to_dict()}
        except KeyError:
            raise HTTPException(status_code=404, detail="Download not found")

    @app.post("/api/downloads/{download_id}/retry", dependencies=[Depends(require_auth)])
    async def retry_download(download_id: str) -> Dict[str, Any]:
        try:
            dl = await manager.retry_download(download_id)
            return {"download": dl.to_dict()}
        except KeyError:
            raise HTTPException(status_code=404, detail="Download not found")

    @app.post("/api/downloads/{download_id}/confirm", dependencies=[Depends(require_auth)])
    async def confirm_download(download_id: str, payload: DownloadConfirmRequest) -> Dict[str, Any]:
        try:
            dl = await manager.confirm_download(
                download_id,
                filename=payload.filename,
                save_dir=payload.save_dir,
                category=payload.category,
                queue_id=payload.queue_id,
                description=payload.description,
                start_now=payload.start_now,
                skip_category_future=payload.skip_category_future,
            )
            return {"download": dl.to_dict()}
        except KeyError:
            raise HTTPException(status_code=404, detail="Download not found")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.patch("/api/downloads/{download_id}", dependencies=[Depends(require_auth)])
    async def patch_download(download_id: str, payload: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        try:
            dl = await manager.update_download_properties(download_id, payload)
            return {"download": dl.to_dict()}
        except KeyError:
            raise HTTPException(status_code=404, detail="Download not found")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/downloads/{download_id}/open-progress", dependencies=[Depends(require_auth)])
    async def open_download_progress_popup(download_id: str) -> Dict[str, Any]:
        dl = manager.get_download(download_id)
        if dl is None:
            raise HTTPException(status_code=404, detail="Download not found")
        manager._emit_ui_event("progress", dl)
        return {"ok": True}

    @app.post("/api/downloads/pause-all", dependencies=[Depends(require_auth)])
    async def pause_all_downloads() -> Dict[str, Any]:
        paused = await manager.pause_all_active()
        return {"count": len(paused), "downloads": [d.to_dict() for d in paused]}

    @app.post("/api/downloads/resume-all", dependencies=[Depends(require_auth)])
    async def resume_all_downloads() -> Dict[str, Any]:
        resumed = await manager.resume_all_paused()
        return {"count": len(resumed), "downloads": [d.to_dict() for d in resumed]}

    @app.post("/api/downloads/clear-completed", dependencies=[Depends(require_auth)])
    async def clear_completed_downloads() -> Dict[str, Any]:
        count = await manager.clear_completed()
        return {"ok": True, "removed": count}

    @app.post("/api/downloads/clear-failed", dependencies=[Depends(require_auth)])
    async def clear_failed_downloads() -> Dict[str, Any]:
        count = await manager.clear_failed()
        return {"ok": True, "removed": count}

    @app.post("/api/downloads/bulk-delete", dependencies=[Depends(require_auth)])
    async def bulk_delete_downloads(payload: BulkDeleteRequest) -> Dict[str, Any]:
        removed = await manager.bulk_delete(payload.ids, delete_files=payload.delete_files)
        return {"ok": True, "removed": removed}

    @app.post("/api/downloads/bulk-action", dependencies=[Depends(require_auth)])
    async def bulk_action_downloads(payload: BulkActionRequest) -> Dict[str, Any]:
        act = (payload.action or "").strip().lower()
        if act not in ("pause", "resume", "retry", "confirm"):
            raise HTTPException(status_code=400, detail="Unsupported bulk action")
        updated = await manager.bulk_action(payload.ids, act)
        return {"ok": True, "count": len(updated), "downloads": [d.to_dict() for d in updated]}

    @app.post("/api/downloads/{download_id}/refresh-url", dependencies=[Depends(require_auth)])
    async def refresh_download_url(download_id: str, payload: RefreshUrlRequest) -> Dict[str, Any]:
        target_url = (payload.new_url or payload.url or "").strip()
        if not target_url:
            raise HTTPException(status_code=400, detail="new_url or url is required")
        try:
            dl = await manager.refresh_url(
                download_id,
                new_url=target_url,
                cookies=payload.cookies,
                headers=payload.headers,
                user_agent=payload.user_agent,
                referer=payload.referer,
            )
            return {"download": dl.to_dict()}
        except KeyError:
            raise HTTPException(status_code=404, detail="Download not found")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # ---------- Refresh Mode ----------

    @app.post("/api/refresh-mode/{download_id}", dependencies=[Depends(require_auth)])
    async def arm_refresh_mode(download_id: str) -> Dict[str, Any]:
        try:
            mode = manager.arm_refresh_mode(download_id)
            return {"refresh_mode": mode}
        except KeyError:
            raise HTTPException(status_code=404, detail="Download not found")

    @app.get("/api/refresh-mode", dependencies=[Depends(require_auth)])
    async def get_refresh_mode() -> Dict[str, Any]:
        return {"refresh_mode": manager.get_refresh_mode()}

    @app.delete("/api/refresh-mode", dependencies=[Depends(require_auth)])
    async def clear_refresh_mode() -> Dict[str, Any]:
        manager.clear_refresh_mode()
        return {"ok": True, "refresh_mode": None}

    # ---------- Media Inspection ----------

    @app.post("/api/media/inspect", dependencies=[Depends(require_auth)])
    async def inspect_media(payload: MediaInspectRequest) -> Dict[str, Any]:
        try:
            variants = await manager.inspect_media(
                payload.url,
                headers=payload.headers,
                cookies=payload.cookies,
                user_agent=payload.user_agent,
            )
            return {"variants": [v.to_dict() for v in variants]}
        except DRMProtectedStreamError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Media inspection failed: {exc}")

    # ---------- Queues ----------

    @app.get("/api/queues", dependencies=[Depends(require_auth)])
    async def list_queues() -> Dict[str, Any]:
        return {"queues": [q.to_dict() for q in manager.queue_manager.list_queues()]}

    @app.post("/api/queues", dependencies=[Depends(require_auth)])
    async def create_queue(payload: QueueCreateRequest) -> Dict[str, Any]:
        try:
            q = manager.queue_manager.create_queue(
                name=payload.name,
                max_concurrent=payload.max_concurrent,
                is_running=payload.is_running,
                schedule=payload.schedule,
                queue_id=payload.id,
            )
            await manager._broadcast({"type": "queue_updated", "queue": q.to_dict(), "action": "created"})
            if q.is_running:
                await manager.dispatch_queues()
            return {"queue": q.to_dict()}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.put("/api/queues/{queue_id}", dependencies=[Depends(require_auth)])
    async def update_queue(queue_id: str, payload: QueueUpdateRequest) -> Dict[str, Any]:
        try:
            q = manager.queue_manager.update_queue(
                queue_id=queue_id,
                name=payload.name,
                max_concurrent=payload.max_concurrent,
                is_running=payload.is_running,
                schedule=payload.schedule,
            )
            if not q.is_running:
                await manager._pause_queue_active_downloads(queue_id)
            await manager._broadcast({"type": "queue_updated", "queue": q.to_dict(), "action": "updated"})
            if q.is_running:
                await manager.dispatch_queues()
            return {"queue": q.to_dict()}
        except KeyError:
            raise HTTPException(status_code=404, detail="Queue not found")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.delete("/api/queues/{queue_id}", dependencies=[Depends(require_auth)])
    async def delete_queue(queue_id: str) -> Dict[str, Any]:
        try:
            manager.queue_manager.delete_queue(queue_id)
            await manager._broadcast({"type": "queue_deleted", "id": queue_id})
            return {"ok": True, "id": queue_id}
        except KeyError:
            raise HTTPException(status_code=404, detail="Queue not found")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/queues/{queue_id}/start", dependencies=[Depends(require_auth)])
    async def start_queue(queue_id: str) -> Dict[str, Any]:
        try:
            q = await manager.start_queue(queue_id)
            return {"queue": q.to_dict()}
        except KeyError:
            raise HTTPException(status_code=404, detail="Queue not found")

    @app.post("/api/queues/{queue_id}/stop", dependencies=[Depends(require_auth)])
    async def stop_queue(queue_id: str) -> Dict[str, Any]:
        try:
            q = await manager.stop_queue(queue_id)
            return {"queue": q.to_dict()}
        except KeyError:
            raise HTTPException(status_code=404, detail="Queue not found")

    # ---------- Settings & Categories ----------

    @app.get("/api/settings", dependencies=[Depends(require_auth)])
    async def get_settings() -> Dict[str, Any]:
        return {"settings": manager.cfg.to_public_dict()}

    @app.put("/api/settings", dependencies=[Depends(require_auth)])
    async def update_settings(payload: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        updates = payload.get("settings") if isinstance(payload.get("settings"), dict) and len(payload) == 1 else payload
        updated = manager.update_settings(updates)
        return {"settings": updated}

    @app.get("/api/categories", dependencies=[Depends(require_auth)])
    async def get_categories() -> Dict[str, Any]:
        return {"categories": manager.cfg.categories}

    # ---------- Import / Export / Stats ----------

    @app.post("/api/import", dependencies=[Depends(require_auth)])
    async def import_links(payload: ImportLinksRequest) -> Dict[str, Any]:
        fmt = payload.fmt or payload.format or "auto"
        try:
            items = manager.queue_manager.import_links(payload.content, fmt=fmt)
            created = await manager.add_batch(
                items,
                queue_id=payload.queue_id,
                save_dir=payload.save_dir,
                category=payload.category,
                collision_policy=payload.collision_policy,
                auto_start=payload.auto_start,
            )
            return {"downloads": [d.to_dict() for d in created], "count": len(created)}
        except (ValueError, Exception) as exc:
            raise HTTPException(status_code=400, detail=f"Import failed: {exc}")

    @app.get("/api/export", dependencies=[Depends(require_auth)])
    async def export_links(
        format: str = Query("txt"),
        queue_id: Optional[str] = Query(None),
        status: Optional[str] = Query(None),
    ) -> Response:
        downloads = manager.list_downloads()
        if queue_id:
            downloads = [d for d in downloads if d.queue_id == queue_id]
        if status:
            downloads = [d for d in downloads if d.status == status]
        fmt = format.strip().lower().lstrip(".")
        try:
            exported = manager.queue_manager.export_links(downloads, fmt=fmt)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        media_type = "application/json" if fmt == "json" else "text/plain; charset=utf-8"
        return Response(
            content=exported,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="fluxget_export.{fmt}"'},
        )

    @app.get("/api/stats", dependencies=[Depends(require_auth)])
    async def get_stats() -> Dict[str, Any]:
        return manager.get_stats()

    # ---------- GitHub Updates ----------

    @app.get("/api/updates/check", dependencies=[Depends(require_auth)])
    async def check_updates(force: bool = Query(False), repo: str = Query("")) -> Dict[str, Any]:
        info = await manager.check_for_updates(force=force, repo=repo.strip() or None)
        return {"update": info}

    @app.post("/api/updates/download", dependencies=[Depends(require_auth)])
    async def download_update_installer(body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        repo = str((body or {}).get("repo") or "").strip() or None
        info = await manager.check_for_updates(force=False, repo=repo)
        installer_url = str(info.get("installer_url") or "").strip()
        if not installer_url:
            raise HTTPException(
                status_code=404,
                detail=info.get("error") or "No downloadable installer asset found in latest GitHub release.",
            )
        dl = await manager.add_download(
            url=installer_url,
            filename=str(info.get("installer_name") or ""),
            category="Programs",
            description=f"FluxGet update v{info.get('latest_version')}",
            auto_start=True,
            confirm_dialog=False,
        )
        return {"download": dl.to_dict(), "update": info}

    @app.post("/api/updates/open-release", dependencies=[Depends(require_auth)])
    async def open_release_page(body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        url = str((body or {}).get("url") or "").strip()
        if not url:
            repo = str(manager.cfg.github_repo or "piyushmaurya6/fluxget").strip()
            info = manager._last_update_check or {}
            url = str(info.get("release_url") or f"https://github.com/{repo}/releases")
        try:
            webbrowser.open(url)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Failed to open release URL: {exc}")
        return {"ok": True, "url": url}

    # ---------- WebSocket ----------

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        token = websocket.query_params.get("token") or websocket.headers.get("x-fluxget-token") or ""
        if not _verify_token(token):
            await websocket.close(code=4001)
            return

        await websocket.accept()
        send_queue: asyncio.Queue[Dict[str, Any]] = asyncio.Queue(maxsize=256)

        def on_event(event: Dict[str, Any]) -> None:
            if send_queue.full():
                try:
                    send_queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                send_queue.put_nowait(event)
            except asyncio.QueueFull:
                pass

        async def sender_loop() -> None:
            while True:
                event = await send_queue.get()
                await websocket.send_json(event)

        manager.subscribe(on_event)
        sender_task = asyncio.create_task(sender_loop())

        try:
            await websocket.send_json({
                "type": "snapshot",
                "downloads": [d.to_dict() for d in manager.list_downloads()],
                "queues": [q.to_dict() for q in manager.queue_manager.list_queues()],
                "stats": manager.get_stats(),
                "refresh_mode": manager.get_refresh_mode(),
            })

            while True:
                msg = await websocket.receive_json()
                if not isinstance(msg, dict):
                    continue
                action = str(msg.get("type") or msg.get("action") or "").strip()
                req_id = msg.get("reqId") if msg.get("reqId") is not None else msg.get("request_id")

                def _reply_ids() -> Dict[str, Any]:
                    return {"reqId": req_id, "request_id": req_id}

                try:
                    if action == "ping":
                        await websocket.send_json({"type": "pong", "ts": time.time(), **_reply_ids()})

                    elif action == "intercept_download":
                        payload = (
                            msg.get("payload")
                            if isinstance(msg.get("payload"), dict)
                            else (msg.get("data") if isinstance(msg.get("data"), dict) else msg)
                        )
                        dl = await manager.add_download(
                            url=str(payload.get("url") or ""),
                            filename=str(payload.get("filename") or ""),
                            save_dir=str(payload.get("save_dir") or ""),
                            category=str(payload.get("category") or ""),
                            description=str(payload.get("description") or ""),
                            headers=payload.get("headers") if isinstance(payload.get("headers"), dict) else None,
                            cookies=str(payload.get("cookies") or payload.get("cookie") or ""),
                            user_agent=str(payload.get("user_agent") or "FluxGet/1.0"),
                            referer=str(payload.get("referer") or ""),
                            page_url=str(payload.get("page_url") or ""),
                            method=str(payload.get("method") or "GET"),
                            post_body_b64=str(payload.get("post_body_b64") or ""),
                            mime_type=str(payload.get("mime_type") or ""),
                            total_bytes=int(payload.get("total_bytes") if payload.get("total_bytes") is not None else -1),
                            max_connections=payload.get("max_connections"),
                            speed_limit_bps=int(payload.get("speed_limit_bps") or 0),
                            queue_id=str(payload.get("queue_id") or ""),
                            stream_type=str(payload.get("stream_type") or ""),
                            stream_meta=payload.get("stream_meta") if isinstance(payload.get("stream_meta"), dict) else None,
                            collision_policy=str(payload.get("collision_policy") or ""),
                            auto_start=bool(payload.get("auto_start", True)),
                            confirm_dialog=bool(payload.get("confirm_dialog", payload.get("source") == "browser_intercept" or True)),
                        )
                        await websocket.send_json({
                            "type": "ack",
                            "action": "intercept_download",
                            "accepted": True,
                            **_reply_ids(),
                            "download": dl.to_dict(),
                        })

                    elif action == "batch_links":
                        raw_items = msg.get("items") or msg.get("links") or []
                        created = await manager.add_batch(
                            raw_items,
                            queue_id=str(msg.get("queue_id") or ""),
                            save_dir=str(msg.get("save_dir") or ""),
                            category=str(msg.get("category") or ""),
                            collision_policy=str(msg.get("collision_policy") or ""),
                            auto_start=bool(msg.get("auto_start", True)),
                        )
                        await websocket.send_json({
                            "type": "ack",
                            "action": "batch_links",
                            **_reply_ids(),
                            "count": len(created),
                            "downloads": [d.to_dict() for d in created],
                        })

                    elif action == "refresh_url_captured":
                        payload = (
                            msg.get("payload")
                            if isinstance(msg.get("payload"), dict)
                            else (msg.get("data") if isinstance(msg.get("data"), dict) else msg)
                        )
                        mode = manager.get_refresh_mode()
                        target_id = str(payload.get("download_id") or (mode["download_id"] if mode else "")).strip()
                        if not target_id:
                            raise ValueError("No target download_id or armed refresh mode")
                        dl = await manager.refresh_url(
                            target_id,
                            new_url=str(payload.get("new_url") or payload.get("url") or ""),
                            cookies=str(payload.get("cookies") or payload.get("cookie") or ""),
                            headers=payload.get("headers") if isinstance(payload.get("headers"), dict) else None,
                            user_agent=str(payload.get("user_agent") or ""),
                            referer=str(payload.get("referer") or ""),
                        )
                        await websocket.send_json({
                            "type": "ack",
                            "action": "refresh_url_captured",
                            **_reply_ids(),
                            "download": dl.to_dict(),
                        })
                except Exception as exc:
                    await websocket.send_json({
                        "type": "error",
                        "action": action,
                        **_reply_ids(),
                        "error": str(exc),
                    })
        except WebSocketDisconnect:
            pass
        finally:
            manager.unsubscribe(on_event)
            sender_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await sender_task

    # ---------- Native Windows Desktop Helpers ----------

    def _resolve_existing_download_path(download_id: str) -> Path:
        dl = manager.get_download(download_id)
        if dl is None:
            raise HTTPException(status_code=404, detail="Download not found")
        candidate = Path(dl.final_path or dl.temp_path or "")
        if not candidate or not candidate.exists():
            raise HTTPException(status_code=404, detail="Downloaded file not found on disk")
        return candidate

    @app.post("/api/native/open-file", dependencies=[Depends(require_auth)])
    async def native_open_file(body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        dl_id = str(body.get("download_id") or "").strip()
        target = _resolve_existing_download_path(dl_id)
        if sys.platform == "win32":
            os.startfile(str(target))  # type: ignore[attr-defined]
        return {"ok": True, "path": str(target)}

    @app.post("/api/native/show-in-folder", dependencies=[Depends(require_auth)])
    async def native_show_in_folder(body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        dl_id = str(body.get("download_id") or "").strip()
        target = _resolve_existing_download_path(dl_id)
        if sys.platform == "win32":
            subprocess.Popen(["explorer", "/select,", str(target)])
        return {"ok": True, "path": str(target)}

    @app.post("/api/native/open-extension-folder", dependencies=[Depends(require_auth)])
    async def native_open_extension_folder() -> Dict[str, Any]:
        ext_dir = get_app_dir() / "extension"
        if not ext_dir.is_dir():
            ext_dir = get_resource_path("extension")
        if not ext_dir.is_dir():
            raise HTTPException(status_code=404, detail="Extension folder not found")
        if sys.platform == "win32":
            os.startfile(str(ext_dir))  # type: ignore[attr-defined]
        return {"ok": True, "path": str(ext_dir)}

    @app.get("/api/native/clipboard", dependencies=[Depends(require_auth)])
    async def native_get_clipboard() -> Dict[str, Any]:
        text = await asyncio.to_thread(get_windows_clipboard_text)
        return {"text": text}

    @app.post("/api/native/pick-folder", dependencies=[Depends(require_auth)])
    async def native_pick_folder(body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        initial = str(body.get("initial_dir") or manager.cfg.download_dir or "")
        def _pick() -> str:
            try:
                import tkinter as tk
                from tkinter import filedialog
                root = tk.Tk()
                root.withdraw()
                root.attributes("-topmost", True)
                chosen = filedialog.askdirectory(initialdir=initial or None, title="Choose Download Folder")
                root.destroy()
                return str(chosen or "")
            except Exception:
                return ""
        chosen_dir = await asyncio.to_thread(_pick)
        return {"ok": bool(chosen_dir), "path": chosen_dir}

    @app.post("/api/native/register-extension", dependencies=[Depends(require_auth)])
    async def native_register_extension(body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        ext_id = str(body.get("extension_id") or "").strip().lower()
        if not ext_id or len(ext_id) != 32 or not ext_id.isalpha():
            raise HTTPException(status_code=400, detail="Enter a valid 32-letter Chrome/Edge Extension ID")

        app_dir = get_app_dir()
        exe_host = app_dir / "FluxGetNativeHost.exe"
        bat_host = app_dir / "native_host" / "fluxget_native_host.bat"
        if exe_host.is_file():
            host_path = str(exe_host)
            manifest_path = app_dir / "com.fluxget.native.json"
        elif bat_host.is_file():
            host_path = str(bat_host)
            manifest_path = app_dir / "native_host" / "com.fluxget.native.json"
        else:
            raise HTTPException(status_code=404, detail="Native host executable not found")

        allowed_origins: List[str] = []
        if manifest_path.is_file():
            try:
                existing_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                raw_origins = existing_manifest.get("allowed_origins")
                if isinstance(raw_origins, list):
                    for item in raw_origins:
                        val = str(item or "").strip()
                        if (
                            val.startswith("chrome-extension://")
                            and "replace-with-your-extension-id" not in val
                            and "EXTENSION_ID_PLACEHOLDER" not in val
                            and val not in allowed_origins
                        ):
                            allowed_origins.append(val)
            except Exception:
                pass
        new_origin = f"chrome-extension://{ext_id}/"
        if new_origin not in allowed_origins:
            allowed_origins.append(new_origin)

        manifest_data = {
            "name": "com.fluxget.native",
            "description": "FluxGet Native Messaging Host",
            "path": host_path,
            "type": "stdio",
            "allowed_origins": allowed_origins,
        }
        manifest_path.write_text(json.dumps(manifest_data, indent=2), encoding="utf-8")

        if sys.platform == "win32":
            import winreg
            for subkey in (
                r"Software\Google\Chrome\NativeMessagingHosts\com.fluxget.native",
                r"Software\Microsoft\Edge\NativeMessagingHosts\com.fluxget.native",
            ):
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, subkey) as k:
                    winreg.SetValueEx(k, "", 0, winreg.REG_SZ, str(manifest_path))

        return {"ok": True, "extension_id": ext_id, "manifest_path": str(manifest_path), "host_path": host_path}

    @app.post("/api/window/show", dependencies=[Depends(require_auth)])
    async def show_desktop_window() -> Dict[str, Any]:
        if on_show_window is not None:
            on_show_window()
        return {"ok": True}

    @app.get("/api/system/disk-space", dependencies=[Depends(require_auth)])
    async def system_disk_space(path: str = Query("")) -> Dict[str, Any]:
        import shutil
        target = Path(path.strip() or manager.cfg.download_dir or ".")
        probe = target
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        usage = shutil.disk_usage(str(probe if probe.exists() else Path.home()))
        drive = str(target.drive or (Path.home().drive or "Disk"))
        return {
            "drive": drive,
            "path": str(target),
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
        }

    # ---------- Static UI ----------

    ui_dir = get_resource_path("ui")

    @app.get("/", include_in_schema=False)
    async def serve_index() -> Response:
        index_path = ui_dir / "index.html"
        if index_path.is_file():
            return FileResponse(index_path, media_type="text/html")
        return HTMLResponse("<h1>FluxGet</h1><p>UI directory not found.</p>", status_code=200)

    @app.get("/styles.css", include_in_schema=False)
    async def serve_css() -> Response:
        css_path = ui_dir / "styles.css"
        if css_path.is_file():
            return FileResponse(css_path, media_type="text/css")
        raise HTTPException(status_code=404, detail="styles.css not found")

    @app.get("/app.js", include_in_schema=False)
    async def serve_js() -> Response:
        js_path = ui_dir / "app.js"
        if js_path.is_file():
            return FileResponse(js_path, media_type="application/javascript")
        raise HTTPException(status_code=404, detail="app.js not found")

    @app.get("/icons.js", include_in_schema=False)
    async def serve_icons_js() -> Response:
        p = ui_dir / "icons.js"
        if p.is_file():
            return FileResponse(p, media_type="application/javascript")
        raise HTTPException(status_code=404, detail="icons.js not found")

    @app.get("/theme-tokens.css", include_in_schema=False)
    async def serve_tokens_css() -> Response:
        p = ui_dir / "theme-tokens.css"
        if p.is_file():
            return FileResponse(p, media_type="text/css")
        raise HTTPException(status_code=404, detail="theme-tokens.css not found")

    @app.get("/theme-tokens.json", include_in_schema=False)
    async def serve_tokens_json() -> Response:
        p = ui_dir / "theme-tokens.json"
        if p.is_file():
            return FileResponse(p, media_type="application/json")
        raise HTTPException(status_code=404, detail="theme-tokens.json not found")

    @app.get("/dialog.html", include_in_schema=False)
    async def serve_dialog_html() -> Response:
        p = ui_dir / "dialog.html"
        if p.is_file():
            return FileResponse(p, media_type="text/html")
        raise HTTPException(status_code=404, detail="dialog.html not found")

    @app.get("/dialog.css", include_in_schema=False)
    async def serve_dialog_css() -> Response:
        p = ui_dir / "dialog.css"
        if p.is_file():
            return FileResponse(p, media_type="text/css")
        raise HTTPException(status_code=404, detail="dialog.css not found")

    @app.get("/dialog.js", include_in_schema=False)
    async def serve_dialog_js() -> Response:
        p = ui_dir / "dialog.js"
        if p.is_file():
            return FileResponse(p, media_type="application/javascript")
        raise HTTPException(status_code=404, detail="dialog.js not found")

    @app.get("/mini-popup.html", include_in_schema=False)
    async def serve_mini_popup_html() -> Response:
        p = ui_dir / "mini-popup.html"
        if p.is_file():
            return FileResponse(p, media_type="text/html")
        raise HTTPException(status_code=404, detail="mini-popup.html not found")

    @app.get("/icon.png", include_in_schema=False)
    async def serve_ui_icon() -> Response:
        p = ui_dir / "icon.png"
        if p.is_file():
            return FileResponse(p, media_type="image/png")
        raise HTTPException(status_code=404, detail="icon.png not found")

    @app.get("/favicon.ico", include_in_schema=False)
    async def serve_favicon() -> Response:
        ico_path = get_resource_path("assets/fluxget.ico")
        if ico_path.is_file():
            return FileResponse(ico_path, media_type="image/x-icon")
        return Response(status_code=204)

    return app
