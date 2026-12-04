"""Async token-bucket bandwidth limiter and sliding-window hourly quota guard."""

from __future__ import annotations

import asyncio
import time
from typing import Dict, Optional

from .store import FluxStore


class QuotaExceededError(Exception):
    """Raised when the configured hourly bandwidth quota has been reached."""


class _TokenBucket:
    """Thread-safe/async-safe reservation token bucket with smooth pacing."""

    def __init__(self, rate_bps: int = 0) -> None:
        self._lock = asyncio.Lock()
        self.rate: float = float(max(0, rate_bps))
        self.tokens: float = 0.0
        self.last_time: float = time.monotonic()

    async def set_rate(self, rate_bps: int) -> None:
        async with self._lock:
            now = time.monotonic()
            if self.rate > 0:
                elapsed = max(0.0, now - self.last_time)
                capacity = max(self.rate * 0.25, 1.0)
                self.tokens = min(capacity, self.tokens + elapsed * self.rate)
            self.last_time = now
            self.rate = float(max(0, rate_bps))
            if self.rate <= 0:
                self.tokens = 0.0
            else:
                new_cap = max(self.rate * 0.25, 1.0)
                self.tokens = max(-new_cap, min(new_cap, self.tokens))

    async def acquire(
        self,
        n_bytes: int,
        cancel_event: Optional[asyncio.Event] = None,
    ) -> None:
        if n_bytes <= 0:
            return

        async with self._lock:
            if self.rate <= 0:
                return
            now = time.monotonic()
            elapsed = max(0.0, now - self.last_time)
            self.last_time = now
            capacity = max(self.rate * 0.25, 1.0)
            self.tokens = min(capacity, self.tokens + elapsed * self.rate)
            self.tokens -= float(n_bytes)
            if self.tokens >= 0.0:
                return
            wait_seconds = (-self.tokens) / self.rate
            reserved_rate = self.rate

        deadline = time.monotonic() + wait_seconds
        while True:
            if cancel_event is not None and cancel_event.is_set():
                await self._refund_remaining(deadline, reserved_rate)
                return
            if self.rate <= 0:
                return
            remaining_wait = deadline - time.monotonic()
            if remaining_wait <= 0:
                return
            step = min(remaining_wait, 0.2)
            if cancel_event is not None:
                try:
                    await asyncio.wait_for(cancel_event.wait(), timeout=step)
                    await self._refund_remaining(deadline, reserved_rate)
                    return
                except asyncio.TimeoutError:
                    continue
            else:
                await asyncio.sleep(step)

    async def _refund_remaining(self, deadline: float, reserved_rate: float) -> None:
        unspent = max(0.0, deadline - time.monotonic())
        if unspent <= 0 or reserved_rate <= 0:
            return
        async with self._lock:
            if self.rate > 0:
                capacity = max(self.rate * 0.25, 1.0)
                self.tokens = min(capacity, self.tokens + unspent * reserved_rate)


class BandwidthLimiter:
    """Enforces global/per-download rate limits and hourly SQLite-backed quotas."""

    _QUOTA_FLUSH_BYTES = 262144  # 256 KB
    _QUOTA_FLUSH_INTERVAL = 0.5
    _QUOTA_CACHE_TTL = 0.2

    def __init__(
        self,
        store: FluxStore,
        global_bps: int = 0,
        hourly_quota_bytes: int = 0,
    ) -> None:
        self._store = store
        self._global_bps = max(0, int(global_bps))
        self._hourly_quota_bytes = max(0, int(hourly_quota_bytes))
        self._global_bucket = _TokenBucket(self._global_bps)
        self._download_buckets: Dict[str, _TokenBucket] = {}

        self._quota_lock = asyncio.Lock()
        self._pending_quota_bytes = 0
        self._last_flush_time = time.monotonic()
        self._cached_store_used = 0
        self._last_store_query = 0.0

    def set_global_limit(self, bps: int) -> None:
        self._global_bps = max(0, int(bps))
        self._global_bucket.rate = float(self._global_bps)
        if self._global_bps <= 0:
            self._global_bucket.tokens = 0.0

    def set_hourly_quota(self, bytes_limit: int) -> None:
        self._hourly_quota_bytes = max(0, int(bytes_limit))

    def _flush_pending_quota_sync(self) -> None:
        if self._pending_quota_bytes > 0:
            self._store.record_quota_bytes(self._pending_quota_bytes)
            self._pending_quota_bytes = 0
            self._last_flush_time = time.monotonic()

    def get_quota_status(self) -> dict:
        self._flush_pending_quota_sync()
        used = self._store.get_hourly_quota_used()
        self._cached_store_used = used
        self._last_store_query = time.monotonic()
        limit = self._hourly_quota_bytes
        if limit <= 0:
            return {
                "used_bytes": used,
                "limit_bytes": 0,
                "remaining_bytes": 0,
                "exceeded": False,
            }
        remaining = max(0, limit - used)
        return {
            "used_bytes": used,
            "limit_bytes": limit,
            "remaining_bytes": remaining,
            "exceeded": used >= limit,
        }

    async def _check_and_record_quota(self, n_bytes: int) -> None:
        async with self._quota_lock:
            now = time.monotonic()
            if self._hourly_quota_bytes > 0:
                if (now - self._last_store_query) >= self._QUOTA_CACHE_TTL:
                    self._cached_store_used = self._store.get_hourly_quota_used()
                    self._last_store_query = now
                estimated_used = self._cached_store_used + self._pending_quota_bytes
                if estimated_used >= self._hourly_quota_bytes:
                    # Flush pending bytes and re-verify exact sliding sum from SQLite.
                    self._flush_pending_quota_sync()
                    exact_used = self._store.get_hourly_quota_used()
                    self._cached_store_used = exact_used
                    self._last_store_query = time.monotonic()
                    if exact_used >= self._hourly_quota_bytes:
                        raise QuotaExceededError(
                            f"Hourly bandwidth quota exceeded ({exact_used} / {self._hourly_quota_bytes} bytes)"
                        )

            if n_bytes > 0:
                self._pending_quota_bytes += int(n_bytes)
                if (
                    self._pending_quota_bytes >= self._QUOTA_FLUSH_BYTES
                    or (now - self._last_flush_time) >= self._QUOTA_FLUSH_INTERVAL
                ):
                    self._flush_pending_quota_sync()
                    self._cached_store_used = self._store.get_hourly_quota_used()
                    self._last_store_query = time.monotonic()

    async def _get_download_bucket(self, download_id: str, per_download_bps: int) -> _TokenBucket:
        bucket = self._download_buckets.get(download_id)
        if bucket is None:
            bucket = _TokenBucket(per_download_bps)
            self._download_buckets[download_id] = bucket
        elif int(bucket.rate) != int(per_download_bps):
            await bucket.set_rate(per_download_bps)
        return bucket

    def release_download_bucket(self, download_id: str) -> None:
        self._download_buckets.pop(download_id, None)

    async def acquire(
        self,
        n_bytes: int,
        per_download_bps: int = 0,
        cancel_event: Optional[asyncio.Event] = None,
        download_id: str = "",
    ) -> None:
        if cancel_event is not None and cancel_event.is_set():
            return

        await self._check_and_record_quota(n_bytes)

        if n_bytes <= 0:
            return

        use_global = self._global_bps > 0
        use_per_dl = per_download_bps > 0

        if use_global and use_per_dl:
            dl_bucket = await self._get_download_bucket(download_id, per_download_bps)
            await asyncio.gather(
                self._global_bucket.acquire(n_bytes, cancel_event=cancel_event),
                dl_bucket.acquire(n_bytes, cancel_event=cancel_event),
            )
        elif use_global:
            await self._global_bucket.acquire(n_bytes, cancel_event=cancel_event)
        elif use_per_dl:
            dl_bucket = await self._get_download_bucket(download_id, per_download_bps)
            await dl_bucket.acquire(n_bytes, cancel_event=cancel_event)
