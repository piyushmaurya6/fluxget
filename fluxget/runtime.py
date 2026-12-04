"""Frozen-binary runtime helpers, resource resolution, and Windows single-instance mutex."""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path
from typing import Optional


def is_frozen() -> bool:
    """Return True when running inside a PyInstaller frozen executable."""
    return bool(getattr(sys, "frozen", False))


def get_app_dir() -> Path:
    """Return directory containing FluxGet.exe when frozen, or repo root in dev."""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_resource_path(rel_path: str) -> Path:
    """Resolve bundled data path across PyInstaller _MEIPASS, app_dir, and repo root."""
    rel = Path(rel_path)
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidate = Path(meipass) / rel
        if candidate.exists():
            return candidate
    app_candidate = get_app_dir() / rel
    if app_candidate.exists():
        return app_candidate
    return Path(__file__).resolve().parent.parent / rel


def acquire_single_instance_mutex(name: str = "Local\\FluxGetDesktopMutex") -> Optional[int]:
    """Acquire a named Win32 mutex; returns handle if primary instance, None if already running."""
    if sys.platform != "win32":
        return 1
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        handle = kernel32.CreateMutexW(None, False, name)
        last_err = kernel32.GetLastError()
        if not handle:
            return None
        if last_err == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return None
        return int(handle)
    except Exception:
        return 1


def release_single_instance_mutex(handle: Optional[int]) -> None:
    """Close a previously acquired Win32 mutex handle."""
    if sys.platform != "win32" or not handle or handle == 1:
        return
    try:
        ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))  # type: ignore[attr-defined]
    except Exception:
        pass
