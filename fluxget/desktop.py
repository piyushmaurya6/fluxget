"""Native Windows desktop, popup window manager, dynamic system tray, and headless launcher for FluxGet."""

from __future__ import annotations

import argparse
import collections
import ctypes
import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Optional, Tuple

import uvicorn

from .config import DEFAULT_HOST, DEFAULT_PORT, FluxConfig, sync_windows_autostart
from .manager import DownloadManager
from .queue_manager import ACTIVE_STATUSES
from .runtime import (
    acquire_single_instance_mutex,
    get_app_dir,
    get_resource_path,
    get_windows_clipboard_text,
    is_frozen,
    release_single_instance_mutex,
)
from .server import create_app


def _ensure_stdio_for_windowed() -> None:
    """In PyInstaller --windowed builds stdout/stderr may be None; bind to devnull."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _set_windows_app_id() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("FluxGet.DownloadManager.1")  # type: ignore[attr-defined]
    except Exception:
        pass


def _wait_for_health(url: str, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.5) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.15)
    return False


def _notify_existing_instance(cfg: FluxConfig, host: str, port: int) -> bool:
    connect_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    url = f"http://{connect_host}:{port}/api/window/show"
    req = urllib.request.Request(
        url,
        data=b"{}",
        headers={"Content-Type": "application/json", "X-FluxGet-Token": cfg.api_token},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            return resp.status == 200
    except Exception:
        return False


def _find_app_browser() -> Optional[str]:
    candidates = [
        shutil.which("msedge"),
        shutil.which("chrome"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for c in candidates:
        if c and Path(c).is_file():
            return c
    return None


def _get_work_area() -> Tuple[int, int, int, int]:
    """Return logical DIP screen work area (left, top, right, bottom) on Windows."""
    if sys.platform == "win32":
        try:
            class _RECT(ctypes.Structure):
                _fields_ = [
                    ("left", ctypes.c_long),
                    ("top", ctypes.c_long),
                    ("right", ctypes.c_long),
                    ("bottom", ctypes.c_long),
                ]

            rect = _RECT()
            ok = ctypes.windll.user32.SystemParametersInfoW(48, 0, ctypes.byref(rect), 0)  # type: ignore[attr-defined]
            if ok:
                dpi = 96
                try:
                    dpi = int(ctypes.windll.user32.GetDpiForSystem()) or 96  # type: ignore[attr-defined]
                except Exception:
                    dpi = 96
                scale = max(1.0, dpi / 96.0)
                return (
                    int(rect.left / scale),
                    int(rect.top / scale),
                    int(rect.right / scale),
                    int(rect.bottom / scale),
                )
        except Exception:
            pass
    try:
        import webview  # type: ignore[import-not-found]
        if webview.screens:
            scr = webview.screens[0]
            return (0, 0, int(scr.width), int(scr.height) - 48)
    except Exception:
        pass
    return (0, 0, 1280, 752)


def _render_tray_glyph(progress: Optional[float] = None, complete_flash: bool = False):
    """Draw Spec §3.1 4-bar arrow glyph filled bottom-to-top during active downloads."""
    from PIL import Image, ImageDraw  # type: ignore[import-not-found]

    size = 32
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Rounded square badge
    bg = (194, 65, 12, 255) if progress is None and not complete_flash else (31, 31, 31, 255)
    if complete_flash:
        bg = (22, 163, 74, 255)
    draw.rounded_rectangle([1, 1, size - 2, size - 2], radius=7, fill=bg)

    # 4 vertical bars matching Spec §3.1 staggered heights on 32x32 grid
    bars = [
        (9, 6, 11, 19),
        (13, 10, 15, 19),
        (17, 4, 19, 19),
        (21, 8, 23, 19),
    ]
    head = [(8, 19), (24, 19), (16, 28)]

    if progress is None:
        # Solid white glyph on #C2410C
        for x0, y0, x1, y1 in bars:
            draw.rectangle([x0, y0, x1, y1], fill=(255, 255, 255, 255))
        draw.polygon(head, fill=(255, 255, 255, 255))
    else:
        frac = max(0.0, min(1.0, float(progress)))
        fill_col = (232, 89, 12, 255)  # Spec #E8590C
        track_col = (95, 95, 95, 255)
        for x0, y0, x1, y1 in bars:
            draw.rectangle([x0, y0, x1, y1], fill=track_col)
            h = y1 - y0
            fill_y = int(round(y1 - h * frac))
            if fill_y < y1:
                draw.rectangle([x0, max(y0, fill_y), x1, y1], fill=fill_col)
        draw.polygon(head, fill=fill_col if frac > 0.02 else (220, 220, 220, 255))
    return img


class DesktopBridge:
    """Native Windows API exposed to the main pywebview JS context as window.pywebview.api."""

    def __init__(self, cfg: FluxConfig) -> None:
        self._cfg = cfg
        self._window: Any = None

    def attach_window(self, window: Any) -> None:
        self._window = window

    def pick_folder(self, initial_dir: str = "") -> str:
        try:
            import webview  # type: ignore[import-not-found]
            if self._window is not None:
                res = self._window.create_file_dialog(
                    webview.FOLDER_DIALOG,
                    directory=initial_dir or self._cfg.download_dir,
                )
                if res and len(res) > 0:
                    return str(res[0])
        except Exception:
            pass
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            chosen = filedialog.askdirectory(initialdir=initial_dir or self._cfg.download_dir)
            root.destroy()
            return str(chosen or "")
        except Exception:
            return ""

    def open_file(self, path: str) -> bool:
        try:
            target = Path(path)
            if target.exists() and sys.platform == "win32":
                os.startfile(str(target))  # type: ignore[attr-defined]
                return True
        except Exception:
            pass
        return False

    def show_in_folder(self, path: str) -> bool:
        try:
            target = Path(path)
            if target.exists() and sys.platform == "win32":
                subprocess.Popen(["explorer", "/select,", str(target)])
                return True
        except Exception:
            pass
        return False

    def open_extension_folder(self) -> str:
        ext_dir = get_app_dir() / "extension"
        if not ext_dir.is_dir():
            ext_dir = get_resource_path("extension")
        if ext_dir.is_dir() and sys.platform == "win32":
            os.startfile(str(ext_dir))  # type: ignore[attr-defined]
            return str(ext_dir)
        return ""

    def set_title(self, title: str) -> None:
        if self._window is not None and title:
            try:
                self._window.set_title(str(title))
            except Exception:
                pass

    def get_clipboard(self) -> str:
        return get_windows_clipboard_text()


class DialogWindowBridge:
    """Native bridge bound to each secondary popup window (dialog.html)."""

    def __init__(
        self,
        cfg: FluxConfig,
        on_focus_main: Callable[[], None],
        on_quit_app: Callable[[], None],
        on_close: Callable[[], None],
    ) -> None:
        self._cfg = cfg
        self._window: Any = None
        self._on_focus_main = on_focus_main
        self._on_quit_app = on_quit_app
        self._on_close = on_close

    def attach_window(self, window: Any) -> None:
        self._window = window

    def close_self(self) -> None:
        try:
            self._on_close()
        except Exception:
            pass
        win = self._window
        self._window = None
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass

    def resize_self(self, width: int, height: int) -> None:
        if self._window is not None:
            try:
                self._window.resize(max(320, int(width)), max(150, int(height)))
            except Exception:
                pass

    def set_title(self, title: str) -> None:
        if self._window is not None and title:
            try:
                self._window.set_title(str(title))
            except Exception:
                pass

    def get_clipboard(self) -> str:
        return get_windows_clipboard_text()

    def set_on_top(self, pin: bool) -> None:
        if self._window is not None:
            try:
                self._window.on_top = bool(pin)
            except Exception:
                pass

    def pick_folder(self, initial_dir: str = "") -> str:
        try:
            import webview  # type: ignore[import-not-found]
            if self._window is not None:
                res = self._window.create_file_dialog(
                    webview.FOLDER_DIALOG,
                    directory=initial_dir or self._cfg.download_dir,
                )
                if res and len(res) > 0:
                    return str(res[0])
        except Exception:
            pass
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            chosen = filedialog.askdirectory(initialdir=initial_dir or self._cfg.download_dir)
            root.destroy()
            return str(chosen or "")
        except Exception:
            return ""

    def open_file(self, path: str) -> bool:
        try:
            target = Path(path)
            if target.exists() and sys.platform == "win32":
                os.startfile(str(target))  # type: ignore[attr-defined]
                return True
        except Exception:
            pass
        return False

    def show_in_folder(self, path: str) -> bool:
        try:
            target = Path(path)
            if target.exists() and sys.platform == "win32":
                subprocess.Popen(["explorer", "/select,", str(target)])
                return True
        except Exception:
            pass
        return False

    def focus_main(self) -> None:
        try:
            self._on_focus_main()
        except Exception:
            pass

    def run_when_done(self, action: str) -> bool:
        act = str(action or "").strip().lower()
        if act == "exit":
            threading.Timer(0.25, self._on_quit_app).start()
            return True
        if act == "sleep" and sys.platform == "win32":
            try:
                ctypes.windll.powrprof.SetSuspendState(0, 1, 0)  # type: ignore[attr-defined]
                return True
            except Exception:
                return False
        if act == "shutdown" and sys.platform == "win32":
            try:
                subprocess.Popen(["shutdown", "/s", "/t", "0"])
                return True
            except Exception:
                return False
        return False


class PopupWindowManager:
    """Thread-safe native popup lifecycle manager matching Spec §5.2–§5.4 & Δ4."""

    def __init__(
        self,
        base_url: str,
        cfg: FluxConfig,
        on_focus_main: Callable[[], None],
        on_quit_app: Callable[[], None],
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._cfg = cfg
        self._on_focus_main = on_focus_main
        self._on_quit_app = on_quit_app

        self._lock = threading.RLock()
        self._enabled = False
        self._quitting = False
        self._windows: Dict[str, Any] = {}  # key -> webview.Window
        self._mini_current_id: Optional[str] = None
        self._mini_dismissed_ids: set[str] = set()
        self._mini_autoclose_timer: Optional[threading.Timer] = None
        self._mini_generation: int = 0
        self._recent_progress_starts: Deque[float] = collections.deque(maxlen=16)
        self._queue: queue.Queue[Optional[Tuple[str, Dict[str, Any]]]] = queue.Queue()
        self._worker = threading.Thread(target=self._worker_loop, name="fluxget-popups", daemon=True)
        self._worker.start()

    def enable(self) -> None:
        self._enabled = True

    def stop(self) -> None:
        self._quitting = True
        self._enabled = False
        try:
            self._queue.put_nowait(None)
        except Exception:
            pass
        with self._lock:
            for key, win in list(self._windows.items()):
                try:
                    win.destroy()
                except Exception:
                    pass
                self._windows.pop(key, None)

    def handle_event(self, event_type: str, dl_dict: Dict[str, Any]) -> None:
        if self._quitting or not self._enabled:
            return
        if event_type in ("show_main", "captured"):
            self._on_focus_main()
            return
        if event_type == "file_info":
            if getattr(self._cfg, "show_file_info_dialog", True):
                self._queue.put((event_type, dict(dl_dict or {})))
            else:
                self._on_focus_main()
            return
        if event_type == "progress" and getattr(self._cfg, "show_progress_dialog", False):
            self._queue.put((event_type, dict(dl_dict or {})))
        elif event_type == "complete" and getattr(self._cfg, "show_complete_dialog", False):
            self._queue.put((event_type, dict(dl_dict or {})))
        elif event_type in ("mini_progress", "mini_complete", "mini_error") and getattr(self._cfg, "show_mini_download_popup", True):
            self._queue.put((event_type, dict(dl_dict or {})))

    def _worker_loop(self) -> None:
        while not self._quitting:
            item = self._queue.get()
            if item is None:
                break
            event_type, dl = item
            try:
                if event_type == "file_info":
                    self._open_file_info(dl)
                elif event_type == "progress":
                    self._open_progress(dl)
                elif event_type == "complete":
                    self._open_complete(dl)
                elif event_type == "mini_progress":
                    self._open_mini_popup(dl)
                elif event_type == "mini_error":
                    self._open_mini_error(dl)
                elif event_type == "mini_complete":
                    self._schedule_mini_autoclose(dl)
            except Exception:
                pass

    def _bg_hex(self) -> str:
        theme_map = {
            "obsidian": "#090A0F",
            "fluent": "#141B26",
            "daylight": "#F6F8FB",
            "aurora": "#0C0A1D",
            "nordic": "#242B37",
            "studio": "#FAF8F5",
            "light": "#F6F8FB",
        }
        return theme_map.get(str(self._cfg.theme).lower(), "#090A0F")

    def _focus_existing(self, key: str) -> bool:
        with self._lock:
            win = self._windows.get(key)
        if win is None:
            return False
        try:
            win.show()
            win.restore()
            return True
        except Exception:
            with self._lock:
                self._windows.pop(key, None)
            return False

    def _close_key(self, key: str) -> None:
        with self._lock:
            win = self._windows.pop(key, None)
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass

    def _spawn_window(
        self,
        key: str,
        title: str,
        url: str,
        width: int,
        height: int,
        x: int,
        y: int,
        on_top: bool,
        focus: bool,
        resizable: bool = False,
        unpin_after: float = 0.0,
        frameless: bool = False,
        easy_drag: bool = True,
        custom_on_close: Optional[Callable[[], None]] = None,
    ) -> None:
        if self._focus_existing(key):
            return
        import webview  # type: ignore[import-not-found]

        def _handle_bridge_close() -> None:
            with self._lock:
                self._windows.pop(key, None)
            if custom_on_close is not None:
                try:
                    custom_on_close()
                except Exception:
                    pass

        bridge = DialogWindowBridge(
            self._cfg,
            on_focus_main=self._on_focus_main,
            on_quit_app=self._on_quit_app,
            on_close=_handle_bridge_close,
        )
        win_kwargs: Dict[str, Any] = {
            "js_api": bridge,
            "width": width,
            "height": height,
            "x": x,
            "y": y,
            "resizable": resizable,
            "on_top": on_top,
            "focus": focus,
            "background_color": self._bg_hex(),
        }
        if frameless:
            win_kwargs["frameless"] = True
            win_kwargs["easy_drag"] = easy_drag
        win = webview.create_window(title, url, **win_kwargs)
        if win is None:
            return
        bridge.attach_window(win)

        def _on_closed() -> None:
            with self._lock:
                self._windows.pop(key, None)
            if custom_on_close is not None:
                try:
                    custom_on_close()
                except Exception:
                    pass

        try:
            win.events.closed += _on_closed
        except Exception:
            pass

        with self._lock:
            self._windows[key] = win

        if unpin_after > 0:
            def _drop_pin() -> None:
                try:
                    win.on_top = False
                except Exception:
                    pass
            threading.Timer(unpin_after, _drop_pin).start()

    def _open_file_info(self, dl: Dict[str, Any]) -> None:
        dl_id = str(dl.get("id") or "")
        if not dl_id:
            return
        left, top, right, bottom = _get_work_area()
        w, h = 540, 445
        x = left + max(20, (right - left - w) // 2)
        y = top + max(20, (bottom - top - h) // 2)
        url = f"{self._base_url}/dialog.html?mode=info&id={dl_id}"
        self._spawn_window(
            f"info:{dl_id}",
            "Download file — FluxGet",
            url,
            w,
            h,
            x,
            y,
            on_top=True,
            focus=True,
            resizable=False,
        )

    def _open_progress(self, dl: Dict[str, Any]) -> None:
        dl_id = str(dl.get("id") or "")
        if not dl_id:
            return
        # Close Info dialog for this item if still open
        self._close_key(f"info:{dl_id}")

        now = time.monotonic()
        while self._recent_progress_starts and (now - self._recent_progress_starts[0]) > 5.0:
            self._recent_progress_starts.popleft()
        self._recent_progress_starts.append(now)

        left, top, right, bottom = _get_work_area()

        # Spec Δ4: group if 3+ downloads start within 5s
        if len(self._recent_progress_starts) >= 3:
            w, h = 520, 380
            x = left + max(20, (right - left - w) // 2)
            y = top + max(20, (bottom - top - h) // 2)
            url = f"{self._base_url}/dialog.html?mode=batch"
            self._spawn_window(
                "batch:active",
                "Active downloads — FluxGet",
                url,
                w,
                h,
                x,
                y,
                on_top=True,
                focus=True,
                resizable=True,
                unpin_after=0.8,
            )
            return

        w, h = 510, 385
        with self._lock:
            open_progress_count = sum(1 for k in self._windows if k.startswith("progress:"))
        offset = (open_progress_count % 4) * 26
        x = left + max(20, (right - left - w) // 2 + offset)
        y = top + max(20, (bottom - top - h) // 2 + offset)
        name = str(dl.get("filename") or "Download")
        url = f"{self._base_url}/dialog.html?mode=progress&id={dl_id}"
        self._spawn_window(
            f"progress:{dl_id}",
            f"0%  {name}",
            url,
            w,
            h,
            x,
            y,
            on_top=True,
            focus=True,
            resizable=False,
            unpin_after=0.75,
        )

    def _open_complete(self, dl: Dict[str, Any]) -> None:
        dl_id = str(dl.get("id") or "")
        if not dl_id:
            return
        self._close_key(f"progress:{dl_id}")

        left, top, right, bottom = _get_work_area()
        w, h = 440, 205
        x = max(left + 12, right - w - 16)
        y = max(top + 12, bottom - h - 16)
        url = f"{self._base_url}/dialog.html?mode=complete&id={dl_id}"
        self._spawn_window(
            f"complete:{dl_id}",
            "Download complete — FluxGet",
            url,
            w,
            h,
            x,
            y,
            on_top=True,
            focus=False,  # Spec §5.4: must never steal typing focus
            resizable=False,
        )

    def _cancel_mini_autoclose(self) -> None:
        with self._lock:
            timer = self._mini_autoclose_timer
            self._mini_autoclose_timer = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass

    def _open_mini_error(self, dl: Dict[str, Any]) -> None:
        dl_id = str(dl.get("id") or "")
        if not dl_id:
            return
        self._cancel_mini_autoclose()
        with self._lock:
            self._mini_dismissed_ids.discard(dl_id)
        self._open_mini_popup(dl)

    def _open_mini_popup(self, dl: Dict[str, Any]) -> None:
        dl_id = str(dl.get("id") or "")
        if not dl_id or dl_id in self._mini_dismissed_ids:
            return

        self._cancel_mini_autoclose()

        with self._lock:
            self._mini_generation += 1
            existing = self._windows.get("mini:current")
            cur_id = self._mini_current_id

        if existing is not None:
            if cur_id == dl_id:
                return
            try:
                existing.evaluate_js(
                    f"window.FluxMiniPopup && window.FluxMiniPopup.retarget({json.dumps(dl_id)})"
                )
                with self._lock:
                    self._mini_current_id = dl_id
                return
            except Exception:
                self._close_key("mini:current")

        left, top, right, bottom = _get_work_area()
        w, h = 428, 282
        x = max(left + 12, right - w - 16)
        y = max(top + 12, bottom - h - 16)
        name = str(dl.get("filename") or "Downloading")
        url = f"{self._base_url}/mini-popup.html?id={dl_id}"

        with self._lock:
            self._mini_current_id = dl_id

        def _on_mini_closed() -> None:
            self._cancel_mini_autoclose()
            with self._lock:
                if self._mini_current_id == dl_id:
                    self._mini_dismissed_ids.add(dl_id)
                    self._mini_current_id = None

        self._spawn_window(
            "mini:current",
            f"FluxGet · {name}",
            url,
            w,
            h,
            x,
            y,
            on_top=True,
            focus=False,
            resizable=False,
            frameless=True,
            easy_drag=False,
            custom_on_close=_on_mini_closed,
        )

    def _schedule_mini_autoclose(self, dl: Dict[str, Any]) -> None:
        dl_id = str(dl.get("id") or "")
        if not dl_id or dl_id in self._mini_dismissed_ids:
            return

        # Ensure even ultra-fast completed downloads surface briefly for confirmation
        with self._lock:
            is_open_for_item = self._mini_current_id == dl_id and "mini:current" in self._windows
        if not is_open_for_item:
            self._open_mini_popup(dl)

        self._cancel_mini_autoclose()
        with self._lock:
            gen = self._mini_generation
            is_tracking = self._mini_current_id == dl_id

        def _fallback_close() -> None:
            with self._lock:
                should_close = (
                    self._mini_generation == gen
                    and self._mini_current_id == dl_id
                    and "mini:current" in self._windows
                )
                if should_close:
                    self._mini_current_id = None
            if should_close:
                self._close_key("mini:current")

        if is_tracking:
            t = threading.Timer(8.5, _fallback_close)
            t.daemon = True
            with self._lock:
                self._mini_autoclose_timer = t
            t.start()


def _run_desktop_ui(
    url: str,
    cfg: FluxConfig,
    server: uvicorn.Server,
    bridge: DesktopBridge,
    manager: DownloadManager,
    popup_mgr: PopupWindowManager,
    state: dict[str, Any],
    start_minimized: bool = False,
) -> None:
    """Run native pywebview desktop window + dynamic pystray tray icon."""
    state["window"] = None
    state["tray"] = None

    def show_window() -> None:
        win = state.get("window")
        if win is not None:
            try:
                win.show()
                win.restore()
            except Exception:
                pass

    def _call_api(path: str, payload: Optional[dict[str, Any]] = None) -> None:
        req = urllib.request.Request(
            f"{url}{path}",
            data=json.dumps(payload or {}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-FluxGet-Token": cfg.api_token},
            method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=2.0).close()
        except Exception:
            pass

    def _set_limit(kbps: int) -> None:
        req = urllib.request.Request(
            f"{url}/api/settings",
            data=json.dumps({"global_speed_limit_bps": kbps * 1024 if kbps > 0 else 0}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-FluxGet-Token": cfg.api_token},
            method="PUT",
        )
        try:
            urllib.request.urlopen(req, timeout=2.0).close()
        except Exception:
            pass

    def quit_app() -> None:
        state["quitting"] = True
        popup_mgr.stop()
        tray = state.get("tray")
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass
        win = state.get("window")
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass
        server.should_exit = True

    try:
        import webview  # type: ignore[import-not-found]
        import pystray  # type: ignore[import-not-found]

        bg_map = {
            "obsidian": "#090A0F",
            "fluent": "#141B26",
            "daylight": "#F6F8FB",
            "aurora": "#0C0A1D",
            "nordic": "#242B37",
            "studio": "#FAF8F5",
            "light": "#F6F8FB",
        }
        bg = bg_map.get(str(cfg.theme).lower(), "#090A0F")
        window = webview.create_window(
            "FluxGet",
            url,
            js_api=bridge,
            width=1280,
            height=800,
            min_size=(960, 620),
            hidden=start_minimized,
            background_color=bg,
        )
        state["window"] = window
        bridge.attach_window(window)

        def on_closing() -> bool:
            if state["quitting"] or not getattr(cfg, "close_to_tray", True):
                state["quitting"] = True
                popup_mgr.stop()
                tray = state.get("tray")
                if tray is not None:
                    try:
                        tray.stop()
                    except Exception:
                        pass
                server.should_exit = True
                return True
            try:
                window.hide()
                return False  # Minimize to tray
            except Exception:
                return True

        window.events.closing += on_closing

        tray_image = _render_tray_glyph(progress=None)
        speed_menu = pystray.Menu(
            pystray.MenuItem("Off (Unlimited)", lambda _i, _m: _set_limit(0)),
            pystray.MenuItem("1 MB/s", lambda _i, _m: _set_limit(1024)),
            pystray.MenuItem("5 MB/s", lambda _i, _m: _set_limit(5120)),
            pystray.MenuItem("10 MB/s", lambda _i, _m: _set_limit(10240)),
        )
        menu = pystray.Menu(
            pystray.MenuItem("Open FluxGet", lambda _icon, _item: show_window(), default=True),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Pause all", lambda _icon, _item: _call_api("/api/downloads/pause-all")),
            pystray.MenuItem("Resume all", lambda _icon, _item: _call_api("/api/downloads/resume-all")),
            pystray.MenuItem("Speed limit", speed_menu),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Exit", lambda _icon, _item: quit_app()),
        )
        tray = pystray.Icon("FluxGet", tray_image, "FluxGet · Idle", menu)
        state["tray"] = tray
        threading.Thread(target=tray.run, name="fluxget-tray", daemon=True).start()

        def _tray_monitor() -> None:
            last_bucket: Optional[int] = -1
            last_title = ""
            while not state["quitting"]:
                try:
                    downloads = manager.list_downloads()
                    active = [d for d in downloads if d.status in ACTIVE_STATUSES]
                    if active:
                        total = sum(max(0, d.total_bytes) for d in active if d.total_bytes > 0)
                        done = sum(max(0, d.downloaded_bytes) for d in active if d.total_bytes > 0)
                        frac = (done / total) if total > 0 else 0.0
                        speed_bps = sum(float(d.speed_bps or 0.0) for d in active)
                        mbps = speed_bps / (1024 * 1024)
                        title = f"FluxGet · {len(active)} active · {mbps:.1f} MB/s"
                        bucket = int(round(frac * 16))
                    else:
                        frac = None  # type: ignore[assignment]
                        title = "FluxGet · Idle"
                        bucket = -2
                    if bucket != last_bucket:
                        last_bucket = bucket
                        tray.icon = _render_tray_glyph(progress=None if bucket == -2 else (bucket / 16.0))
                    if title != last_title:
                        last_title = title
                        tray.title = title
                except Exception:
                    pass
                time.sleep(1.0)

        threading.Thread(target=_tray_monitor, name="fluxget-tray-monitor", daemon=True).start()
        popup_mgr.enable()

        ico_file = get_resource_path("assets/fluxget.ico")
        start_kwargs: dict[str, Any] = {}
        if ico_file.is_file():
            start_kwargs["icon"] = str(ico_file)

        webview.start(**start_kwargs)
        state["quitting"] = True
        popup_mgr.stop()
        try:
            tray.stop()
        except Exception:
            pass
        return
    except Exception as exc:
        print(f"[FluxGet] Native window fallback ({exc})...", file=sys.stderr)

    browser = _find_app_browser()
    if browser and not start_minimized:
        try:
            started = time.monotonic()
            proc = subprocess.Popen([browser, f"--app={url}"])
            proc.wait()
            if time.monotonic() - started > 3.0:
                return
        except Exception as exc:
            print(f"[FluxGet] Browser launch failed ({exc}).", file=sys.stderr)

    try:
        while not server.should_exit:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass


def main(argv: Optional[list[str]] = None) -> int:
    _ensure_stdio_for_windowed()
    _set_windows_app_id()
    cfg = FluxConfig.load()

    parser = argparse.ArgumentParser(description="FluxGet Download Manager")
    parser.add_argument("--headless", action="store_true", help="Run server without opening a GUI window")
    parser.add_argument("--daemon", action="store_true", help="Run quietly as a background daemon")
    parser.add_argument("--minimized", action="store_true", help="Start minimized in system tray")
    parser.add_argument("--host", default=cfg.host or DEFAULT_HOST, help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=cfg.port or DEFAULT_PORT, help="Bind port (default: 17890)")
    args = parser.parse_args(argv)

    cfg.host = args.host
    cfg.port = args.port

    mutex_handle: Optional[int] = None
    if not args.headless and not args.daemon:
        sync_windows_autostart(bool(getattr(cfg, "start_with_windows", True)))
        mutex_handle = acquire_single_instance_mutex()
        if mutex_handle is None:
            _notify_existing_instance(cfg, args.host, args.port)
            return 0

    bridge = DesktopBridge(cfg)
    ui_state: dict[str, Any] = {"window": None, "quitting": False, "tray": None}

    def _on_show_window() -> None:
        win = ui_state.get("window")
        if win is not None:
            try:
                win.show()
                win.restore()
            except Exception:
                pass

    connect_host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    base_url = f"http://{connect_host}:{args.port}"

    server_ref: dict[str, Optional[uvicorn.Server]] = {"server": None}
    popup_mgr_ref: dict[str, Optional[PopupWindowManager]] = {"mgr": None}

    def _quit_from_popup() -> None:
        ui_state["quitting"] = True
        if popup_mgr_ref["mgr"] is not None:
            popup_mgr_ref["mgr"].stop()
        tray = ui_state.get("tray")
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass
        win = ui_state.get("window")
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass
        if server_ref["server"] is not None:
            server_ref["server"].should_exit = True

    popup_mgr = PopupWindowManager(
        base_url=base_url,
        cfg=cfg,
        on_focus_main=_on_show_window,
        on_quit_app=_quit_from_popup,
    )
    popup_mgr_ref["mgr"] = popup_mgr

    manager = DownloadManager(cfg=cfg)
    app = create_app(
        manager,
        on_show_window=_on_show_window,
        on_popup_event=None if (args.headless or args.daemon) else popup_mgr.handle_event,
    )

    log_level = "warning" if (args.daemon or is_frozen()) else "info"
    uv_config = uvicorn.Config(
        app=app,
        host=args.host,
        port=args.port,
        log_level=log_level,
        log_config=None,
        access_log=False,
    )
    server = uvicorn.Server(uv_config)
    server_ref["server"] = server

    server_thread = threading.Thread(target=server.run, name="fluxget-uvicorn", daemon=True)
    server_thread.start()

    health_url = f"{base_url}/api/health"
    if not _wait_for_health(health_url, timeout=15.0):
        print("[FluxGet] Server failed to start in time.", file=sys.stderr)
        popup_mgr.stop()
        server.should_exit = True
        server_thread.join(timeout=5.0)
        release_single_instance_mutex(mutex_handle)
        return 1

    def _handle_signal(_signum: int, _frame: object) -> None:
        popup_mgr.stop()
        server.should_exit = True

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    try:
        if args.headless or args.daemon:
            if not args.daemon:
                print(f"[FluxGet] Running headless at {base_url}")
            while server_thread.is_alive() and not server.should_exit:
                time.sleep(0.5)
        else:
            _run_desktop_ui(
                base_url,
                cfg,
                server,
                bridge,
                manager,
                popup_mgr,
                ui_state,
                start_minimized=args.minimized,
            )
    except KeyboardInterrupt:
        pass
    finally:
        popup_mgr.stop()
        server.should_exit = True
        server_thread.join(timeout=8.0)
        release_single_instance_mutex(mutex_handle)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
