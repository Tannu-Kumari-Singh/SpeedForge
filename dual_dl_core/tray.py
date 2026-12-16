from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
import re
import sys
import threading
import time
from urllib.parse import urlparse
import webbrowser

from PIL import Image, ImageDraw

from .queue_daemon import DEFAULT_SERVER_PORT, DownloadQueueServer

_CLIPBOARD_EXT_RE = re.compile(
    r"\.(?:zip|7z|rar|tar|gz|xz|bz2|iso|img|exe|msi|bin|dat|apk|dmg|mkv|mp4|avi|mov|mp3|flac)(?:$|[?#])",
    re.IGNORECASE,
)


def create_tray_icon_image(size: int = 64) -> Image.Image:
    """Create a crisp dual-bar SpeedForge icon image in memory."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    pad = max(2, size // 16)
    draw.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=max(6, size // 6),
        fill=(15, 23, 42, 255),
        outline=(56, 189, 248, 255),
        width=max(2, size // 24),
    )
    bar_w = max(4, size // 6)
    left_x = size // 4 - bar_w // 2
    right_x = (size * 3) // 4 - bar_w // 2
    top_y = size // 5
    bot_y = (size * 3) // 5
    draw.rectangle([left_x, top_y, left_x + bar_w, bot_y], fill=(56, 189, 248, 255))
    draw.rectangle([right_x, top_y, right_x + bar_w, bot_y], fill=(34, 197, 94, 255))
    draw.polygon(
        [
            (size // 4, bot_y - 2),
            ((size * 3) // 4, bot_y - 2),
            (size // 2, (size * 4) // 5 + 2),
        ],
        fill=(248, 250, 252, 255),
    )
    return img


def is_downloadable_clipboard_url(text: str) -> bool:
    stripped = text.strip()
    if len(stripped) > 2048 or "\n" in stripped or " " in stripped:
        return False
    parsed = urlparse(stripped)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return False
    return bool(_CLIPBOARD_EXT_RE.search(parsed.path))


class SpeedForgeTrayApp:
    """Windows System Tray controller running DownloadQueueServer + optional drop widget."""

    def __init__(
        self,
        *,
        port: int = DEFAULT_SERVER_PORT,
        download_dir: Path | None = None,
        max_jobs: int = 2,
        default_workers: int = 4,
        auto_scale: bool = True,
        backend: str = "auto",
        open_browser: bool = False,
    ) -> None:
        self.server = DownloadQueueServer(
            host="127.0.0.1",
            port=port,
            download_dir=download_dir,
            max_jobs=max_jobs,
            default_workers=default_workers,
            auto_scale=auto_scale,
            backend=backend,
            notify=True,
        )
        self.open_browser = open_browser
        self.clipboard_watch = False
        self._stop_flag = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server_ready = threading.Event()
        self._icon = None
        self._drop_window_open = False
        self._last_clip = ""

    def dashboard_url(self) -> str:
        return f"http://{self.server.host}:{self.server.port}/#token={self.server.token}"

    def _run_daemon_thread(self) -> None:
        if sys.platform == "win32":
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop

        async def _runner() -> None:
            await self.server.start()
            self._server_ready.set()
            while not self._stop_flag.is_set():
                await asyncio.sleep(0.3)
            await self.server.stop()

        try:
            loop.run_until_complete(_runner())
        finally:
            loop.close()

    def _enqueue_url(self, url: str) -> None:
        if self._loop is None:
            return

        async def _submit() -> None:
            from .queue_daemon import DownloadJob
            import uuid

            fname, out_path = self.server._safe_target_path(None, url)
            job = DownloadJob(
                id=uuid.uuid4().hex[:12],
                url=url,
                filename=fname or "pending",
                output_path=out_path,
                status="queued",
            )
            self.server.jobs[job.id] = job
            self.server._save_queue()
            self.server._broadcast_snapshot()
            self.server._schedule_pending()

        asyncio.run_coroutine_threadsafe(_submit(), self._loop)

    def _pause_all(self) -> None:
        if self._loop is None:
            return

        async def _do() -> None:
            for job in self.server.jobs.values():
                if job.status in ("queued", "downloading"):
                    if job.stop_event is not None:
                        job.stop_event.set()
                    if job.status == "queued":
                        job.status = "paused"
            self.server._save_queue()
            self.server._broadcast_snapshot()

        asyncio.run_coroutine_threadsafe(_do(), self._loop)

    def _open_dashboard(self, *_args) -> None:
        webbrowser.open(self.dashboard_url())

    def _toggle_clipboard(self, *_args) -> None:
        self.clipboard_watch = not self.clipboard_watch

    def _show_drop_widget(self, *_args) -> None:
        if self._drop_window_open:
            return
        threading.Thread(target=self._run_drop_widget, daemon=True).start()

    def _run_drop_widget(self) -> None:
        import tkinter as tk

        self._drop_window_open = True
        try:
            root = tk.Tk()
            root.title("SpeedForge Drop")
            root.geometry("290x120")
            root.attributes("-topmost", True)
            root.configure(bg="#0f172a")

            speed_var = tk.StringVar(value="SpeedForge: 0.0 MB/s")
            lbl = tk.Label(
                root, textvariable=speed_var, fg="#38bdf8", bg="#0f172a", font=("Segoe UI", 11, "bold")
            )
            lbl.pack(pady=(10, 6))

            entry = tk.Entry(root, width=36, bg="#1e293b", fg="#f8fafc", insertbackground="#f8fafc")
            entry.pack(padx=12, pady=4)

            def submit_entry(_event=None) -> None:
                raw = entry.get().strip()
                if raw.startswith(("http://", "https://", "magnet:?")):
                    self._enqueue_url(raw)
                    entry.delete(0, tk.END)

            entry.bind("<Return>", submit_entry)
            btn_frame = tk.Frame(root, bg="#0f172a")
            btn_frame.pack(pady=4)
            tk.Button(
                btn_frame, text="Download", command=submit_entry, bg="#22c55e", fg="#05202e", relief="flat"
            ).pack(side=tk.LEFT, padx=4)
            tk.Button(
                btn_frame, text="Dashboard", command=self._open_dashboard, bg="#334155", fg="#f8fafc", relief="flat"
            ).pack(side=tk.LEFT, padx=4)

            def tick() -> None:
                if self._stop_flag.is_set():
                    root.destroy()
                    return
                bps = sum(
                    j.speed_bps for j in self.server.jobs.values() if j.status == "downloading"
                )
                speed_var.set(f"SpeedForge: {bps / (1024 * 1024):.1f} MB/s")
                if self.clipboard_watch:
                    with contextlib.suppress(tk.TclError):
                        clip = root.clipboard_get()
                        if clip != self._last_clip and is_downloadable_clipboard_url(clip):
                            self._last_clip = clip
                            self._enqueue_url(clip.strip())
                root.after(800, tick)

            root.after(500, tick)
            root.mainloop()
        finally:
            self._drop_window_open = False

    def run(self) -> None:
        import pystray

        daemon_thread = threading.Thread(target=self._run_daemon_thread, daemon=True)
        daemon_thread.start()
        self._server_ready.wait(timeout=5.0)
        if self.open_browser:
            self._open_dashboard()

        def quit_app(icon, _item) -> None:
            self._stop_flag.set()
            icon.stop()

        menu = pystray.Menu(
            pystray.MenuItem("Open SpeedForge Dashboard", self._open_dashboard, default=True),
            pystray.MenuItem("Show Drop & Paste Widget", self._show_drop_widget),
            pystray.MenuItem(
                "Clipboard Link Monitor",
                self._toggle_clipboard,
                checked=lambda _item: self.clipboard_watch,
            ),
            pystray.MenuItem("Pause All Downloads", lambda *_: self._pause_all()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit SpeedForge", quit_app),
        )
        icon = pystray.Icon("SpeedForge", create_tray_icon_image(), "SpeedForge", menu)
        self._icon = icon
        try:
            icon.run()
        finally:
            self._stop_flag.set()
            daemon_thread.join(timeout=5.0)
