from __future__ import annotations

import asyncio
import contextlib
import time
from typing import Any

from .backends import create_backend_session
from .models import DEFAULT_USER_AGENT, STREAM_READ_SIZE, DownloadError, InterfaceInfo

DEFAULT_BENCHMARK_URL = "https://fsn1-speed.hetzner.com/100MB.bin"


def compute_benchmark_summary(
    adapter_results: list[dict[str, Any]],
    combined_bps: float,
    combined_bytes: int,
    combined_elapsed: float,
) -> dict[str, Any]:
    best_single = max((float(a.get("bps", 0.0) or 0.0) for a in adapter_results), default=0.0)
    sum_single = sum(float(a.get("bps", 0.0) or 0.0) for a in adapter_results)
    ratio = (combined_bps / best_single) if best_single > 0.0 else (1.0 if combined_bps > 0.0 else 0.0)
    if len(adapter_results) < 2:
        note = "Connect a second network adapter (e.g. phone USB tethering) to measure bonding gain."
    elif ratio >= 1.15:
        note = f"Bonding active: {ratio:.2f}x faster than your fastest single link."
    else:
        note = "Minimal speedup detected — verify server range support, cable quality, or link saturation."
    return {
        "adapters": adapter_results,
        "combined_bps": round(combined_bps, 1),
        "combined_bytes": int(combined_bytes),
        "combined_elapsed_sec": round(combined_elapsed, 2),
        "best_single_bps": round(best_single, 1),
        "sum_single_bps": round(sum_single, 1),
        "speedup_ratio": round(ratio, 2),
        "note": note,
    }


async def _measure_range_stream(
    url: str,
    iface: InterfaceInfo,
    start_byte: int,
    end_byte: int,
    *,
    duration_sec: float,
    backend: str = "auto",
    ssl_setting: bool = True,
    proxy: str | None = None,
    per_iface_dns: bool = True,
    use_doh: bool = False,
) -> tuple[int, float]:
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "Range": f"bytes={start_byte}-{end_byte}",
    }
    session = create_backend_session(
        backend,
        iface=iface,
        limit=2,
        ssl_setting=ssl_setting,
        timeout_sec=max(duration_sec + 4.0, 8.0),
        headers=headers,
        proxy=proxy,
        per_iface_dns=per_iface_dns,
        use_doh=use_doh,
    )
    t0 = time.monotonic()
    total = 0
    try:
        async with session.request("GET", url, allow_redirects=True) as resp:
            if resp.status not in (200, 206):
                raise DownloadError(f"HTTP {resp.status} from {url}")
            async for block in resp.iter_chunked(STREAM_READ_SIZE):
                total += len(block)
                if (time.monotonic() - t0) >= duration_sec or total >= (end_byte - start_byte + 1):
                    break
    finally:
        with contextlib.suppress(Exception):
            await session.close()
    elapsed = max(time.monotonic() - t0, 0.001)
    return total, elapsed


async def _probe_benchmark_size(
    url: str,
    iface: InterfaceInfo,
    *,
    backend: str = "auto",
    ssl_setting: bool = True,
    proxy: str | None = None,
    per_iface_dns: bool = True,
    use_doh: bool = False,
) -> int | None:
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "Range": "bytes=0-0",
    }
    session = create_backend_session(
        backend,
        iface=iface,
        limit=1,
        ssl_setting=ssl_setting,
        timeout_sec=8.0,
        headers=headers,
        proxy=proxy,
        per_iface_dns=per_iface_dns,
        use_doh=use_doh,
    )
    try:
        async with session.request("GET", url, allow_redirects=True) as resp:
            if resp.status == 206:
                cr = resp.headers.get("Content-Range") or ""
                if "/" in cr:
                    tail = cr.rsplit("/", 1)[-1].strip()
                    if tail.isdigit():
                        return int(tail)
            elif resp.status == 200:
                cl = resp.headers.get("Content-Length") or ""
                if cl.strip().isdigit():
                    return int(cl.strip())
    except Exception:
        return None
    finally:
        with contextlib.suppress(Exception):
            await session.close()
    return None


def _compute_benchmark_ranges(
    count: int, span: int, total_size: int | None
) -> list[tuple[int, int]]:
    if count <= 0:
        return []
    if total_size is None or total_size <= 0:
        return [(idx * span, (idx + 1) * span - 1) for idx in range(count)]
    if total_size >= count * span:
        return [(idx * span, (idx + 1) * span - 1) for idx in range(count)]
    min_slice = 65536
    if total_size >= count * min_slice:
        part = total_size // count
        return [(idx * part, (total_size - 1 if idx == count - 1 else (idx + 1) * part - 1)) for idx in range(count)]
    return [(0, total_size - 1) for _ in range(count)]


async def run_bonding_benchmark(
    candidates: list[InterfaceInfo],
    *,
    url: str = DEFAULT_BENCHMARK_URL,
    duration_sec: float = 4.0,
    max_bytes_per_iface: int = 16 * 1024 * 1024,
    backend: str = "auto",
    ssl_setting: bool = True,
    proxy: str | None = None,
    per_iface_dns: bool = True,
    use_doh: bool = False,
) -> dict[str, Any]:
    """Measure each active adapter solo, then all adapters concurrently via Range requests."""
    if not candidates:
        raise DownloadError("No active network interfaces available to benchmark.")
    span = max(65536, int(max_bytes_per_iface))
    dur = max(1.0, min(float(duration_sec), 15.0))
    total_size = await _probe_benchmark_size(
        url,
        candidates[0],
        backend=backend,
        ssl_setting=ssl_setting,
        proxy=proxy,
        per_iface_dns=per_iface_dns,
        use_doh=use_doh,
    )
    ranges = _compute_benchmark_ranges(len(candidates), span, total_size)
    adapter_results: list[dict[str, Any]] = []

    for iface, (start_b, end_b) in zip(candidates, ranges):
        try:
            got_b, elapsed = await _measure_range_stream(
                url,
                iface,
                start_b,
                end_b,
                duration_sec=dur,
                backend=backend,
                ssl_setting=ssl_setting,
                proxy=proxy,
                per_iface_dns=per_iface_dns,
                use_doh=use_doh,
            )
            bps = got_b / max(elapsed, 0.001)
            adapter_results.append(
                {
                    "name": iface.name,
                    "ip": iface.ip,
                    "bytes": got_b,
                    "elapsed_sec": round(elapsed, 2),
                    "bps": round(bps, 1),
                    "error": "",
                }
            )
        except Exception as exc:
            adapter_results.append(
                {
                    "name": iface.name,
                    "ip": iface.ip,
                    "bytes": 0,
                    "elapsed_sec": 0.0,
                    "bps": 0.0,
                    "error": str(exc)[:180],
                }
            )

    healthy = [iface for iface, res in zip(candidates, adapter_results) if res["bps"] > 0]
    combined_bytes = 0
    combined_elapsed = 0.0
    combined_bps = 0.0
    if len(healthy) >= 2:
        comb_ranges = _compute_benchmark_ranges(len(healthy), span, total_size)
        t0 = time.monotonic()
        tasks = [
            asyncio.create_task(
                _measure_range_stream(
                    url,
                    iface,
                    s_b,
                    e_b,
                    duration_sec=dur,
                    backend=backend,
                    ssl_setting=ssl_setting,
                    proxy=proxy,
                    per_iface_dns=per_iface_dns,
                    use_doh=use_doh,
                )
            )
            for iface, (s_b, e_b) in zip(healthy, comb_ranges)
        ]
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        combined_elapsed = max(time.monotonic() - t0, 0.001)
        for out in outcomes:
            if not isinstance(out, BaseException):
                combined_bytes += int(out[0])
        combined_bps = combined_bytes / combined_elapsed
    elif len(healthy) == 1:
        only = next(res for res in adapter_results if res["bps"] > 0)
        combined_bytes = int(only["bytes"])
        combined_elapsed = float(only["elapsed_sec"])
        combined_bps = float(only["bps"])

    summary = compute_benchmark_summary(
        adapter_results, combined_bps, combined_bytes, combined_elapsed
    )
    summary["url"] = url
    return summary
