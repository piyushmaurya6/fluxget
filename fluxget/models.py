"""Data models for FluxGet downloads, segments, queues, and media streams."""

from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional


@dataclass
class SegmentRecord:
    id: Optional[int]
    download_id: str
    seg_index: int
    start_byte: int
    end_byte: int
    current_byte: int
    status: str = "pending"  # pending | active | completed | error

    @property
    def remaining(self) -> int:
        return max(0, self.end_byte - self.current_byte + 1)

    @property
    def downloaded(self) -> int:
        return max(0, min(self.end_byte - self.start_byte + 1, self.current_byte - self.start_byte))

    def to_dict(self) -> Dict[str, Any]:
        total = max(0, self.end_byte - self.start_byte + 1)
        return {
            "id": self.id,
            "download_id": self.download_id,
            "seg_index": self.seg_index,
            "start_byte": self.start_byte,
            "end_byte": self.end_byte,
            "current_byte": self.current_byte,
            "status": self.status,
            "total": total,
            "downloaded": self.downloaded,
        }


@dataclass
class DownloadRecord:
    id: str
    url: str
    final_url: str = ""
    referer: str = ""
    page_url: str = ""
    filename: str = ""
    save_dir: str = ""
    final_path: str = ""
    temp_path: str = ""
    category: str = "General"
    description: str = ""
    mime_type: str = ""
    headers: Dict[str, str] = field(default_factory=dict)
    cookies: str = ""
    user_agent: str = "FluxGet/1.0"
    method: str = "GET"
    post_body_b64: str = ""
    total_bytes: int = -1
    downloaded_bytes: int = 0
    etag: str = ""
    last_modified: str = ""
    supports_range: bool = False
    status: str = "queued"  # queued|probing|downloading|paused|merging|muxing|completed|error|expired
    error_message: str = ""
    max_connections: int = 8
    speed_limit_bps: int = 0
    queue_id: str = "main"
    stream_type: str = "direct"  # direct | ftp | hls | dash
    stream_meta: Dict[str, Any] = field(default_factory=dict)
    collision_policy: str = "rename"
    speed_bps: float = 0.0
    eta_seconds: Optional[float] = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    completed_at: Optional[float] = None
    segments: List[SegmentRecord] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["segments"] = [s.to_dict() for s in self.segments]
        return d


@dataclass
class QueueRecord:
    id: str
    name: str
    max_concurrent: int = 4
    is_running: bool = True
    schedule: Dict[str, Any] = field(default_factory=lambda: {
        "enabled": False,
        "start_time": "",   # "HH:MM"
        "stop_time": "",    # "HH:MM"
        "days": [0, 1, 2, 3, 4, 5, 6],
        "last_start_day": "",
        "last_stop_day": "",
    })
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class MediaVariant:
    id: str
    stream_type: str  # hls | dash | direct
    url: str
    label: str
    resolution: str = ""
    width: int = 0
    height: int = 0
    bandwidth: int = 0
    codecs: str = ""
    mime_type: str = ""
    audio_url: str = ""
    has_video: bool = True
    has_audio: bool = True
    duration: float = 0.0
    segment_count: int = 0
    estimated_bytes: int = 0
    meta: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
