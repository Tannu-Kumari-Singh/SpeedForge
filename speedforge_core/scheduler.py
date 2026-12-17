from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import time

import aiohttp
from .progress import ProgressTask

from .backends import (
    BackendDisconnectedError,
    BackendNetworkError,
    BackendSession,
    BackendTimeoutError,
)
from .models import MIN_TAIL_SPLIT_BYTES, InterfaceInfo, MirrorTarget
from .storage import RangeTracker


@dataclass
class ChunkTask:
    chunk_id: int
    start: int
    end_excl: int
    written_end: int
    reserved_end: int
    retries: int
    net_retries: int = 0
    last_progress_time: float = field(default_factory=time.monotonic)
    rate_window_start: float = field(default_factory=time.monotonic)
    rate_window_bytes: int = 0
    last_split_time: float = 0.0
    attempt_task: asyncio.Task | None = None
    iface_idx: int = -1


class BDPScaler:
    """Per-interface concurrency controller that probes higher worker counts for higher BDP."""

    def __init__(
        self,
        initial_workers: int,
        max_workers: int,
        enabled: bool = False,
        scale_interval_sec: float = 3.0,
    ) -> None:
        self.target_workers = max(1, initial_workers)
        self.min_workers = 1
        self.max_workers = max(self.target_workers, max_workers)
        self.enabled = enabled
        self.scale_interval_sec = scale_interval_sec
        self.last_eval_time = time.monotonic()
        self.last_bytes = 0
        self.baseline_bps = 0.0
        self.last_action: str | None = None
        self.plateaus = 0
        self.cooldown_until = 0.0

    def on_congestion(self, now: float | None = None) -> int:
        t = now if now is not None else time.monotonic()
        if self.enabled and self.target_workers > self.min_workers:
            self.target_workers -= 1
        self.last_action = "down"
        self.plateaus = 0
        self.cooldown_until = t + 10.0
        return self.target_workers

    def evaluate(
        self,
        total_bytes: int,
        has_pending_work: bool,
        now: float | None = None,
    ) -> int:
        if not self.enabled:
            return self.target_workers
        t = now if now is not None else time.monotonic()
        dt = t - self.last_eval_time
        if dt < self.scale_interval_sec:
            return self.target_workers

        delta = max(0, total_bytes - self.last_bytes)
        window_bps = delta / dt
        self.last_bytes = total_bytes
        self.last_eval_time = t

        if t < self.cooldown_until or not has_pending_work:
            return self.target_workers

        if self.last_action == "up" and self.baseline_bps > 0:
            if window_bps >= self.baseline_bps * 1.08:
                step = 2 if (window_bps >= self.baseline_bps * 1.25 and self.target_workers + 2 <= self.max_workers) else 1
                self.baseline_bps = window_bps
                self.plateaus = 0
                if self.target_workers < self.max_workers:
                    self.target_workers = min(self.max_workers, self.target_workers + step)
                else:
                    self.last_action = "steady"
                    self.cooldown_until = t + 15.0
            elif window_bps < self.baseline_bps * 0.90:
                if self.target_workers > self.min_workers:
                    self.target_workers -= 1
                self.last_action = "steady"
                self.cooldown_until = t + 20.0
            else:
                self.plateaus += 1
                if self.plateaus >= 2:
                    self.last_action = "steady"
                    self.cooldown_until = t + 20.0
        else:
            if window_bps > 0 and self.target_workers < self.max_workers:
                self.baseline_bps = window_bps
                self.last_action = "up"
                self.plateaus = 0
                self.target_workers += 1

        return self.target_workers


@dataclass
class InterfaceRuntime:
    idx: int
    info: InterfaceInfo
    target_url: str
    session: BackendSession
    task_id: ProgressTask
    scaler: BDPScaler
    mirrors: list[MirrorTarget] = field(default_factory=list)
    bytes_downloaded: int = 0
    consecutive_net_errors: int = 0
    quarantined_until: float = 0.0
    permanently_blocked: bool = False
    monitor_running: bool = False
    ema_bps: float = 0.0
    _last_bytes: int = 0
    _last_rate_time: float = field(default_factory=time.monotonic)
    _mirror_rr: int = 0
    slot_tasks: dict[int, asyncio.Task] = field(default_factory=dict)

    @property
    def target_workers(self) -> int:
        return self.scaler.target_workers

    def is_available(self, now: float | None = None) -> bool:
        t = now if now is not None else time.monotonic()
        return not self.permanently_blocked and t >= self.quarantined_until

    def pick_mirror(self) -> MirrorTarget | None:
        now = time.monotonic()
        avail = [m for m in self.mirrors if m.is_available(now)]
        if not avail:
            return self.mirrors[0] if self.mirrors else None
        if len(avail) == 1:
            return avail[0]
        # Prefer mirrors with zero errors / highest measured throughput, rotating on ties
        idx = self._mirror_rr % len(avail)
        self._mirror_rr += 1
        return avail[idx]

    def update_rate(self, now: float) -> None:
        dt = now - self._last_rate_time
        if dt >= 0.5:
            delta = self.bytes_downloaded - self._last_bytes
            inst = delta / dt
            self.ema_bps = inst if self.ema_bps == 0.0 else (0.6 * self.ema_bps + 0.4 * inst)
            self._last_bytes = self.bytes_downloaded
            self._last_rate_time = now


class DownloadCoordinator:
    """Coordinates chunk stealing, tail splitting, and fail-safe state tracking."""

    def __init__(
        self,
        total_size: int,
        tracker: RangeTracker,
        chunks: list[ChunkTask],
        allow_tail_split: bool,
        max_net_retries: int,
    ) -> None:
        self.total_size = total_size
        self.tracker = tracker
        self.pending: deque[ChunkTask] = deque(chunks)
        self.in_flight: dict[int, ChunkTask] = {}
        self.allow_tail_split = allow_tail_split
        self.max_net_retries = max_net_retries
        self._next_chunk_id = (max((c.chunk_id for c in chunks), default=0)) + 1
        self.cond = asyncio.Condition()
        self.done_event = asyncio.Event()
        self.stop_event = asyncio.Event()
        self.finished_event = asyncio.Event()
        self.fatal_error: str | None = None
        self.dirty_meta = False

        if self.tracker.is_complete(self.total_size):
            self.done_event.set()
            self.finished_event.set()

    def mark_done(self) -> None:
        self.done_event.set()
        self.finished_event.set()

    def mark_stopped(self, fatal_reason: str | None = None) -> None:
        if fatal_reason and self.fatal_error is None:
            self.fatal_error = fatal_reason
        self.stop_event.set()
        self.finished_event.set()

    def is_finished(self) -> bool:
        return self.done_event.is_set() or self.stop_event.is_set() or self.fatal_error is not None

    def _find_splittable_chunk(self, requester_iface_idx: int, now: float) -> ChunkTask | None:
        best: ChunkTask | None = None
        best_remaining = 0
        for chunk in self.in_flight.values():
            remaining = chunk.end_excl - chunk.reserved_end
            if remaining < MIN_TAIL_SPLIT_BYTES:
                continue
            if now - chunk.last_split_time < 1.0:
                continue
            diff_iface_bonus = 1 if chunk.iface_idx != requester_iface_idx else 0
            score_val = remaining + (diff_iface_bonus * 1024 * 1024 * 1024)
            if score_val > best_remaining:
                best_remaining = score_val
                best = chunk
        return best

    async def acquire_chunk(
        self,
        iface: InterfaceRuntime,
        slot_id: int = 0,
    ) -> ChunkTask | None:
        async with self.cond:
            while not self.is_finished():
                if slot_id >= iface.target_workers:
                    return None

                if not iface.is_available():
                    try:
                        await asyncio.wait_for(self.cond.wait(), timeout=0.5)
                    except asyncio.TimeoutError:
                        pass
                    continue

                if self.pending:
                    chunk = self.pending.popleft()
                    chunk.iface_idx = iface.idx
                    chunk.last_progress_time = time.monotonic()
                    self.in_flight[chunk.chunk_id] = chunk
                    return chunk

                if self.allow_tail_split and self.in_flight:
                    now = time.monotonic()
                    victim = self._find_splittable_chunk(iface.idx, now)
                    if victim is not None:
                        remaining = victim.end_excl - victim.reserved_end
                        half = (remaining // 2) & ~0xFFFF
                        if half < MIN_TAIL_SPLIT_BYTES // 2:
                            half = remaining // 2
                        mid = victim.reserved_end + half
                        if victim.reserved_end < mid < victim.end_excl:
                            old_end = victim.end_excl
                            victim.end_excl = mid
                            victim.last_split_time = now
                            new_chunk = ChunkTask(
                                chunk_id=self._next_chunk_id,
                                start=mid,
                                end_excl=old_end,
                                written_end=mid,
                                reserved_end=mid,
                                retries=victim.retries,
                                net_retries=0,
                                last_progress_time=now,
                                iface_idx=iface.idx,
                            )
                            self._next_chunk_id += 1
                            self.in_flight[new_chunk.chunk_id] = new_chunk
                            return new_chunk

                try:
                    await asyncio.wait_for(self.cond.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass
            return None

    async def record_written(self, chunk: ChunkTask, offset: int, length: int) -> None:
        self.tracker.add(offset, offset + length)
        chunk.written_end = offset + length
        chunk.last_progress_time = time.monotonic()
        self.dirty_meta = True
        if self.tracker.is_complete(self.total_size):
            async with self.cond:
                self.mark_done()
                self.cond.notify_all()

    async def complete_or_requeue(
        self,
        chunk: ChunkTask,
        *,
        requeue: bool = False,
        front: bool = False,
        decrement_retry: bool = False,
        net_error: bool = False,
        fatal_reason: str | None = None,
    ) -> None:
        async with self.cond:
            self.in_flight.pop(chunk.chunk_id, None)
            chunk.attempt_task = None

            if fatal_reason and self.fatal_error is None:
                self.mark_stopped(fatal_reason)
                self.cond.notify_all()
                return

            remaining_start = chunk.written_end
            if remaining_start < chunk.end_excl and requeue and not self.stop_event.is_set():
                new_retries = chunk.retries - (1 if decrement_retry else 0)
                new_net_retries = chunk.net_retries + (1 if net_error else 0)

                if new_retries < 0 or new_net_retries > self.max_net_retries:
                    self.mark_stopped(
                        f"Chunk {remaining_start}-{chunk.end_excl - 1} exceeded retry limit"
                    )
                    self.cond.notify_all()
                    return

                next_chunk = ChunkTask(
                    chunk_id=chunk.chunk_id,
                    start=remaining_start,
                    end_excl=chunk.end_excl,
                    written_end=remaining_start,
                    reserved_end=remaining_start,
                    retries=new_retries,
                    net_retries=new_net_retries,
                )
                if front:
                    self.pending.appendleft(next_chunk)
                else:
                    self.pending.append(next_chunk)

            if self.tracker.is_complete(self.total_size):
                self.mark_done()
            elif not self.pending and not self.in_flight and not self.tracker.is_complete(self.total_size):
                missing = self.tracker.missing_intervals(self.total_size)
                self.mark_stopped(
                    f"Download incomplete: {len(missing)} missing byte range(s) remain"
                )

            self.cond.notify_all()


def choose_chunk_bytes(total_size: int, total_workers: int, chunk_mb: int) -> int:
    if chunk_mb > 0:
        return chunk_mb * 1024 * 1024
    if total_size <= 512 * 1024:
        return max(total_size, 1)
    target_chunks = max(total_workers * 4, 8)
    raw = max(256 * 1024, total_size // target_chunks)
    aligned = (raw // 65536) * 65536
    return max(256 * 1024, min(aligned, 4 * 1024 * 1024))


def build_initial_chunks(
    missing_intervals: list[tuple[int, int]],
    chunk_bytes: int,
    max_retries: int,
) -> list[ChunkTask]:
    chunks: list[ChunkTask] = []
    cid = 1
    for gap_start, gap_end in missing_intervals:
        pos = gap_start
        while pos < gap_end:
            end_excl = min(pos + chunk_bytes, gap_end)
            chunks.append(
                ChunkTask(
                    chunk_id=cid,
                    start=pos,
                    end_excl=end_excl,
                    written_end=pos,
                    reserved_end=pos,
                    retries=max_retries,
                )
            )
            cid += 1
            pos = end_excl
    return chunks


def is_network_exception(exc: BaseException) -> bool:
    return isinstance(
        exc,
        (
            BackendDisconnectedError,
            BackendNetworkError,
            BackendTimeoutError,
            aiohttp.ClientConnectorError,
            aiohttp.ClientOSError,
            aiohttp.ServerDisconnectedError,
            aiohttp.ServerTimeoutError,
            aiohttp.ClientPayloadError,
            asyncio.TimeoutError,
            OSError,
        ),
    )
