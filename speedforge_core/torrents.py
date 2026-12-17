from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import importlib.util
from pathlib import Path
import time

from .models import DownloadError, InterfaceInfo
from .progress import ProgressReporter, resolve_reporter


def is_libtorrent_available() -> bool:
    return importlib.util.find_spec("libtorrent") is not None


def is_torrent_target(target: str) -> bool:
    low = target.strip().lower()
    return low.startswith("magnet:?") or low.endswith(".torrent")


async def download_torrent(
    target: str,
    output_dir: Path,
    candidates: list[InterfaceInfo],
    *,
    progress_callback: Callable[[dict], None] | None = None,
    stop_event: asyncio.Event | None = None,
    reporter: ProgressReporter | None = None,
) -> Path:
    """Download a .torrent file or magnet link bound across all active interface IPs."""
    rep = resolve_reporter(reporter)
    if not is_libtorrent_available():
        raise DownloadError(
            "BitTorrent / Magnet downloads require 'libtorrent' (python-libtorrent), "
            "which is not installed in this environment. Install a Windows wheel for Python 3.11 "
            "or download HTTP/HTTPS / HLS / DASH URLs directly."
        )

    import libtorrent as lt

    output_dir.mkdir(parents=True, exist_ok=True)
    iface_list = ",".join(i.ip for i in candidates)
    settings = {
        "user_agent": "SpeedForge/1.0",
        "listen_interfaces": ",".join(f"{i.ip}:0" for i in candidates) if candidates else "0.0.0.0:0",
    }
    if iface_list:
        settings["outgoing_interfaces"] = iface_list

    ses = lt.session(settings)
    params = lt.parse_magnet_uri(target) if target.lower().startswith("magnet:?") else {"ti": lt.torrent_info(target)}
    params["save_path"] = str(output_dir)
    handle = ses.add_torrent(params)

    rep.log(f"[cyan]Starting dual-interface torrent on:[/cyan] {iface_list or 'default'}")
    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                raise KeyboardInterrupt()
            st = handle.status()
            if progress_callback is not None:
                progress_callback(
                    {
                        "total_size": int(st.total_wanted or 0),
                        "completed_bytes": int(st.total_wanted_done or 0),
                        "speed_bps": float(st.download_rate or 0.0),
                        "interfaces": {
                            i.name: {"ip": i.ip, "bytes": 0, "bps": 0.0} for i in candidates
                        },
                    }
                )
            if st.is_seeding or (st.total_wanted > 0 and st.total_wanted_done >= st.total_wanted):
                name = st.name or "torrent_download"
                result_path = output_dir / name
                rep.log(f"[bold green]Torrent complete:[/bold green] {result_path}")
                return result_path
            await asyncio.sleep(0.5)
    finally:
        with contextlib.suppress(Exception):
            ses.pause()
        time.sleep(0.05)
