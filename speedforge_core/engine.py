from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from pathlib import Path
import shutil
import signal
import threading
import time

from .backends import (
    BackendNetworkError,
    create_backend_session,
)
from .interfaces import all_local_ips, detect_interfaces
from .models import (
    DEFAULT_USER_AGENT,
    META_VERSION,
    STREAM_READ_SIZE,
    WRITE_BUFFER_SIZE,
    DownloadError,
    InterfaceInfo,
    MirrorTarget,
    ProbeResult,
)
from .probe import (
    parse_content_range,
    parse_int_header,
    parse_retry_after,
    preflight_probe_mirrors,
    probe_url_on_interface,
)
from .progress import ProgressBar, ProgressReporter, ProgressTask, resolve_reporter
from .resolver import InterfaceAwareResolver
from .scheduler import (
    BDPScaler,
    ChunkTask,
    DownloadCoordinator,
    InterfaceRuntime,
    build_initial_chunks,
    choose_chunk_bytes,
    is_network_exception,
)
from .storage import (
    DiskWriter,
    RangeTracker,
    compute_sha256,
    enable_windows_sparse,
    load_meta,
    resolve_output_paths,
    safe_replace,
    safe_unlink,
    save_meta_atomic,
    validate_resume,
)
from .streams import download_stream, is_stream_manifest


def resolve_iface_initial_workers(
    iface: InterfaceInfo,
    default_workers: int,
    iface_workers_map: dict[str, int] | None,
) -> int:
    if not iface_workers_map:
        return default_workers
    for key, val in iface_workers_map.items():
        kl = key.lower()
        if kl == iface.ip.lower() or kl in iface.name.lower():
            return max(1, val)
    return default_workers


async def monitor_interface_recovery(
    iface: InterfaceRuntime,
    coordinator: DownloadCoordinator,
    progress: ProgressBar,
    original_url: str,
    expected_probe: ProbeResult,
    headers: dict[str, str],
    ssl_setting: bool,
    timeout_sec: float,
    manual_ips: bool,
    verbose: bool,
    backend: str = "auto",
    reporter: ProgressReporter | None = None,
) -> None:
    """Periodically check if a quarantined interface has come back online."""
    rep = resolve_reporter(reporter)
    backoff = 2.0
    try:
        while not coordinator.is_finished() and not iface.permanently_blocked:
            if not manual_ips:
                local_map = all_local_ips()
                if iface.info.ip not in local_map:
                    progress.update(
                        iface.task_id,
                        description=f"[yellow]{iface.info.short_name} ({iface.info.ip}) [OFFLINE]",
                    )
                    try:
                        await asyncio.wait_for(coordinator.done_event.wait(), timeout=backoff)
                        return
                    except asyncio.TimeoutError:
                        if coordinator.stop_event.is_set():
                            return
                        backoff = min(backoff * 1.5, 15.0)
                        continue

            try:
                res = await probe_url_on_interface(
                    original_url,
                    iface.info,
                    headers,
                    ssl_setting,
                    timeout_sec=min(timeout_sec, 10.0),
                    backend=backend,
                )
                if (
                    res.total_size == expected_probe.total_size
                    and (res.supports_ranges or not expected_probe.supports_ranges)
                    and not (
                        expected_probe.content_type != "text/html"
                        and res.content_type == "text/html"
                    )
                ):
                    iface.target_url = res.final_url
                    if iface.mirrors:
                        iface.mirrors[0].final_url = res.final_url
                        iface.mirrors[0].cooldown_until = 0.0
                        iface.mirrors[0].permanently_blocked = False
                    iface.consecutive_net_errors = 0
                    iface.quarantined_until = 0.0
                    progress.update(
                        iface.task_id,
                        description=f"[cyan]{iface.info.short_name} ({iface.info.ip})",
                    )
                    if verbose:
                        rep.log(
                            f"[green]Interface recovered:[/green] {iface.info.name} ({iface.info.ip})"
                        )
                    async with coordinator.cond:
                        coordinator.cond.notify_all()
                    return
            except Exception:
                pass

            progress.update(
                iface.task_id,
                description=f"[yellow]{iface.info.short_name} ({iface.info.ip}) [RETRYING]",
            )
            try:
                await asyncio.wait_for(coordinator.done_event.wait(), timeout=backoff)
                return
            except asyncio.TimeoutError:
                if coordinator.stop_event.is_set():
                    return
                backoff = min(backoff * 1.5, 15.0)
    finally:
        iface.monitor_running = False


async def _flush_buffer(
    buf: bytearray,
    chunk: ChunkTask,
    writer: DiskWriter,
    coordinator: DownloadCoordinator,
    progress: ProgressBar,
    total_task: ProgressTask,
    iface: InterfaceRuntime,
) -> None:
    if not buf:
        return
    data = bytes(buf)
    buf.clear()
    write_offset = chunk.written_end
    await writer.write_at(write_offset, data)
    n = len(data)
    await coordinator.record_written(chunk, write_offset, n)
    iface.bytes_downloaded += n
    iface.update_rate(time.monotonic())
    progress.update(total_task, advance=n)
    progress.update(iface.task_id, advance=n)


async def _refresh_presigned_mirror(
    iface: InterfaceRuntime,
    mirror: MirrorTarget | None,
    source_url: str,
    coordinator: DownloadCoordinator,
    headers: dict[str, str],
    ssl_setting: bool,
    timeout_sec: float,
    backend: str,
) -> bool:
    """Re-probe original source_url when a redirected/presigned final_url returns 403/410."""
    try:
        res = await probe_url_on_interface(
            source_url,
            iface.info,
            headers,
            ssl_setting,
            timeout_sec=min(timeout_sec, 10.0),
            backend=backend,
        )
        if res.total_size != coordinator.total_size or not res.supports_ranges:
            return False
        if res.cookies:
            iface.session.update_cookies(res.cookies)
        if mirror is not None:
            if res.final_url == mirror.final_url:
                return False
            mirror.final_url = res.final_url
            mirror.cookies = dict(res.cookies)
            mirror.consecutive_errors = 0
            mirror.cooldown_until = 0.0
            mirror.permanently_blocked = False
        else:
            if res.final_url == iface.target_url:
                return False
            iface.target_url = res.final_url
        return True
    except Exception:
        return False


async def _execute_chunk_attempt(
    chunk: ChunkTask,
    iface: InterfaceRuntime,
    coordinator: DownloadCoordinator,
    writer: DiskWriter,
    progress: ProgressBar,
    total_task: ProgressTask,
    all_ifaces: list[InterfaceRuntime],
    original_url: str,
    buf: bytearray,
    headers: dict[str, str] | None = None,
    ssl_setting: bool = True,
    timeout_sec: float = 25.0,
    backend: str = "auto",
) -> tuple[bool, bool, bool, bool, str | None, float]:
    requeue = False
    front = False
    decrement_retry = False
    net_error = False
    fatal_reason: str | None = None
    backoff_sleep = 0.0

    req_start = chunk.written_end
    req_end_inclusive = chunk.end_excl - 1
    if req_start > req_end_inclusive:
        return False, False, False, False, None, 0.0

    req_headers = {"Range": f"bytes={req_start}-{req_end_inclusive}"}
    mirror = iface.pick_mirror()
    target_url = mirror.final_url if mirror is not None else iface.target_url
    has_alt_mirror = (
        mirror is not None
        and any(m is not mirror and m.is_available(time.monotonic()) for m in iface.mirrors)
    )

    async with iface.session.request(
        "GET", target_url, headers=req_headers, allow_redirects=True
    ) as resp:
        if resp.status in (429, 503):
            iface.scaler.on_congestion()
            retry_after = parse_retry_after(resp.headers.get("Retry-After"))
            backoff_sleep = (
                retry_after
                if retry_after is not None
                else min(2.0 * (2 ** max(0, 3 - chunk.retries)), 20.0)
            )
            if mirror is not None and has_alt_mirror:
                mirror.cooldown_until = time.monotonic() + backoff_sleep
                return True, False, True, False, None, 0.0
            return True, False, True, False, None, backoff_sleep

        if resp.status in (500, 502, 504):
            backoff_sleep = min(1.0 * (2 ** max(0, 3 - chunk.retries)), 15.0)
            if mirror is not None and has_alt_mirror:
                mirror.cooldown_until = time.monotonic() + backoff_sleep
                return True, False, True, False, None, 0.0
            return True, False, True, False, None, backoff_sleep

        if resp.status in (401, 403, 410):
            src_url = mirror.source_url if mirror is not None else original_url
            if target_url != src_url and chunk.retries > 0:
                refreshed = await _refresh_presigned_mirror(
                    iface=iface,
                    mirror=mirror,
                    source_url=src_url,
                    coordinator=coordinator,
                    headers=headers or {},
                    ssl_setting=ssl_setting,
                    timeout_sec=timeout_sec,
                    backend=backend,
                )
                if refreshed:
                    return True, True, True, False, None, 0.0
            if resp.status == 410:
                return False, False, False, False, f"Server returned HTTP {resp.status} ({resp.reason})", 0.0
            if mirror is not None and has_alt_mirror:
                mirror.permanently_blocked = True
                return True, True, False, False, None, 0.0
            other_healthy = any(
                other.idx != iface.idx and other.is_available() for other in all_ifaces
            )
            if other_healthy:
                iface.permanently_blocked = True
                progress.update(
                    iface.task_id,
                    description=f"[red]{iface.info.short_name} ({iface.info.ip}) [BLOCKED {resp.status}]",
                )
                return True, True, False, False, None, 0.0
            if target_url != original_url:
                if mirror is not None:
                    mirror.final_url = original_url
                iface.target_url = original_url
                return True, False, True, False, None, 0.0
            return False, False, False, False, f"Server returned HTTP {resp.status} ({resp.reason})", 0.0

        if resp.status in (404, 416):
            return False, False, False, False, f"Server returned HTTP {resp.status} ({resp.reason})", 0.0

        if resp.status == 200:
            resp.close()
            if mirror is not None and has_alt_mirror:
                mirror.cooldown_until = time.monotonic() + 5.0
            return True, False, True, False, None, 0.5

        if resp.status != 206:
            resp.raise_for_status()

        raw_cr = resp.headers.get("Content-Range")
        if raw_cr is not None:
            cr = parse_content_range(raw_cr)
            if (
                cr is None
                or cr.start != req_start
                or (cr.total is not None and cr.total != coordinator.total_size)
            ):
                resp.close()
                return True, False, True, False, None, 0.5
        else:
            cl = parse_int_header(resp.headers.get("Content-Length"))
            if cl is not None and cl > (req_end_inclusive - req_start + 1):
                resp.close()
                return True, False, True, False, None, 0.5

        iface.consecutive_net_errors = 0
        if mirror is not None:
            mirror.consecutive_errors = 0
        chunk.rate_window_start = time.monotonic()
        chunk.rate_window_bytes = 0

        async for block in resp.iter_chunked(STREAM_READ_SIZE):
            if coordinator.stop_event.is_set() or coordinator.done_event.is_set():
                break
            allowed = chunk.end_excl - chunk.reserved_end
            if allowed <= 0:
                resp.close()
                break
            piece = block if len(block) <= allowed else block[:allowed]
            buf.extend(piece)
            chunk.reserved_end += len(piece)
            chunk.last_progress_time = time.monotonic()
            chunk.rate_window_bytes += len(piece)

            if len(buf) >= WRITE_BUFFER_SIZE:
                await _flush_buffer(
                    buf, chunk, writer, coordinator, progress, total_task, iface
                )

            if chunk.reserved_end >= chunk.end_excl:
                if len(block) > allowed:
                    resp.close()
                break

    if buf and writer.fatal_error is None:
        await _flush_buffer(buf, chunk, writer, coordinator, progress, total_task, iface)

    if chunk.written_end < chunk.end_excl and not coordinator.stop_event.is_set():
        made_progress = chunk.written_end > req_start
        requeue = True
        decrement_retry = not made_progress
        if not made_progress:
            backoff_sleep = 0.5

    return requeue, front, decrement_retry, net_error, fatal_reason, backoff_sleep


async def worker_loop(
    iface: InterfaceRuntime,
    slot_id: int,
    coordinator: DownloadCoordinator,
    writer: DiskWriter,
    progress: ProgressBar,
    total_task: ProgressTask,
    all_ifaces: list[InterfaceRuntime],
    original_url: str,
    expected_probe: ProbeResult,
    headers: dict[str, str],
    ssl_setting: bool,
    timeout_sec: float,
    manual_ips: bool,
    verbose: bool,
    reporter: ProgressReporter | None = None,
) -> None:
    """Pull byte ranges from coordinator and stream verified bytes to disk."""
    rep = resolve_reporter(reporter)
    try:
        while not coordinator.is_finished():
            if slot_id >= iface.target_workers:
                return
            chunk = await coordinator.acquire_chunk(iface, slot_id=slot_id)
            if chunk is None:
                return

            buf = bytearray()
            requeue = False
            front = False
            decrement_retry = False
            net_error = False
            fatal_reason: str | None = None
            backoff_sleep = 0.0
            attempt_task = asyncio.create_task(
                _execute_chunk_attempt(
                    chunk=chunk,
                    iface=iface,
                    coordinator=coordinator,
                    writer=writer,
                    progress=progress,
                    total_task=total_task,
                    all_ifaces=all_ifaces,
                    original_url=original_url,
                    buf=buf,
                    headers=headers,
                    ssl_setting=ssl_setting,
                    timeout_sec=timeout_sec,
                    backend=expected_probe.effective_backend,
                )
            )
            chunk.attempt_task = attempt_task

            try:
                (
                    requeue,
                    front,
                    decrement_retry,
                    net_error,
                    fatal_reason,
                    backoff_sleep,
                ) = await attempt_task

            except asyncio.CancelledError:
                if not attempt_task.done():
                    attempt_task.cancel()
                    with contextlib.suppress(BaseException):
                        await attempt_task
                if buf and writer.fatal_error is None:
                    with contextlib.suppress(BaseException):
                        await asyncio.shield(
                            _flush_buffer(
                                buf, chunk, writer, coordinator, progress, total_task, iface
                            )
                        )
                if coordinator.stop_event.is_set():
                    raise
                if chunk.written_end < chunk.end_excl:
                    requeue = True
                    front = True
                    net_error = True
                    iface.consecutive_net_errors += 1

            except OSError as exc:
                if writer.fatal_error is not None:
                    fatal_reason = f"Disk write error: {writer.fatal_error}"
                else:
                    requeue = True
                    net_error = True
                    iface.consecutive_net_errors += 1
                    backoff_sleep = min(0.5 * iface.consecutive_net_errors, 3.0)
                    if verbose:
                        rep.log(
                            f"[yellow]{iface.info.short_name} network error ({type(exc).__name__}): {exc}[/yellow]"
                        )

            except Exception as exc:
                if writer.fatal_error is not None:
                    fatal_reason = f"Disk write error: {writer.fatal_error}"
                elif is_network_exception(exc):
                    requeue = True
                    net_error = True
                    iface.consecutive_net_errors += 1
                    backoff_sleep = min(0.5 * iface.consecutive_net_errors, 3.0)
                    if verbose:
                        rep.log(
                            f"[yellow]{iface.info.short_name} transient error ({type(exc).__name__}): {exc}[/yellow]"
                        )
                else:
                    requeue = True
                    decrement_retry = True
                    backoff_sleep = 1.0
                    if verbose:
                        rep.log(
                            f"[yellow]{iface.info.short_name} HTTP error ({type(exc).__name__}): {exc}[/yellow]"
                        )

            finally:
                if buf and writer.fatal_error is None:
                    with contextlib.suppress(BaseException):
                        await asyncio.shield(
                            _flush_buffer(
                                buf, chunk, writer, coordinator, progress, total_task, iface
                            )
                        )

                if net_error and iface.consecutive_net_errors >= 3:
                    iface.quarantined_until = time.monotonic() + 2.0
                    if not iface.monitor_running:
                        iface.monitor_running = True
                        asyncio.create_task(
                            monitor_interface_recovery(
                                iface=iface,
                                coordinator=coordinator,
                                progress=progress,
                                original_url=original_url,
                                expected_probe=expected_probe,
                                headers=headers,
                                ssl_setting=ssl_setting,
                                timeout_sec=timeout_sec,
                                manual_ips=manual_ips,
                                verbose=verbose,
                                backend=expected_probe.effective_backend,
                                reporter=rep,
                            )
                        )

                await coordinator.complete_or_requeue(
                    chunk,
                    requeue=requeue,
                    front=front,
                    decrement_retry=decrement_retry,
                    net_error=net_error,
                    fatal_reason=fatal_reason,
                )

            if backoff_sleep > 0 and not coordinator.is_finished():
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(coordinator.stop_event.wait(), timeout=backoff_sleep)
    finally:
        iface.slot_tasks.pop(slot_id, None)


def reconcile_iface_workers(
    iface: InterfaceRuntime,
    coordinator: DownloadCoordinator,
    writer: DiskWriter,
    progress: ProgressBar,
    total_task: ProgressTask,
    all_ifaces: list[InterfaceRuntime],
    original_url: str,
    expected_probe: ProbeResult,
    headers: dict[str, str],
    ssl_setting: bool,
    timeout_sec: float,
    manual_ips: bool,
    verbose: bool,
    reporter: ProgressReporter | None = None,
) -> list[asyncio.Task]:
    """Spawn worker tasks for any active slot_id < iface.target_workers."""
    spawned: list[asyncio.Task] = []
    for slot_id in range(iface.target_workers):
        existing = iface.slot_tasks.get(slot_id)
        if existing is None or existing.done():
            t = asyncio.create_task(
                worker_loop(
                    iface=iface,
                    slot_id=slot_id,
                    coordinator=coordinator,
                    writer=writer,
                    progress=progress,
                    total_task=total_task,
                    all_ifaces=all_ifaces,
                    original_url=original_url,
                    expected_probe=expected_probe,
                    headers=headers,
                    ssl_setting=ssl_setting,
                    timeout_sec=timeout_sec,
                    manual_ips=manual_ips,
                    verbose=verbose,
                    reporter=reporter,
                )
            )
            iface.slot_tasks[slot_id] = t
            spawned.append(t)
    return spawned


async def _try_hotplug_interfaces(
    coordinator: DownloadCoordinator,
    ifaces: list[InterfaceRuntime],
    progress: ProgressBar,
    total_task: ProgressTask,
    writer: DiskWriter,
    original_url: str,
    expected_probe: ProbeResult,
    headers: dict[str, str],
    custom_headers: dict[str, str] | None,
    ssl_setting: bool,
    timeout_sec: float,
    workers_per_iface: int,
    iface_workers: dict[str, int] | None,
    auto_scale: bool,
    max_workers_per_iface: int,
    iface_filters: list[str] | None,
    include_virtual: bool,
    include_ipv6: bool,
    per_iface_dns: bool,
    hotplug_cooldown: dict[str, float],
    extra_resolvers: list[InterfaceAwareResolver],
    verbose: bool,
    reporter: ProgressReporter | None = None,
) -> None:
    rep = resolve_reporter(reporter)
    now = time.monotonic()
    existing_ips = {rt.info.ip for rt in ifaces}
    detected = (
        detect_interfaces(include_virtual=include_virtual, include_ipv6=True)
        if include_ipv6
        else detect_interfaces(include_virtual=include_virtual)
    )
    if iface_filters:
        fl = [f.lower() for f in iface_filters]
        detected = [
            i for i in detected
            if any(f in i.name.lower() or f == i.ip.lower() for f in fl)
        ]

    for cand in detected:
        if coordinator.is_finished():
            return
        if cand.ip in existing_ips:
            continue
        if now < hotplug_cooldown.get(cand.ip, 0.0):
            continue
        resolver: InterfaceAwareResolver | None = None
        try:
            resolver: InterfaceAwareResolver | None = (
                InterfaceAwareResolver(cand) if per_iface_dns else None
            )
            probe_res = await probe_url_on_interface(
                original_url,
                cand,
                headers,
                ssl_setting,
                timeout_sec=min(timeout_sec, 10.0),
                resolver=resolver,
                backend=expected_probe.effective_backend,
            )
            if (
                probe_res.total_size != expected_probe.total_size
                or not probe_res.supports_ranges
                or (
                    expected_probe.content_type != "text/html"
                    and probe_res.content_type == "text/html"
                )
                or (
                    expected_probe.etag
                    and probe_res.etag
                    and not expected_probe.etag.startswith("W/")
                    and not probe_res.etag.startswith("W/")
                    and expected_probe.etag != probe_res.etag
                )
            ):
                if resolver is not None:
                    await resolver.close()
                hotplug_cooldown[cand.ip] = now + 30.0
                continue

            if resolver is not None:
                extra_resolvers.append(resolver)
            init_w = resolve_iface_initial_workers(cand, workers_per_iface, iface_workers)
            effective_max = max(init_w, max_workers_per_iface) if auto_scale else init_w
            iface_headers = dict(headers)
            if not custom_headers or not any(k.lower() == "user-agent" for k in custom_headers):
                iface_headers["User-Agent"] = probe_res.effective_user_agent
            session = create_backend_session(
                probe_res.effective_backend,
                iface=cand,
                limit=effective_max,
                ssl_setting=ssl_setting,
                timeout_sec=timeout_sec,
                headers=iface_headers,
                resolver=resolver if probe_res.effective_backend == "aiohttp" else None,
            )
            if probe_res.cookies:
                session.update_cookies(probe_res.cookies)
            iface_task = progress.add_task(
                f"[green]+ {cand.short_name} ({cand.ip})", total=None
            )
            new_rt = InterfaceRuntime(
                idx=len(ifaces),
                info=cand,
                target_url=probe_res.final_url,
                session=session,
                task_id=iface_task,
                scaler=BDPScaler(
                    initial_workers=init_w,
                    max_workers=effective_max,
                    enabled=auto_scale,
                ),
                mirrors=[
                    MirrorTarget(
                        source_url=original_url,
                        final_url=probe_res.final_url,
                        cookies=dict(probe_res.cookies),
                    )
                ],
            )
            ifaces.append(new_rt)
            existing_ips.add(cand.ip)
            reconcile_iface_workers(
                iface=new_rt,
                coordinator=coordinator,
                writer=writer,
                progress=progress,
                total_task=total_task,
                all_ifaces=ifaces,
                original_url=original_url,
                expected_probe=expected_probe,
                headers=headers,
                ssl_setting=ssl_setting,
                timeout_sec=timeout_sec,
                manual_ips=False,
                verbose=verbose,
                reporter=rep,
            )
            async with coordinator.cond:
                coordinator.cond.notify_all()
            if verbose:
                rep.log(
                    f"[green]Hot-plugged new interface:[/green] {cand.name} ({cand.ip})"
                )
        except Exception:
            if resolver is not None:
                with contextlib.suppress(Exception):
                    await resolver.close()
            hotplug_cooldown[cand.ip] = now + 30.0


async def watchdog_loop(
    coordinator: DownloadCoordinator,
    writer: DiskWriter,
    meta_path: Path,
    meta_base: dict,
    ifaces: list[InterfaceRuntime],
    progress: ProgressBar,
    total_task: ProgressTask,
    original_url: str,
    expected_probe: ProbeResult,
    headers: dict[str, str],
    ssl_setting: bool,
    timeout_sec: float,
    manual_ips: bool,
    verbose: bool,
    offline_wait_sec: float,
    stall_timeout_sec: float = 20.0,
    hot_plug: bool = False,
    hot_plug_interval_sec: float = 3.0,
    workers_per_iface: int = 4,
    iface_workers: dict[str, int] | None = None,
    auto_scale: bool = False,
    max_workers_per_iface: int = 12,
    iface_filters: list[str] | None = None,
    include_virtual: bool = False,
    include_ipv6: bool = False,
    per_iface_dns: bool = True,
    custom_headers: dict[str, str] | None = None,
    extra_resolvers: list[InterfaceAwareResolver] | None = None,
    progress_callback: Callable[[dict], None] | None = None,
    reporter: ProgressReporter | None = None,
) -> None:
    """Checkpoints metadata, detects hot-plugged NICs, scales BDP workers, and evicts stalls."""
    all_offline_since: float | None = None
    last_checkpoint = time.monotonic()
    last_hotplug_scan = time.monotonic()
    hotplug_cooldown: dict[str, float] = {}
    resolvers_list = extra_resolvers if extra_resolvers is not None else []

    while not coordinator.is_finished():
        await asyncio.sleep(0.5)
        if coordinator.is_finished():
            break

        now = time.monotonic()

        # 1. Periodic crash-safe checkpoint
        if coordinator.dirty_meta and (now - last_checkpoint >= 2.0):
            try:
                await writer.flush()
                state = dict(meta_base)
                state["completed_ranges"] = coordinator.tracker.to_list()
                save_meta_atomic(meta_path, state)
                coordinator.dirty_meta = False
                last_checkpoint = now
            except OSError as exc:
                async with coordinator.cond:
                    coordinator.mark_stopped(f"Failed saving checkpoint metadata: {exc}")
                    coordinator.cond.notify_all()
                return

        # 2. Check if all interfaces are offline/blocked
        any_available = any(iface.is_available(now) for iface in ifaces)
        if not any_available:
            if all(iface.permanently_blocked for iface in ifaces):
                async with coordinator.cond:
                    coordinator.mark_stopped("All network interfaces were blocked (HTTP 401/403)")
                    coordinator.cond.notify_all()
                return
            if all_offline_since is None:
                all_offline_since = now
            elif offline_wait_sec <= 0 or (now - all_offline_since) >= offline_wait_sec:
                async with coordinator.cond:
                    coordinator.mark_stopped(
                        f"All interfaces remained offline for {offline_wait_sec:.0f}s; "
                        "progress saved for resume"
                    )
                    coordinator.cond.notify_all()
                return
        else:
            all_offline_since = None

        # 3. Hot-plug new interface discovery (e.g. phone USB plugged in mid-download)
        if hot_plug and (now - last_hotplug_scan >= hot_plug_interval_sec):
            last_hotplug_scan = now
            await _try_hotplug_interfaces(
                coordinator=coordinator,
                ifaces=ifaces,
                progress=progress,
                total_task=total_task,
                writer=writer,
                original_url=original_url,
                expected_probe=expected_probe,
                headers=headers,
                custom_headers=custom_headers,
                ssl_setting=ssl_setting,
                timeout_sec=timeout_sec,
                workers_per_iface=workers_per_iface,
                iface_workers=iface_workers,
                auto_scale=auto_scale,
                max_workers_per_iface=max_workers_per_iface,
                iface_filters=iface_filters,
                include_virtual=include_virtual,
                include_ipv6=include_ipv6,
                per_iface_dns=per_iface_dns,
                hotplug_cooldown=hotplug_cooldown,
                extra_resolvers=resolvers_list,
                verbose=verbose,
                reporter=reporter,
            )

        # 4. Update per-interface rates & evaluate BDP auto-scaling
        has_pending = len(coordinator.pending) > 0
        for iface in ifaces:
            iface.update_rate(now)
            if iface.is_available(now) and iface.scaler.enabled:
                prev_target = iface.target_workers
                new_target = iface.scaler.evaluate(
                    iface.bytes_downloaded, has_pending_work=has_pending, now=now
                )
                if new_target != prev_target:
                    if new_target > prev_target:
                        reconcile_iface_workers(
                            iface=iface,
                            coordinator=coordinator,
                            writer=writer,
                            progress=progress,
                            total_task=total_task,
                            all_ifaces=ifaces,
                            original_url=original_url,
                            expected_probe=expected_probe,
                            headers=headers,
                            ssl_setting=ssl_setting,
                            timeout_sec=timeout_sec,
                            manual_ips=manual_ips,
                            verbose=verbose,
                            reporter=reporter,
                        )
                    progress.update(
                        iface.task_id,
                        description=f"[cyan]{iface.info.short_name} ({iface.info.ip}) [w={new_target}]",
                    )
                    async with coordinator.cond:
                        coordinator.cond.notify_all()

        total_bps = sum(iface.ema_bps for iface in ifaces)
        total_mbs = total_bps / (1024 * 1024)
        total_mbps = (total_bps * 8) / 1_000_000
        progress.update(
            total_task,
            description=(
                f"[bold green]TOTAL COMBINED[/bold green] "
                f"[white]{total_mbs:.1f} MB/s ({total_mbps:.0f} Mbps)[/white]"
            ),
        )
        for iface in ifaces:
            if_mbs = iface.ema_bps / (1024 * 1024)
            if_mbps = (iface.ema_bps * 8) / 1_000_000
            if iface.is_available(now):
                desc = (
                    f"[cyan]{iface.info.short_name} ({iface.info.ip}) "
                    f"[w={iface.target_workers}][/cyan] "
                    f"[bold]{if_mbs:.1f} MB/s ({if_mbps:.0f} Mbps)[/bold]"
                )
            else:
                desc = (
                    f"[yellow]{iface.info.short_name} ({iface.info.ip}) "
                    f"[retrying][/yellow] {if_mbs:.1f} MB/s"
                )
            progress.update(iface.task_id, description=desc)

        if progress_callback is not None:
            completed_b = coordinator.tracker.completed_bytes()
            iface_map = {
                iface.info.name: {
                    "ip": iface.info.ip,
                    "bytes": iface.bytes_downloaded,
                    "bps": round(iface.ema_bps, 1),
                    "workers": iface.target_workers,
                    "available": iface.is_available(now),
                }
                for iface in ifaces
            }
            with contextlib.suppress(Exception):
                progress_callback(
                    {
                        "total_size": coordinator.total_size,
                        "completed_bytes": completed_b,
                        "speed_bps": round(total_bps, 1),
                        "interfaces": iface_map,
                    }
                )

        # 4. Stall & trickle-stall detection
        max_other_bps = max((iface.ema_bps for iface in ifaces), default=0.0)
        async with coordinator.cond:
            for chunk in list(coordinator.in_flight.values()):
                if chunk.attempt_task is None or chunk.attempt_task.done():
                    continue
                stalled_for = now - chunk.last_progress_time
                window_dt = now - chunk.rate_window_start
                trickle_stalled = (
                    window_dt >= 12.0
                    and (chunk.rate_window_bytes / window_dt) < 4096
                    and max_other_bps >= 100 * 1024
                )
                if stalled_for >= stall_timeout_sec or trickle_stalled:
                    chunk.attempt_task.cancel()


async def download_single_stream(
    probe: ProbeResult,
    compatible: list[tuple[InterfaceInfo, ProbeResult]],
    part_path: Path,
    headers: dict[str, str],
    ssl_setting: bool,
    timeout_sec: float,
    max_retries: int,
    stop_event: asyncio.Event,
    reporter: ProgressReporter | None = None,
    progress_callback: Callable[[dict], None] | None = None,
) -> dict[str, int]:
    """Fallback single-stream download when server lacks Range support or Content-Length."""
    rep = resolve_reporter(reporter)
    rep.log(
        "[yellow]Server does not support byte-range downloads; "
        "using single-connection failover stream.[/yellow]"
    )
    req_headers = dict(headers)
    req_headers.setdefault("User-Agent", probe.effective_user_agent or DEFAULT_USER_AGENT)
    req_headers.setdefault("Accept", "*/*")
    req_headers["Accept-Encoding"] = "identity"

    progress = rep.create_progress(spinner_name="")
    per_iface_bytes: dict[str, int] = {iface.name: 0 for iface, _ in compatible}
    last_error = "unknown error"

    with progress:
        task_id = progress.add_task("[bold green]STREAM", total=probe.total_size)

        for attempt in range(max_retries + 1):
            if stop_event.is_set():
                raise KeyboardInterrupt()

            iface, iface_probe = compatible[attempt % len(compatible)]
            bytes_written = 0
            attempt_t0 = time.monotonic()
            last_cb = 0.0
            progress.update(
                task_id,
                completed=0,
                description=f"[cyan]{iface.short_name} ({iface.ip})",
            )

            session = create_backend_session(
                iface_probe.effective_backend,
                iface=iface,
                limit=1,
                ssl_setting=ssl_setting,
                timeout_sec=timeout_sec,
                headers=req_headers,
                connect_timeout=15.0,
            )
            if iface_probe.cookies:
                session.update_cookies(iface_probe.cookies)
            try:
                async with session.request(
                    "GET", iface_probe.final_url, allow_redirects=True
                ) as resp:
                    resp.raise_for_status()
                    with open(part_path, "wb") as f:
                        async for block in resp.iter_chunked(STREAM_READ_SIZE):
                            if stop_event.is_set():
                                raise KeyboardInterrupt()
                            f.write(block)
                            n = len(block)
                            bytes_written += n
                            per_iface_bytes[iface.name] += n
                            progress.update(task_id, advance=n)
                            now_t = time.monotonic()
                            if progress_callback is not None and (now_t - last_cb) >= 0.25:
                                last_cb = now_t
                                speed_bps = bytes_written / max(now_t - attempt_t0, 0.001)
                                with contextlib.suppress(Exception):
                                    progress_callback(
                                        {
                                            "total_size": probe.total_size,
                                            "completed_bytes": bytes_written,
                                            "speed_bps": round(speed_bps, 1),
                                            "interfaces": {
                                                iface.name: {
                                                    "ip": iface.ip,
                                                    "bytes": per_iface_bytes[iface.name],
                                                    "bps": round(speed_bps, 1),
                                                    "workers": 1,
                                                    "available": True,
                                                }
                                            },
                                        }
                                    )
                        f.flush()

                if probe.total_size is not None and bytes_written != probe.total_size:
                    raise BackendNetworkError(
                        f"Expected {probe.total_size} bytes, received {bytes_written}"
                    )
                if progress_callback is not None:
                    speed_bps = bytes_written / max(time.monotonic() - attempt_t0, 0.001)
                    with contextlib.suppress(Exception):
                        progress_callback(
                            {
                                "total_size": probe.total_size or bytes_written,
                                "completed_bytes": bytes_written,
                                "speed_bps": round(speed_bps, 1),
                                "interfaces": {
                                    iface.name: {
                                        "ip": iface.ip,
                                        "bytes": per_iface_bytes[iface.name],
                                        "bps": round(speed_bps, 1),
                                        "workers": 1,
                                        "available": True,
                                    }
                                },
                            }
                        )
                return per_iface_bytes

            except KeyboardInterrupt:
                safe_unlink(part_path)
                raise
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                safe_unlink(part_path)
                if attempt < max_retries:
                    await asyncio.sleep(min(1.0 * (attempt + 1), 5.0))
            finally:
                await session.close()

    raise DownloadError(f"Single-stream download failed after retries: {last_error}")


async def download_file(
    url: str,
    output: str | None,
    candidates: list[InterfaceInfo],
    *,
    workers_per_iface: int = 4,
    iface_workers: dict[str, int] | None = None,
    auto_scale: bool = False,
    max_workers_per_iface: int = 12,
    chunk_mb: int = 0,
    overwrite: bool = False,
    restart: bool = False,
    custom_headers: dict[str, str] | None = None,
    ssl_setting: bool = True,
    timeout_sec: float = 25.0,
    max_retries: int = 5,
    offline_wait_sec: float = 120.0,
    expected_sha256: str | None = None,
    allow_tail_split: bool = True,
    manual_ips: bool = False,
    hot_plug: bool | None = None,
    hot_plug_interval_sec: float = 3.0,
    per_iface_dns: bool = True,
    iface_filters: list[str] | None = None,
    include_virtual: bool = False,
    include_ipv6: bool = False,
    mirrors: list[str] | None = None,
    strict_mirrors: bool = False,
    backend: str = "auto",
    stream_quality: str = "best",
    external_stop_event: asyncio.Event | None = None,
    progress_callback: Callable[[dict], None] | None = None,
    quiet: bool = False,
    verbose: bool = False,
    reporter: ProgressReporter | None = None,
) -> Path:
    rep = resolve_reporter(reporter)
    headers = dict(custom_headers or {})
    headers.setdefault("Accept", "*/*")
    headers["Accept-Encoding"] = "identity"

    probe_resolver_map: dict[str, InterfaceAwareResolver] = {}
    if per_iface_dns:
        for iface in candidates:
            probe_resolver_map[iface.ip] = InterfaceAwareResolver(iface)

    all_urls = [url, *(m for m in (mirrors or []) if m != url)]
    rep.log(f"[cyan]Probing URL:[/cyan] {url}")
    if len(all_urls) > 1:
        rep.log(f"[cyan]Additional mirrors:[/cyan] {len(all_urls) - 1}")
    try:
        canonical, per_iface_mirrors, probe_warnings = await preflight_probe_mirrors(
            all_urls,
            candidates,
            headers,
            ssl_setting,
            timeout_sec=min(timeout_sec, 15.0),
            resolvers=probe_resolver_map if probe_resolver_map else None,
            backend=backend,
            strict_mirrors=strict_mirrors,
        )
    finally:
        for r in probe_resolver_map.values():
            with contextlib.suppress(Exception):
                await r.close()
    compatible = [mirror_list[0] for mirror_list in per_iface_mirrors.values()]
    resolvers: list[InterfaceAwareResolver] = []
    if not any(k.lower() == "user-agent" for k in headers):
        headers["User-Agent"] = canonical.effective_user_agent

    for bad_iface, reason in probe_warnings:
        rep.log(
            f"[yellow]Skipping interface {bad_iface.name} ({bad_iface.ip}): {reason}[/yellow]"
        )

    detected_stream = is_stream_manifest(canonical.final_url, canonical.content_type) or is_stream_manifest(url)
    if detected_stream and not mirrors:
        return await download_stream(
            url=url,
            output=output,
            candidates=[iface for iface, _ in compatible],
            stream_kind=detected_stream,
            quality=stream_quality,
            workers_per_iface=workers_per_iface,
            overwrite=overwrite,
            restart=restart,
            custom_headers=custom_headers,
            ssl_setting=ssl_setting,
            timeout_sec=timeout_sec,
            max_retries=max_retries,
            backend=backend,
            per_iface_dns=per_iface_dns,
            reporter=rep,
            external_stop_event=external_stop_event,
            progress_callback=progress_callback,
        )

    final_path, part_path, meta_path = resolve_output_paths(
        output, canonical.filename, overwrite=overwrite, restart=restart
    )
    if progress_callback is not None:
        progress_callback(
            {
                "total_size": canonical.total_size,
                "completed_bytes": 0,
                "speed_bps": 0.0,
                "final_path": str(final_path),
                "interfaces": {},
            }
        )
    if final_path.parent and str(final_path.parent) != ".":
        final_path.parent.mkdir(parents=True, exist_ok=True)

    if restart:
        safe_unlink(meta_path)
        safe_unlink(part_path)

    if canonical.total_size == 0:
        with open(part_path, "wb"):
            pass
        if expected_sha256:
            actual = await asyncio.to_thread(compute_sha256, part_path)
            if actual.lower() != expected_sha256.lower():
                safe_unlink(part_path)
                raise DownloadError(
                    f"SHA-256 mismatch: expected {expected_sha256}, got {actual}"
                )
        safe_replace(part_path, final_path)
        rep.log(f"[bold green]Download complete (0 bytes):[/bold green] {final_path}")
        return final_path

    stop_event = external_stop_event if external_stop_event is not None else asyncio.Event()
    loop = asyncio.get_running_loop()
    prev_sigint = signal.getsignal(signal.SIGINT)
    sigint_count = 0

    def _handle_sigint(signum, frame):
        nonlocal sigint_count
        sigint_count += 1
        if sigint_count == 1:
            loop.call_soon_threadsafe(stop_event.set)
        else:
            signal.signal(signal.SIGINT, prev_sigint)
            raise KeyboardInterrupt()

    manage_sigint = (external_stop_event is None) and (
        threading.current_thread() is threading.main_thread()
    )
    if manage_sigint:
        signal.signal(signal.SIGINT, _handle_sigint)

    start_time = time.monotonic()
    try:
        if not canonical.supports_ranges or canonical.total_size is None:
            size_label = (
                f"{canonical.total_size / (1024 * 1024):.2f} MB"
                if canonical.total_size is not None
                else "unknown size"
            )
            rep.log(f"[green]File:[/green] {final_path} ({size_label})")
            per_iface_bytes = await download_single_stream(
                canonical,
                compatible,
                part_path,
                headers,
                ssl_setting,
                timeout_sec,
                max_retries,
                stop_event,
                reporter=rep,
                progress_callback=progress_callback,
            )
            if expected_sha256:
                actual = await asyncio.to_thread(compute_sha256, part_path)
                if actual.lower() != expected_sha256.lower():
                    safe_unlink(part_path)
                    raise DownloadError(
                        f"SHA-256 mismatch: expected {expected_sha256}, got {actual}"
                    )
            safe_replace(part_path, final_path)
            elapsed = max(time.monotonic() - start_time, 0.001)
            total_b = sum(per_iface_bytes.values())
            rep.log(
                f"\n[bold green]Download complete:[/bold green] {final_path} "
                f"({total_b / (1024 * 1024):.2f} MB in {elapsed:.1f}s, "
                f"{(total_b * 8 / 1_000_000) / elapsed:.1f} Mbps)"
            )
            return final_path

        total_size = canonical.total_size
        existing_meta = load_meta(meta_path) if not restart else None
        can_resume = False
        tracker = RangeTracker()

        if existing_meta is not None or part_path.exists():
            can_resume, reason, loaded_tracker = validate_resume(
                existing_meta, part_path, canonical, url
            )
            if can_resume:
                tracker = loaded_tracker
                pct = (tracker.completed_bytes() / total_size) * 100.0
                rep.log(
                    f"[cyan]Resuming partial download:[/cyan] {final_path} "
                    f"({pct:.1f}% already on disk)"
                )
            else:
                if existing_meta is not None and existing_meta.get("url") != url:
                    raise DownloadError(
                        f"Cannot overwrite partial download {part_path}: {reason}. "
                        "Use --restart or a different -o filename."
                    )
                rep.log(f"[yellow]Starting fresh ({reason}).[/yellow]")
                safe_unlink(meta_path)
                safe_unlink(part_path)

        needed_bytes = total_size - tracker.completed_bytes()
        if not can_resume:
            free_bytes = shutil.disk_usage(final_path.resolve().parent).free
            if free_bytes < needed_bytes:
                raise DownloadError(
                    f"Insufficient disk space: need {needed_bytes / (1024**2):.1f} MB, "
                    f"only {free_bytes / (1024**2):.1f} MB free."
                )

            def _preallocate() -> None:
                with open(part_path, "wb") as f:
                    enable_windows_sparse(f)
                    f.truncate(total_size)

            await asyncio.to_thread(_preallocate)

        meta_base = {
            "version": META_VERSION,
            "url": url,
            "total_size": total_size,
            "etag": canonical.etag,
            "last_modified": canonical.last_modified,
            "supports_ranges": True,
        }

        if tracker.is_complete(total_size):
            if expected_sha256:
                actual = await asyncio.to_thread(compute_sha256, part_path)
                if actual.lower() != expected_sha256.lower():
                    raise DownloadError(
                        f"SHA-256 mismatch on resumed file: expected {expected_sha256}, got {actual}"
                    )
            safe_replace(part_path, final_path)
            safe_unlink(meta_path)
            rep.log(f"[bold green]Download complete:[/bold green] {final_path}")
            return final_path

        rep.log(
            f"[green]File:[/green] {final_path} ({total_size / (1024 * 1024):.2f} MB)"
        )
        rep.log("[green]Active Interfaces:[/green]")
        init_workers_list: list[int] = []
        for iface, iface_probe in compatible:
            init_w = resolve_iface_initial_workers(iface, workers_per_iface, iface_workers)
            init_workers_list.append(init_w)
            speed_note = f" [{iface.speed_mbps} Mbps link]" if iface.speed_mbps > 0 else ""
            scale_note = f" (workers: {init_w}{'->auto' if auto_scale else ''})"
            mirror_count = len(per_iface_mirrors.get(iface.ip, []))
            mirror_note = f" [{mirror_count} mirrors]" if mirror_count > 1 else ""
            rep.log(
                f"  * {iface.name}: [bold]{iface.ip}[/bold]{speed_note}{scale_note} "
                f"[{iface_probe.effective_backend}]{mirror_note}"
            )

        total_workers = sum(init_workers_list)
        chunk_bytes = choose_chunk_bytes(total_size, total_workers, chunk_mb)
        missing = tracker.missing_intervals(total_size)
        chunks = build_initial_chunks(missing, chunk_bytes, max_retries=max_retries)

        coordinator = DownloadCoordinator(
            total_size=total_size,
            tracker=tracker,
            chunks=chunks,
            allow_tail_split=allow_tail_split,
            max_net_retries=max(max_retries * 4, 20),
        )

        async def _bridge_stop() -> None:
            await stop_event.wait()
            async with coordinator.cond:
                coordinator.mark_stopped()
                for ch in list(coordinator.in_flight.values()):
                    if ch.attempt_task is not None and not ch.attempt_task.done():
                        ch.attempt_task.cancel()
                coordinator.cond.notify_all()

        stop_bridge_task = asyncio.create_task(_bridge_stop())
        save_meta_atomic(meta_path, {**meta_base, "completed_ranges": tracker.to_list()})

        progress = rep.create_progress(disabled=quiet, spinner_name="line")

        file_handle = open(part_path, "r+b")
        writer = DiskWriter(file_handle)
        ifaces_rt: list[InterfaceRuntime] = []

        try:
            with progress:
                total_task = progress.add_task(
                    "[bold green]TOTAL COMBINED",
                    total=total_size,
                    completed=tracker.completed_bytes(),
                )

                for idx, ((iface, iface_probe), init_w) in enumerate(
                    zip(compatible, init_workers_list)
                ):
                    iface_task = progress.add_task(
                        f"[cyan]{iface.short_name} ({iface.ip})", total=None
                    )
                    effective_max = max(init_w, max_workers_per_iface) if auto_scale else init_w
                    iface_resolver = (
                        InterfaceAwareResolver(iface)
                        if (per_iface_dns and iface_probe.effective_backend == "aiohttp")
                        else None
                    )
                    if iface_resolver is not None:
                        resolvers.append(iface_resolver)
                    iface_headers = dict(headers)
                    if not custom_headers or not any(
                        k.lower() == "user-agent" for k in custom_headers
                    ):
                        iface_headers["User-Agent"] = iface_probe.effective_user_agent
                    session = create_backend_session(
                        iface_probe.effective_backend,
                        iface=iface,
                        limit=effective_max,
                        ssl_setting=ssl_setting,
                        timeout_sec=timeout_sec,
                        headers=iface_headers,
                        resolver=iface_resolver,
                    )
                    mirror_targets: list[MirrorTarget] = []
                    for _, m_probe in per_iface_mirrors.get(iface.ip, [(iface, iface_probe)]):
                        if m_probe.cookies:
                            session.update_cookies(m_probe.cookies)
                        mirror_targets.append(
                            MirrorTarget(
                                source_url=m_probe.source_url or url,
                                final_url=m_probe.final_url,
                                cookies=dict(m_probe.cookies),
                            )
                        )
                    scaler = BDPScaler(
                        initial_workers=init_w,
                        max_workers=effective_max,
                        enabled=auto_scale,
                    )
                    ifaces_rt.append(
                        InterfaceRuntime(
                            idx=idx,
                            info=iface,
                            target_url=iface_probe.final_url,
                            session=session,
                            task_id=iface_task,
                            scaler=scaler,
                            mirrors=mirror_targets,
                        )
                    )

                for rt in ifaces_rt:
                    reconcile_iface_workers(
                        iface=rt,
                        coordinator=coordinator,
                        writer=writer,
                        progress=progress,
                        total_task=total_task,
                        all_ifaces=ifaces_rt,
                        original_url=url,
                        expected_probe=canonical,
                        headers=headers,
                        ssl_setting=ssl_setting,
                        timeout_sec=timeout_sec,
                        manual_ips=manual_ips,
                        verbose=verbose,
                        reporter=rep,
                    )

                enable_hot_plug = (not manual_ips) if hot_plug is None else hot_plug
                watchdog_task = asyncio.create_task(
                    watchdog_loop(
                        coordinator=coordinator,
                        writer=writer,
                        meta_path=meta_path,
                        meta_base=meta_base,
                        ifaces=ifaces_rt,
                        progress=progress,
                        total_task=total_task,
                        original_url=url,
                        expected_probe=canonical,
                        headers=headers,
                        ssl_setting=ssl_setting,
                        timeout_sec=timeout_sec,
                        manual_ips=manual_ips,
                        verbose=verbose,
                        offline_wait_sec=offline_wait_sec,
                        stall_timeout_sec=max(timeout_sec * 0.8, 10.0),
                        hot_plug=enable_hot_plug,
                        hot_plug_interval_sec=hot_plug_interval_sec,
                        workers_per_iface=workers_per_iface,
                        iface_workers=iface_workers,
                        auto_scale=auto_scale,
                        max_workers_per_iface=max_workers_per_iface,
                        iface_filters=iface_filters,
                        include_virtual=include_virtual,
                        include_ipv6=include_ipv6,
                        per_iface_dns=per_iface_dns,
                        custom_headers=custom_headers,
                        extra_resolvers=resolvers,
                        progress_callback=progress_callback,
                        reporter=rep,
                    )
                )

                # Wait until coordinator completes, stops, or encounters a fatal error
                await coordinator.finished_event.wait()
                await watchdog_task

                while True:
                    active_tasks = [
                        t
                        for rt in ifaces_rt
                        for t in list(rt.slot_tasks.values())
                        if not t.done()
                    ]
                    if not active_tasks:
                        break
                    await asyncio.gather(*active_tasks, return_exceptions=True)

                async with coordinator.cond:
                    coordinator.mark_done()
                    coordinator.cond.notify_all()
        finally:
            stop_bridge_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stop_bridge_task

            with contextlib.suppress(BaseException):
                await writer.flush()
            writer.close()
            file_handle.close()

            for rt in ifaces_rt:
                await rt.session.close()
            for r in resolvers:
                with contextlib.suppress(Exception):
                    await r.close()

            if not tracker.is_complete(total_size):
                with contextlib.suppress(OSError):
                    save_meta_atomic(
                        meta_path, {**meta_base, "completed_ranges": tracker.to_list()}
                    )

        if stop_event.is_set() and coordinator.fatal_error is None:
            pct = (tracker.completed_bytes() / total_size) * 100.0
            rep.log(
                f"\n[yellow]Download paused at {pct:.1f}%.[/yellow] "
                f"Run the same command again to resume."
            )
            raise KeyboardInterrupt()

        if coordinator.fatal_error:
            raise DownloadError(coordinator.fatal_error)

        if not tracker.is_complete(total_size):
            missing_left = tracker.missing_intervals(total_size)
            raise DownloadError(
                f"Integrity check failed: {len(missing_left)} byte gap(s) remain in {part_path}"
            )

        if expected_sha256:
            rep.log("[cyan]Verifying SHA-256 checksum...[/cyan]")
            actual_hash = await asyncio.to_thread(compute_sha256, part_path)
            if actual_hash.lower() != expected_sha256.lower():
                raise DownloadError(
                    f"SHA-256 mismatch: expected {expected_sha256}, got {actual_hash}. "
                    f"Partial file kept at {part_path}"
                )

        safe_replace(part_path, final_path)
        safe_unlink(meta_path)

        if progress_callback is not None:
            with contextlib.suppress(Exception):
                progress_callback(
                    {
                        "total_size": total_size,
                        "completed_bytes": total_size,
                        "speed_bps": 0.0,
                        "interfaces": {
                            rt.info.name: {
                                "ip": rt.info.ip,
                                "bytes": rt.bytes_downloaded,
                                "bps": 0.0,
                                "workers": rt.target_workers,
                                "available": rt.is_available(),
                            }
                            for rt in ifaces_rt
                        },
                        "final_path": str(final_path),
                    }
                )

        elapsed = max(time.monotonic() - start_time, 0.001)
        session_bytes = sum(rt.bytes_downloaded for rt in ifaces_rt)
        avg_mbps = (session_bytes * 8 / 1_000_000) / elapsed
        rep.log(
            f"\n[bold green]Download complete:[/bold green] {final_path} "
            f"({total_size / (1024 * 1024):.2f} MB | {elapsed:.1f}s | avg {avg_mbps:.1f} Mbps)"
        )
        if session_bytes > 0:
            rep.log("[green]Traffic split across interfaces:[/green]")
            for rt in ifaces_rt:
                share = (rt.bytes_downloaded / session_bytes) * 100.0
                mb = rt.bytes_downloaded / (1024 * 1024)
                avg_if_mbs = mb / elapsed
                avg_if_mbps = (rt.bytes_downloaded * 8 / 1_000_000) / elapsed
                rep.log(
                    f"  * {rt.info.name} ({rt.info.ip}): {mb:.2f} MB ({share:.1f}%) "
                    f"— avg {avg_if_mbs:.1f} MB/s ({avg_if_mbps:.0f} Mbps)"
                )
        return final_path

    finally:
        if manage_sigint:
            signal.signal(signal.SIGINT, prev_sigint)
