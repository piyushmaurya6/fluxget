"""Filename parsing (RFC 5987), sanitization, categorization, and collision handling."""

from __future__ import annotations

import mimetypes
import os
import re
from pathlib import Path
from typing import Dict, Optional, Tuple
from urllib.parse import unquote, urlparse

from .config import FluxConfig

INVALID_WIN_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RESERVED_WIN_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

EXTRA_MIME_EXT: Dict[str, str] = {
    "application/x-msdownload": ".exe",
    "application/x-msi": ".msi",
    "application/vnd.apple.mpegurl": ".mp4",
    "application/x-mpegurl": ".mp4",
    "application/dash+xml": ".mp4",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/x-matroska": ".mkv",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "application/zip": ".zip",
    "application/x-7z-compressed": ".7z",
    "application/x-rar-compressed": ".rar",
    "application/pdf": ".pdf",
    "application/octet-stream": "",
}


def parse_content_disposition(header_val: str) -> Optional[str]:
    """Extract filename from Content-Disposition supporting RFC 5987 filename* and quoted filename."""
    if not header_val:
        return None

    # RFC 5987: filename*=utf-8''encoded%20name.zip
    m_ext = re.search(r"filename\*\s*=\s*([^;]+)", header_val, re.IGNORECASE)
    if m_ext:
        raw = m_ext.group(1).strip().strip('"').strip("'")
        if "''" in raw:
            charset, _, encoded = raw.partition("''")
            try:
                return unquote(encoded, encoding=charset or "utf-8", errors="replace")
            except Exception:
                return unquote(encoded)
        return unquote(raw)

    # Standard quoted or unquoted filename=...
    m_q = re.search(r'filename\s*=\s*"([^"]+)"', header_val, re.IGNORECASE)
    if m_q:
        return unquote(m_q.group(1).strip())

    m_u = re.search(r"filename\s*=\s*([^;\s]+)", header_val, re.IGNORECASE)
    if m_u:
        return unquote(m_u.group(1).strip().strip("'\""))

    return None


def sanitize_filename(name: str, fallback: str = "download.bin") -> str:
    """Produce a safe Windows/cross-platform filename <= 200 chars preserving extension."""
    cleaned = os.path.basename(name.strip().replace("\\", "/"))
    cleaned = INVALID_WIN_CHARS.sub("_", cleaned).strip(" .")
    if not cleaned:
        cleaned = fallback

    stem, ext = os.path.splitext(cleaned)
    if stem.upper() in RESERVED_WIN_NAMES:
        stem = f"_{stem}"

    max_len = 200
    if len(stem) + len(ext) > max_len:
        stem = stem[: max(1, max_len - len(ext))]
    result = f"{stem}{ext}"
    return result or fallback


def infer_filename(
    url: str,
    content_disposition: str = "",
    mime_type: str = "",
    explicit_filename: str = "",
) -> str:
    if explicit_filename:
        return sanitize_filename(explicit_filename)

    cd_name = parse_content_disposition(content_disposition)
    if cd_name:
        return sanitize_filename(cd_name)

    parsed = urlparse(url)
    path_name = unquote(os.path.basename(parsed.path.rstrip("/")))
    if path_name:
        stem, ext = os.path.splitext(path_name)
        if not ext and mime_type:
            guessed = EXTRA_MIME_EXT.get(mime_type.split(";")[0].strip().lower()) or mimetypes.guess_extension(
                mime_type.split(";")[0].strip().lower()
            )
            if guessed:
                path_name = f"{path_name}{guessed}"
        return sanitize_filename(path_name)

    base_mime = mime_type.split(";")[0].strip().lower()
    ext = EXTRA_MIME_EXT.get(base_mime) or mimetypes.guess_extension(base_mime) or ".bin"
    return sanitize_filename(f"download{ext}")


def categorize_file(filename: str, mime_type: str, cfg: FluxConfig) -> str:
    """Classify a file into one of FluxGet's configured categories."""
    ext = os.path.splitext(filename)[1].lstrip(".").lower()
    base_mime = (mime_type or "").split(";")[0].strip().lower()

    for cat_name, rules in cfg.categories.items():
        if cat_name == "General":
            continue
        exts = [str(e).lower().lstrip(".") for e in rules.get("extensions", [])]  # type: ignore[arg-type]
        if ext and ext in exts:
            return cat_name

    if base_mime:
        for cat_name, rules in cfg.categories.items():
            if cat_name == "General":
                continue
            mimes = [str(m).lower() for m in rules.get("mimes", [])]  # type: ignore[arg-type]
            if base_mime in mimes:
                return cat_name
        if base_mime.startswith("video/"):
            return "Video"
        if base_mime.startswith("audio/"):
            return "Music"

    return "General"


def resolve_destination_path(
    save_dir: str,
    filename: str,
    collision_policy: str = "rename",
) -> Tuple[Path, bool]:
    """Return (resolved_path, should_skip) honoring rename | overwrite | skip."""
    directory = Path(save_dir)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / filename

    if not target.exists():
        return target, False

    if collision_policy == "overwrite":
        return target, False

    if collision_policy == "skip":
        return target, True

    stem, ext = os.path.splitext(filename)
    idx = 1
    while True:
        candidate = directory / f"{stem} ({idx}){ext}"
        if not candidate.exists():
            return candidate, False
        idx += 1
