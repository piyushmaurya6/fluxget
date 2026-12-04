"""Configuration management for FluxGet."""

from __future__ import annotations

import json
import os
import secrets
import shutil
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Dict, List


DEFAULT_PORT = 17890
DEFAULT_HOST = "127.0.0.1"
VALID_THEMES = ("obsidian", "fluent", "daylight", "aurora", "nordic", "studio")


def normalize_theme(value: object) -> str:
    raw = str(value or "").strip().lower()
    if raw in VALID_THEMES:
        return raw
    if raw in ("light",):
        return "daylight"
    if raw in ("system", "dark", ""):
        return "obsidian"
    return "obsidian"


def get_data_dir() -> Path:
    override = os.environ.get("FLUXGET_DATA_DIR")
    if override:
        p = Path(override)
    else:
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            p = Path(local_app) / "FluxGet"
        else:
            p = Path.home() / ".fluxget"
    p.mkdir(parents=True, exist_ok=True)
    return p


def get_default_download_dir() -> Path:
    override = os.environ.get("FLUXGET_DOWNLOAD_DIR")
    if override:
        p = Path(override)
    else:
        p = Path.home() / "Downloads" / "FluxGet"
    p.mkdir(parents=True, exist_ok=True)
    return p


from .runtime import get_app_dir


def find_ffmpeg() -> str:
    app_ff = get_app_dir() / "ffmpeg.exe"
    if app_ff.is_file():
        return str(app_ff)
    found = shutil.which("ffmpeg")
    if found:
        return found
    candidates = [
        Path.home() / ".local" / "bin" / "ffmpeg.exe",
        Path("C:/ffmpeg/bin/ffmpeg.exe"),
        Path("C:/Program Files/ffmpeg/bin/ffmpeg.exe"),
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    return "ffmpeg"


def find_ffprobe() -> str:
    app_fp = get_app_dir() / "ffprobe.exe"
    if app_fp.is_file():
        return str(app_fp)
    found = shutil.which("ffprobe")
    if found:
        return found
    candidates = [
        Path.home() / ".local" / "bin" / "ffprobe.exe",
        Path("C:/ffmpeg/bin/ffprobe.exe"),
        Path("C:/Program Files/ffmpeg/bin/ffprobe.exe"),
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    return "ffprobe"


DEFAULT_CATEGORIES: Dict[str, Dict[str, object]] = {
    "Compressed": {
        "extensions": ["zip", "rar", "7z", "tar", "gz", "bz2", "xz", "zst", "arj", "ace", "cab", "iso", "img"],
        "mimes": ["application/zip", "application/x-rar-compressed", "application/x-7z-compressed", "application/gzip", "application/x-tar"],
        "subdir": "Compressed",
    },
    "Documents": {
        "extensions": ["pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "csv", "md", "rtf", "epub", "odt"],
        "mimes": ["application/pdf", "application/msword", "text/plain", "text/csv"],
        "subdir": "Documents",
    },
    "Music": {
        "extensions": ["mp3", "wav", "flac", "aac", "ogg", "m4a", "wma", "opus", "aiff"],
        "mimes": ["audio/mpeg", "audio/wav", "audio/flac", "audio/aac", "audio/ogg", "audio/mp4"],
        "subdir": "Music",
    },
    "Programs": {
        "extensions": ["exe", "msi", "msix", "dmg", "pkg", "deb", "rpm", "appimage", "apk", "bat", "ps1"],
        "mimes": ["application/x-msdownload", "application/x-msi", "application/vnd.android.package-archive"],
        "subdir": "Programs",
    },
    "Video": {
        "extensions": ["mp4", "mkv", "webm", "avi", "mov", "wmv", "flv", "m4v", "ts", "m2ts", "3gp", "mpg", "mpeg", "ogv"],
        "mimes": ["video/mp4", "video/webm", "video/x-matroska", "video/quicktime", "video/x-msvideo"],
        "subdir": "Video",
    },
    "General": {
        "extensions": [],
        "mimes": [],
        "subdir": "General",
    },
}

DEFAULT_MONITORED_EXTENSIONS: List[str] = sorted({
    ext
    for cat, info in DEFAULT_CATEGORIES.items()
    for ext in info["extensions"]  # type: ignore[index]
} | {"bin", "dll", "whl", "jar", "torrent"})


@dataclass
class FluxConfig:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    api_token: str = field(default_factory=lambda: secrets.token_hex(32))
    download_dir: str = field(default_factory=lambda: str(get_default_download_dir()))
    temp_dir: str = field(default_factory=lambda: str(get_data_dir() / "parts"))
    max_connections_per_download: int = 8
    min_split_size: int = 256 * 1024  # 256 KB
    retry_max: int = 5
    retry_backoff_base: float = 0.75
    global_speed_limit_bps: int = 0  # 0 = unlimited
    hourly_quota_bytes: int = 0      # 0 = unlimited
    default_collision_policy: str = "rename"  # rename | overwrite | skip
    auto_categorize: bool = True
    theme: str = "obsidian"  # obsidian | fluent | daylight | aurora | nordic | studio
    layout_mode: str = "list"  # list | cards
    github_repo: str = "piyushmaurya6/fluxget"
    auto_check_updates: bool = True
    bring_to_front_on_capture: bool = True
    row_density: str = "default"  # compact | default | comfortable
    toolbar_size: str = "large"  # large | small
    show_menu_bar: bool = False
    show_details_strip: bool = False
    show_file_info_dialog: bool = True
    show_progress_dialog: bool = False
    show_complete_dialog: bool = False
    prefetch_in_dialog: bool = True
    skip_dialog_categories: List[str] = field(default_factory=list)
    sound_on_complete: bool = True
    min_capture_size_kb: int = 256
    clipboard_monitoring: bool = False
    close_to_tray: bool = True
    proxy_mode: str = "system"  # none | system | manual
    proxy_url: str = ""
    monitored_extensions: List[str] = field(default_factory=lambda: list(DEFAULT_MONITORED_EXTENSIONS))
    categories: Dict[str, Dict[str, object]] = field(default_factory=lambda: json.loads(json.dumps(DEFAULT_CATEGORIES)))

    @classmethod
    def config_path(cls) -> Path:
        return get_data_dir() / "config.json"

    @classmethod
    def load(cls) -> "FluxConfig":
        path = cls.config_path()
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                cfg = cls()
                for k, v in raw.items():
                    if hasattr(cfg, k):
                        setattr(cfg, k, v)
                cfg.theme = normalize_theme(cfg.theme)
                if cfg.layout_mode not in ("list", "cards"):
                    cfg.layout_mode = "list"
                if not cfg.api_token:
                    cfg.api_token = secrets.token_hex(32)
                Path(cfg.download_dir).mkdir(parents=True, exist_ok=True)
                Path(cfg.temp_dir).mkdir(parents=True, exist_ok=True)
                return cfg
            except Exception:
                pass
        cfg = cls()
        cfg.save()
        return cfg

    def save(self) -> None:
        Path(self.download_dir).mkdir(parents=True, exist_ok=True)
        Path(self.temp_dir).mkdir(parents=True, exist_ok=True)
        self.config_path().write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")

    def to_public_dict(self) -> dict:
        d = asdict(self)
        return d
