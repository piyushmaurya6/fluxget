"""Dynamic multi-connection segment scheduler with work-stealing and stream adoption."""

from __future__ import annotations

import asyncio
from typing import Dict, List, Optional

from .models import SegmentRecord


class SegmentScheduler:
    """Coordinates byte-range segments across concurrent download workers."""

    _ALIGN_BYTES = 4096

    def __init__(
        self,
        download_id: str,
        total_bytes: int,
        segments: Optional[List[SegmentRecord]] = None,
        min_split_size: int = 262144,
    ) -> None:
        self._download_id = download_id
        self._total_bytes = int(total_bytes)
        self._min_split_size = max(self._ALIGN_BYTES, int(min_split_size))
        self._lock = asyncio.Lock()

        if segments:
            self._segments: List[SegmentRecord] = sorted(segments, key=lambda s: s.seg_index)
        elif self._total_bytes > 0:
            self._segments = [
                SegmentRecord(
                    id=None,
                    download_id=download_id,
                    seg_index=0,
                    start_byte=0,
                    end_byte=self._total_bytes - 1,
                    current_byte=0,
                    status="pending",
                )
            ]
        else:
            self._segments = []

        self._by_index: Dict[int, SegmentRecord] = {s.seg_index: s for s in self._segments}

    def get_segments(self) -> List[SegmentRecord]:
        return sorted(self._segments, key=lambda s: s.seg_index)

    async def claim_next(self) -> Optional[SegmentRecord]:
        async with self._lock:
            for seg in sorted(self._segments, key=lambda s: s.seg_index):
                if seg.status == "pending" and seg.remaining > 0:
                    seg.status = "active"
                    return seg

            best_donor: Optional[SegmentRecord] = None
            best_remaining = 0
            for seg in self._segments:
                if seg.status == "active":
                    rem = seg.end_byte - seg.current_byte + 1
                    if rem >= 2 * self._min_split_size and rem > best_remaining:
                        best_donor = seg
                        best_remaining = rem

            if best_donor is None:
                return None

            raw_mid = best_donor.current_byte + (best_remaining // 2)
            mid = (raw_mid // self._ALIGN_BYTES) * self._ALIGN_BYTES
            if mid <= best_donor.current_byte or mid > best_donor.end_byte:
                mid = raw_mid
            if mid <= best_donor.current_byte or mid > best_donor.end_byte:
                return None

            old_end = best_donor.end_byte
            best_donor.end_byte = mid - 1

            next_idx = (max((s.seg_index for s in self._segments), default=-1)) + 1
            new_seg = SegmentRecord(
                id=None,
                download_id=self._download_id,
                seg_index=next_idx,
                start_byte=mid,
                end_byte=old_end,
                current_byte=mid,
                status="active",
            )
            self._segments.append(new_seg)
            self._by_index[next_idx] = new_seg
            return new_seg

    async def try_adopt_adjacent(self, finished_seg: SegmentRecord) -> Optional[SegmentRecord]:
        async with self._lock:
            target_start = finished_seg.end_byte + 1
            for seg in self._segments:
                if seg.status == "pending" and seg.start_byte == target_start and seg.remaining > 0:
                    finished_seg.status = "completed"
                    seg.status = "active"
                    return seg
            return None

    async def mark_completed(self, seg_index: int) -> None:
        async with self._lock:
            seg = self._by_index.get(seg_index)
            if seg is not None:
                seg.status = "completed"

    async def mark_paused_or_pending(self, seg_index: int) -> None:
        async with self._lock:
            seg = self._by_index.get(seg_index)
            if seg is None or seg.status == "completed":
                return
            if seg.remaining == 0:
                seg.status = "completed"
            else:
                seg.status = "pending"

    def get_end_byte(self, seg_index: int) -> int:
        seg = self._by_index.get(seg_index)
        return seg.end_byte if seg is not None else -1

    def total_downloaded(self) -> int:
        return sum(seg.downloaded for seg in list(self._segments))

    def is_all_completed(self) -> bool:
        if self._total_bytes == 0:
            return True
        if not self._segments:
            return False
        return all(seg.status == "completed" or seg.remaining == 0 for seg in list(self._segments))
