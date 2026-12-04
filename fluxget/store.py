"""SQLite WAL persistence layer for FluxGet."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import get_data_dir
from .models import DownloadRecord, QueueRecord, SegmentRecord


class FluxStore:
    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = db_path or (get_data_dir() / "fluxget.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS downloads (
                id TEXT PRIMARY KEY,
                url TEXT NOT NULL,
                final_url TEXT NOT NULL DEFAULT '',
                referer TEXT NOT NULL DEFAULT '',
                page_url TEXT NOT NULL DEFAULT '',
                filename TEXT NOT NULL DEFAULT '',
                save_dir TEXT NOT NULL DEFAULT '',
                final_path TEXT NOT NULL DEFAULT '',
                temp_path TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT 'General',
                description TEXT NOT NULL DEFAULT '',
                mime_type TEXT NOT NULL DEFAULT '',
                headers_json TEXT NOT NULL DEFAULT '{}',
                cookies TEXT NOT NULL DEFAULT '',
                user_agent TEXT NOT NULL DEFAULT 'FluxGet/1.0',
                method TEXT NOT NULL DEFAULT 'GET',
                post_body_b64 TEXT NOT NULL DEFAULT '',
                total_bytes INTEGER NOT NULL DEFAULT -1,
                downloaded_bytes INTEGER NOT NULL DEFAULT 0,
                etag TEXT NOT NULL DEFAULT '',
                last_modified TEXT NOT NULL DEFAULT '',
                supports_range INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'queued',
                error_message TEXT NOT NULL DEFAULT '',
                max_connections INTEGER NOT NULL DEFAULT 8,
                speed_limit_bps INTEGER NOT NULL DEFAULT 0,
                queue_id TEXT NOT NULL DEFAULT 'main',
                stream_type TEXT NOT NULL DEFAULT 'direct',
                stream_meta_json TEXT NOT NULL DEFAULT '{}',
                collision_policy TEXT NOT NULL DEFAULT 'rename',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                completed_at REAL
            );

            CREATE TABLE IF NOT EXISTS segments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                download_id TEXT NOT NULL,
                seg_index INTEGER NOT NULL,
                start_byte INTEGER NOT NULL,
                end_byte INTEGER NOT NULL,
                current_byte INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                FOREIGN KEY (download_id) REFERENCES downloads(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_segments_dl ON segments(download_id, seg_index);

            CREATE TABLE IF NOT EXISTS queues (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                max_concurrent INTEGER NOT NULL DEFAULT 4,
                is_running INTEGER NOT NULL DEFAULT 1,
                schedule_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS quota_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp REAL NOT NULL,
                bytes_count INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_quota_ts ON quota_usage(timestamp);

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL
            );
            """
        )
        try:
            self._conn.execute("ALTER TABLE downloads ADD COLUMN description TEXT NOT NULL DEFAULT ''")
        except sqlite3.OperationalError:
            pass
        now = time.time()
        self._conn.execute(
            "INSERT OR IGNORE INTO queues (id, name, max_concurrent, is_running, schedule_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("main", "Main Download Queue", 4, 1, json.dumps({"enabled": False, "start_time": "", "stop_time": "", "days": [0, 1, 2, 3, 4, 5, 6]}), now),
        )
        self._conn.execute(
            "INSERT OR IGNORE INTO queues (id, name, max_concurrent, is_running, schedule_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("media", "Media & Streams Queue", 2, 1, json.dumps({"enabled": False, "start_time": "", "stop_time": "", "days": [0, 1, 2, 3, 4, 5, 6]}), now),
        )
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------- Downloads ----------

    def save_download(self, dl: DownloadRecord) -> None:
        with self._lock:
            dl.updated_at = time.time()
            self._conn.execute(
                """
                INSERT INTO downloads (
                    id, url, final_url, referer, page_url, filename, save_dir, final_path, temp_path,
                    category, description, mime_type, headers_json, cookies, user_agent, method, post_body_b64,
                    total_bytes, downloaded_bytes, etag, last_modified, supports_range, status,
                    error_message, max_connections, speed_limit_bps, queue_id, stream_type,
                    stream_meta_json, collision_policy, created_at, updated_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    url=excluded.url,
                    final_url=excluded.final_url,
                    referer=excluded.referer,
                    page_url=excluded.page_url,
                    filename=excluded.filename,
                    save_dir=excluded.save_dir,
                    final_path=excluded.final_path,
                    temp_path=excluded.temp_path,
                    category=excluded.category,
                    description=excluded.description,
                    mime_type=excluded.mime_type,
                    headers_json=excluded.headers_json,
                    cookies=excluded.cookies,
                    user_agent=excluded.user_agent,
                    method=excluded.method,
                    post_body_b64=excluded.post_body_b64,
                    total_bytes=excluded.total_bytes,
                    downloaded_bytes=excluded.downloaded_bytes,
                    etag=excluded.etag,
                    last_modified=excluded.last_modified,
                    supports_range=excluded.supports_range,
                    status=excluded.status,
                    error_message=excluded.error_message,
                    max_connections=excluded.max_connections,
                    speed_limit_bps=excluded.speed_limit_bps,
                    queue_id=excluded.queue_id,
                    stream_type=excluded.stream_type,
                    stream_meta_json=excluded.stream_meta_json,
                    collision_policy=excluded.collision_policy,
                    updated_at=excluded.updated_at,
                    completed_at=excluded.completed_at
                """,
                (
                    dl.id, dl.url, dl.final_url, dl.referer, dl.page_url, dl.filename, dl.save_dir,
                    dl.final_path, dl.temp_path, dl.category, dl.description, dl.mime_type,
                    json.dumps(dl.headers), dl.cookies, dl.user_agent, dl.method, dl.post_body_b64,
                    dl.total_bytes, dl.downloaded_bytes, dl.etag, dl.last_modified,
                    1 if dl.supports_range else 0, dl.status, dl.error_message,
                    dl.max_connections, dl.speed_limit_bps, dl.queue_id, dl.stream_type,
                    json.dumps(dl.stream_meta), dl.collision_policy,
                    dl.created_at, dl.updated_at, dl.completed_at,
                ),
            )
            self._conn.commit()

    def replace_segments(self, download_id: str, segments: List[SegmentRecord]) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM segments WHERE download_id = ?", (download_id,))
            for seg in segments:
                cur = self._conn.execute(
                    """
                    INSERT INTO segments (download_id, seg_index, start_byte, end_byte, current_byte, status)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (download_id, seg.seg_index, seg.start_byte, seg.end_byte, seg.current_byte, seg.status),
                )
                seg.id = cur.lastrowid
            self._conn.commit()

    def update_download_progress(self, download_id: str, downloaded_bytes: int, segments: List[SegmentRecord]) -> None:
        with self._lock:
            now = time.time()
            self._conn.execute(
                "UPDATE downloads SET downloaded_bytes = ?, updated_at = ? WHERE id = ?",
                (downloaded_bytes, now, download_id),
            )
            for seg in segments:
                if seg.id is not None:
                    self._conn.execute(
                        "UPDATE segments SET start_byte = ?, end_byte = ?, current_byte = ?, status = ? WHERE id = ?",
                        (seg.start_byte, seg.end_byte, seg.current_byte, seg.status, seg.id),
                    )
            self._conn.commit()

    def _row_to_download(self, row: sqlite3.Row, seg_rows: List[sqlite3.Row]) -> DownloadRecord:
        segments = [
            SegmentRecord(
                id=sr["id"],
                download_id=sr["download_id"],
                seg_index=sr["seg_index"],
                start_byte=sr["start_byte"],
                end_byte=sr["end_byte"],
                current_byte=sr["current_byte"],
                status=sr["status"],
            )
            for sr in seg_rows
        ]
        return DownloadRecord(
            id=row["id"],
            url=row["url"],
            final_url=row["final_url"],
            referer=row["referer"],
            page_url=row["page_url"],
            filename=row["filename"],
            save_dir=row["save_dir"],
            final_path=row["final_path"],
            temp_path=row["temp_path"],
            category=row["category"],
            description=row["description"] if "description" in row.keys() else "",
            mime_type=row["mime_type"],
            headers=json.loads(row["headers_json"] or "{}"),
            cookies=row["cookies"],
            user_agent=row["user_agent"],
            method=row["method"],
            post_body_b64=row["post_body_b64"],
            total_bytes=row["total_bytes"],
            downloaded_bytes=row["downloaded_bytes"],
            etag=row["etag"],
            last_modified=row["last_modified"],
            supports_range=bool(row["supports_range"]),
            status=row["status"],
            error_message=row["error_message"],
            max_connections=row["max_connections"],
            speed_limit_bps=row["speed_limit_bps"],
            queue_id=row["queue_id"],
            stream_type=row["stream_type"],
            stream_meta=json.loads(row["stream_meta_json"] or "{}"),
            collision_policy=row["collision_policy"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            completed_at=row["completed_at"],
            segments=segments,
        )

    def get_download(self, download_id: str) -> Optional[DownloadRecord]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM downloads WHERE id = ?", (download_id,)).fetchone()
            if not row:
                return None
            seg_rows = self._conn.execute(
                "SELECT * FROM segments WHERE download_id = ? ORDER BY seg_index ASC",
                (download_id,),
            ).fetchall()
            return self._row_to_download(row, seg_rows)

    def list_downloads(self) -> List[DownloadRecord]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM downloads ORDER BY created_at DESC").fetchall()
            all_segs = self._conn.execute("SELECT * FROM segments ORDER BY seg_index ASC").fetchall()
            seg_map: Dict[str, List[sqlite3.Row]] = {}
            for sr in all_segs:
                seg_map.setdefault(sr["download_id"], []).append(sr)
            return [self._row_to_download(r, seg_map.get(r["id"], [])) for r in rows]

    def delete_download(self, download_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM downloads WHERE id = ?", (download_id,))
            self._conn.commit()

    # ---------- Queues ----------

    def list_queues(self) -> List[QueueRecord]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM queues ORDER BY created_at ASC").fetchall()
            return [
                QueueRecord(
                    id=r["id"],
                    name=r["name"],
                    max_concurrent=r["max_concurrent"],
                    is_running=bool(r["is_running"]),
                    schedule=json.loads(r["schedule_json"] or "{}"),
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    def get_queue(self, queue_id: str) -> Optional[QueueRecord]:
        with self._lock:
            r = self._conn.execute("SELECT * FROM queues WHERE id = ?", (queue_id,)).fetchone()
            if not r:
                return None
            return QueueRecord(
                id=r["id"],
                name=r["name"],
                max_concurrent=r["max_concurrent"],
                is_running=bool(r["is_running"]),
                schedule=json.loads(r["schedule_json"] or "{}"),
                created_at=r["created_at"],
            )

    def save_queue(self, q: QueueRecord) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO queues (id, name, max_concurrent, is_running, schedule_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name,
                    max_concurrent=excluded.max_concurrent,
                    is_running=excluded.is_running,
                    schedule_json=excluded.schedule_json
                """,
                (q.id, q.name, q.max_concurrent, 1 if q.is_running else 0, json.dumps(q.schedule), q.created_at),
            )
            self._conn.commit()

    def delete_queue(self, queue_id: str) -> None:
        if queue_id in ("main", "media"):
            return
        with self._lock:
            self._conn.execute("UPDATE downloads SET queue_id = 'main' WHERE queue_id = ?", (queue_id,))
            self._conn.execute("DELETE FROM queues WHERE id = ?", (queue_id,))
            self._conn.commit()

    # ---------- Quota ----------

    def record_quota_bytes(self, byte_count: int, ts: Optional[float] = None) -> None:
        if byte_count <= 0:
            return
        with self._lock:
            now = ts or time.time()
            self._conn.execute("INSERT INTO quota_usage (timestamp, bytes_count) VALUES (?, ?)", (now, int(byte_count)))
            cutoff = now - 3600.0
            self._conn.execute("DELETE FROM quota_usage WHERE timestamp < ?", (cutoff,))
            self._conn.commit()

    def get_hourly_quota_used(self, now: Optional[float] = None) -> int:
        with self._lock:
            cur_ts = now or time.time()
            cutoff = cur_ts - 3600.0
            row = self._conn.execute(
                "SELECT COALESCE(SUM(bytes_count), 0) AS total FROM quota_usage WHERE timestamp >= ?",
                (cutoff,),
            ).fetchone()
            return int(row["total"]) if row else 0

    def reset_quota(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM quota_usage")
            self._conn.commit()
