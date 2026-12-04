"""Download queue orchestration, 5-second local scheduler, and link import/export."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

from .models import DownloadRecord, QueueRecord
from .store import FluxStore

ACTIVE_STATUSES = {"probing", "downloading", "merging", "muxing"}
URL_SCHEME_RE = re.compile(r"^(https?|ftps?)://", re.IGNORECASE)
EF2_BLOCK_RE = re.compile(r"<\s*\r?\n(.*?)\r?\n\s*>", re.DOTALL)


def _default_schedule() -> Dict[str, Any]:
    return {
        "enabled": False,
        "start_time": "",
        "stop_time": "",
        "days": [0, 1, 2, 3, 4, 5, 6],
        "last_start_day": "",
        "last_stop_day": "",
    }


def _normalize_schedule(
    incoming: Optional[Dict[str, Any]],
    existing: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    merged = _default_schedule()
    if existing:
        merged.update(existing)
    if incoming:
        for key in ("enabled", "start_time", "stop_time", "days", "last_start_day", "last_stop_day"):
            if key in incoming:
                merged[key] = incoming[key]
    merged["enabled"] = bool(merged.get("enabled", False))
    merged["start_time"] = str(merged.get("start_time") or "").strip()
    merged["stop_time"] = str(merged.get("stop_time") or "").strip()
    raw_days = merged.get("days")
    if isinstance(raw_days, list):
        merged["days"] = [int(d) for d in raw_days if isinstance(d, (int, str)) and 0 <= int(d) <= 6]
    else:
        merged["days"] = [0, 1, 2, 3, 4, 5, 6]
    return merged


class QueueManager:
    """Manages download queues, concurrency limits, time-based scheduling, and link import/export."""

    SCHEDULER_INTERVAL_SECONDS = 5.0

    def __init__(self, store: FluxStore) -> None:
        self.store = store

    def list_queues(self) -> List[QueueRecord]:
        return self.store.list_queues()

    def get_queue(self, queue_id: str) -> Optional[QueueRecord]:
        return self.store.get_queue(queue_id)

    def create_queue(
        self,
        name: str,
        max_concurrent: int = 4,
        is_running: bool = True,
        schedule: Optional[Dict[str, Any]] = None,
        queue_id: Optional[str] = None,
    ) -> QueueRecord:
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("Queue name cannot be empty")
        qid = (queue_id or "").strip() or self._generate_queue_id(clean_name)
        if self.store.get_queue(qid) is not None:
            qid = f"{qid}-{uuid.uuid4().hex[:6]}"
        q = QueueRecord(
            id=qid,
            name=clean_name,
            max_concurrent=max(1, int(max_concurrent)),
            is_running=bool(is_running),
            schedule=_normalize_schedule(schedule),
        )
        self.store.save_queue(q)
        return q

    def _generate_queue_id(self, name: str) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
        return slug[:24] if slug else uuid.uuid4().hex[:8]

    def update_queue(
        self,
        queue_id: str,
        name: Optional[str] = None,
        max_concurrent: Optional[int] = None,
        is_running: Optional[bool] = None,
        schedule: Optional[Dict[str, Any]] = None,
    ) -> QueueRecord:
        q = self.store.get_queue(queue_id)
        if q is None:
            raise KeyError(f"Queue not found: {queue_id}")
        if name is not None:
            clean_name = name.strip()
            if not clean_name:
                raise ValueError("Queue name cannot be empty")
            q.name = clean_name
        if max_concurrent is not None:
            q.max_concurrent = max(1, int(max_concurrent))
        if is_running is not None:
            q.is_running = bool(is_running)
        if schedule is not None:
            q.schedule = _normalize_schedule(schedule, q.schedule)
        self.store.save_queue(q)
        return q

    def delete_queue(self, queue_id: str) -> None:
        if queue_id in ("main", "media"):
            raise ValueError(f"Built-in queue '{queue_id}' cannot be deleted")
        if self.store.get_queue(queue_id) is None:
            raise KeyError(f"Queue not found: {queue_id}")
        self.store.delete_queue(queue_id)

    def start_queue(self, queue_id: str) -> QueueRecord:
        q = self.store.get_queue(queue_id)
        if q is None:
            raise KeyError(f"Queue not found: {queue_id}")
        q.is_running = True
        self.store.save_queue(q)
        return q

    def stop_queue(self, queue_id: str) -> QueueRecord:
        q = self.store.get_queue(queue_id)
        if q is None:
            raise KeyError(f"Queue not found: {queue_id}")
        q.is_running = False
        self.store.save_queue(q)
        return q

    def select_next_to_start(
        self,
        downloads: List[DownloadRecord],
        active_ids: Optional[Set[str]] = None,
    ) -> List[DownloadRecord]:
        """Select queued downloads eligible to start while enforcing per-queue max_concurrent."""
        active_set = active_ids or set()
        queues = self.store.list_queues()
        known_qids = {q.id for q in queues}

        active_counts: Dict[str, int] = {}
        queued_by_queue: Dict[str, List[DownloadRecord]] = {}

        for dl in downloads:
            qid = dl.queue_id if dl.queue_id in known_qids else "main"
            if dl.id in active_set or dl.status in ACTIVE_STATUSES:
                active_counts[qid] = active_counts.get(qid, 0) + 1
            elif dl.status == "queued":
                queued_by_queue.setdefault(qid, []).append(dl)

        selected: List[DownloadRecord] = []
        for q in queues:
            if not q.is_running:
                continue
            running = active_counts.get(q.id, 0)
            slots = max(0, q.max_concurrent - running)
            if slots <= 0:
                continue
            candidates = sorted(queued_by_queue.get(q.id, []), key=lambda d: d.created_at)
            selected.extend(candidates[:slots])

        return selected

    def check_schedules(self, now: Optional[datetime] = None) -> List[Tuple[QueueRecord, str]]:
        """Evaluate local HH:MM schedules across queues and return (queue, action) transitions."""
        current = now or datetime.now()
        weekday = current.weekday()
        hm = current.strftime("%H:%M")
        day_key = current.strftime("%Y-%m-%d")
        transitions: List[Tuple[QueueRecord, str]] = []

        for q in self.store.list_queues():
            sched = _normalize_schedule(None, q.schedule)
            if not sched["enabled"]:
                continue
            if weekday not in sched["days"]:
                continue

            changed = False
            action = ""
            start_time = sched["start_time"]
            stop_time = sched["stop_time"]

            if start_time and hm == start_time and sched.get("last_start_day") != day_key:
                sched["last_start_day"] = day_key
                q.is_running = True
                changed = True
                action = "started"

            if stop_time and hm == stop_time and sched.get("last_stop_day") != day_key:
                sched["last_stop_day"] = day_key
                q.is_running = False
                changed = True
                action = "stopped"

            if changed:
                q.schedule = sched
                self.store.save_queue(q)
                transitions.append((q, action))

        return transitions

    async def run_scheduler(
        self,
        stop_event: asyncio.Event,
        on_transition: Optional[Callable[[QueueRecord, str], Awaitable[None]]] = None,
        on_tick: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> None:
        """5-second scheduler loop evaluating queue schedules and triggering dispatch."""
        while not stop_event.is_set():
            try:
                transitions = self.check_schedules()
                if on_transition:
                    for queue, action in transitions:
                        await on_transition(queue, action)
                if on_tick:
                    await on_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self.SCHEDULER_INTERVAL_SECONDS)
            except asyncio.TimeoutError:
                continue

    def import_links(self, content: str, fmt: str = "auto") -> List[Dict[str, Any]]:
        """Parse download entries from .txt, IDM-compatible .ef2, or .json text."""
        text = (content or "").strip()
        if not text:
            return []

        resolved_fmt = (fmt or "auto").strip().lower().lstrip(".")
        if resolved_fmt == "auto":
            resolved_fmt = self._detect_import_format(text)

        if resolved_fmt == "json":
            return self._parse_json_links(text)
        if resolved_fmt == "ef2":
            return self._parse_ef2_links(text)
        if resolved_fmt == "txt":
            return self._parse_txt_links(text)
        raise ValueError(f"Unsupported import format: {fmt}")

    def _detect_import_format(self, text: str) -> str:
        if text.startswith("[") or text.startswith("{"):
            return "json"
        if EF2_BLOCK_RE.search(text) or text.startswith("<"):
            return "ef2"
        return "txt"

    def _parse_txt_links(self, text: str) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or line.startswith(";"):
                continue
            if URL_SCHEME_RE.match(line):
                items.append({"url": line})
        return items

    def _parse_ef2_links(self, text: str) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        blocks = EF2_BLOCK_RE.findall(text)
        for block in blocks:
            item: Dict[str, Any] = {}
            headers: Dict[str, str] = {}
            for raw_line in block.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                if "url" not in item and URL_SCHEME_RE.match(line):
                    item["url"] = line
                    continue
                if ":" in line:
                    key, _, val = line.partition(":")
                    k_low = key.strip().lower()
                    v = val.strip()
                    if k_low == "referer":
                        item["referer"] = v
                    elif k_low in ("cookie", "cookies"):
                        item["cookies"] = v
                    elif k_low in ("user-agent", "user_agent"):
                        item["user_agent"] = v
                    elif k_low == "filename":
                        item["filename"] = v
                    elif k_low in ("postdata", "post_body_b64"):
                        item["post_body_b64"] = v
                    else:
                        headers[key.strip()] = v
            if headers:
                item["headers"] = headers
            if item.get("url"):
                items.append(item)
        return items

    def _parse_json_links(self, text: str) -> List[Dict[str, Any]]:
        data = json.loads(text)
        if isinstance(data, dict):
            for key in ("downloads", "links", "items"):
                if isinstance(data.get(key), list):
                    data = data[key]
                    break
            else:
                data = [data] if data.get("url") else []
        if not isinstance(data, list):
            raise ValueError("JSON import must be a list or object containing downloads/links")

        items: List[Dict[str, Any]] = []
        for entry in data:
            if isinstance(entry, str):
                url = entry.strip()
                if URL_SCHEME_RE.match(url):
                    items.append({"url": url})
            elif isinstance(entry, dict) and entry.get("url"):
                url = str(entry["url"]).strip()
                if not URL_SCHEME_RE.match(url):
                    continue
                normalized = dict(entry)
                normalized["url"] = url
                if "cookie" in normalized and "cookies" not in normalized:
                    normalized["cookies"] = normalized.pop("cookie")
                items.append(normalized)
        return items

    def export_links(self, downloads: List[DownloadRecord], fmt: str = "txt") -> str:
        """Export downloads to .txt, IDM-compatible .ef2, or .json string."""
        resolved_fmt = (fmt or "txt").strip().lower().lstrip(".")
        if resolved_fmt == "txt":
            return "\n".join(dl.url for dl in downloads) + ("\n" if downloads else "")

        if resolved_fmt == "ef2":
            blocks: List[str] = []
            for dl in downloads:
                lines = ["<", dl.url]
                if dl.referer:
                    lines.append(f"referer: {dl.referer}")
                if dl.cookies:
                    lines.append(f"cookie: {dl.cookies}")
                if dl.user_agent and dl.user_agent != "FluxGet/1.0":
                    lines.append(f"user-agent: {dl.user_agent}")
                for hk, hv in (dl.headers or {}).items():
                    if hk.lower() not in ("referer", "cookie", "user-agent"):
                        lines.append(f"{hk}: {hv}")
                lines.append(">")
                blocks.append("\n".join(lines))
            return "\n".join(blocks) + ("\n" if blocks else "")

        if resolved_fmt == "json":
            return json.dumps([dl.to_dict() for dl in downloads], indent=2)

        raise ValueError(f"Unsupported export format: {fmt}")
