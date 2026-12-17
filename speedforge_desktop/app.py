from __future__ import annotations

import asyncio
from collections import deque
from concurrent.futures import Future
import contextlib
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import uuid
import webbrowser

from speedforge_bridge.server import DownloadJob, DownloadQueueServer
from speedforge_core.models import APP_NAME, APP_VERSION

from .dialogs import (
    ACCENT_BLUE,
    ACCENT_GREEN,
    BG_CARD,
    BG_DARK,
    BG_INPUT,
    BORDER_COLOR,
    FG_MUTED,
    FG_TEXT,
    NewDownloadDialog,
    SettingsDialog,
    _configure_dark_ttk_styles,
    apply_dark_titlebar,
    browse_folder_dialog,
    enable_windows_dpi_awareness,
    format_bytes,
    format_speed,
)

class SpeedForgeDesktopApp:
    """Native Windows Desktop GUI + System Tray controller sharing DownloadQueueServer."""

    def __init__(
        self,
        *,
        port: int = 9742,
        download_dir: Path | None = None,
        state_dir: Path | None = None,
        max_jobs: int = 2,
        default_workers: int = 4,
        auto_scale: bool = True,
        backend: str = "auto",
        open_browser: bool = False,
        start_minimized: bool = False,
    ) -> None:
        self.open_browser = open_browser
        self.start_minimized = start_minimized
        self.clipboard_watch = False
        self._stop_flag = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server_ready = threading.Event()
        self._ui_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._speed_history: deque[float] = deque([0.0] * 60, maxlen=60)
        self._last_clip = ""
        self._icon = None
        self._root = None
        self._tree = None
        self._open_job_dialogs: dict[str, NewDownloadDialog] = {}

        self.server = DownloadQueueServer(
            host="127.0.0.1",
            port=port,
            download_dir=download_dir,
            state_dir=state_dir,
            max_jobs=max_jobs,
            default_workers=default_workers,
            auto_scale=auto_scale,
            backend=backend,
            notify=True,
            confirm_save_handler=self._on_daemon_confirm_save,
            show_window_handler=lambda: self.enqueue_ui("show_window", None),
            browse_handler=self._on_daemon_browse_folder,
        )

    def dashboard_url(self) -> str:
        return f"http://{self.server.host}:{self.server.port}/#token={self.server.token}"

    def enqueue_ui(self, kind: str, payload: object) -> None:
        self._ui_queue.put_nowait((kind, payload))

    def submit_async(self, coro) -> None:
        if self._loop is not None and not self._loop.is_closed():
            asyncio.run_coroutine_threadsafe(coro, self._loop)
        else:
            with contextlib.suppress(Exception):
                coro.close()

    def _on_daemon_confirm_save(self, job: DownloadJob) -> None:
        self.enqueue_ui("confirm_save", job.id)

    def _on_daemon_browse_folder(self, initial_dir: str | None) -> str | None:
        if self._root is None:
            return browse_folder_dialog(initial_dir)
        fut: Future[str | None] = Future()
        self.enqueue_ui("browse_folder", (initial_dir, fut))
        return fut.result(timeout=120.0)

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
                await asyncio.sleep(0.25)
            await self.server.stop()

        try:
            loop.run_until_complete(_runner())
        finally:
            loop.close()

    def _build_main_window(self, root):
        import tkinter as tk
        from tkinter import ttk

        self._root = root
        enable_windows_dpi_awareness()
        root.title(f"{APP_NAME} v{APP_VERSION} — Wi-Fi + 5G Download Combiner")
        root.geometry("980x620")
        root.minsize(780, 480)
        root.configure(bg=BG_DARK)
        apply_dark_titlebar(root)
        _configure_dark_ttk_styles(root)

        # Top header bar
        hdr = tk.Frame(root, bg=BG_DARK)
        hdr.pack(fill=tk.X, padx=16, pady=(12, 8))

        brand_left = tk.Frame(hdr, bg=BG_DARK)
        brand_left.pack(side=tk.LEFT)
        tk.Label(
            brand_left,
            text=f"{APP_NAME}",
            bg=BG_DARK,
            fg=FG_TEXT,
            font=("Segoe UI", 16, "bold"),
        ).pack(side=tk.LEFT)
        tk.Label(
            brand_left,
            text=f"v{APP_VERSION} • Multi-Interface Bonding",
            bg=BG_DARK,
            fg=FG_MUTED,
            font=("Segoe UI", 10),
        ).pack(side=tk.LEFT, padx=(10, 0), pady=(4, 0))

        self._speed_var = tk.StringVar(value="0.0 MB/s (0 Mbps)")
        tk.Label(
            hdr,
            textvariable=self._speed_var,
            bg=BG_CARD,
            fg=ACCENT_BLUE,
            font=("Segoe UI", 12, "bold"),
            padx=12,
            pady=4,
        ).pack(side=tk.RIGHT)

        # Adapter + folder strip
        info_bar = tk.Frame(root, bg=BG_CARD)
        info_bar.pack(fill=tk.X, padx=16, pady=(0, 8))
        self._ifaces_var = tk.StringVar(value="Detecting active network interfaces...")
        tk.Label(
            info_bar,
            textvariable=self._ifaces_var,
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 9),
            anchor="w",
            padx=10,
            pady=6,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)

        self._default_dir_var = tk.StringVar(value=f"Save Folder: {self.server.download_dir}")
        tk.Label(
            info_bar,
            textvariable=self._default_dir_var,
            bg=BG_CARD,
            fg=ACCENT_GREEN,
            font=("Segoe UI", 9),
            padx=10,
            pady=6,
        ).pack(side=tk.RIGHT)

        # Toolbar
        tb = tk.Frame(root, bg=BG_DARK)
        tb.pack(fill=tk.X, padx=16, pady=(0, 8))

        def mk_btn(text: str, cmd, *, bg=BG_CARD, fg=FG_TEXT, bold=False):
            b = tk.Button(
                tb,
                text=text,
                command=cmd,
                bg=bg,
                fg=fg,
                activebackground=BORDER_COLOR,
                activeforeground=FG_TEXT,
                relief="flat",
                font=("Segoe UI", 9, "bold" if bold else "normal"),
                padx=12,
                pady=5,
                cursor="hand2",
            )
            b.pack(side=tk.LEFT, padx=(0, 6))
            return b

        mk_btn("+ Add URL", lambda: self.open_add_dialog(), bg=ACCENT_GREEN, fg="#052e16", bold=True)
        mk_btn("Change Folder...", self._change_default_folder)
        mk_btn("Pause", self._pause_selected)
        mk_btn("Resume", self._resume_selected)
        mk_btn("Open Folder", self._open_selected_folder)
        mk_btn("Remove", self._remove_selected, bg="#3f1d28", fg="#fca5a5")
        mk_btn("Settings", lambda: SettingsDialog(root, self))

        tk.Button(
            tb,
            text="Web UI",
            command=lambda: webbrowser.open(self.dashboard_url()),
            bg=BG_DARK,
            fg=ACCENT_BLUE,
            relief="flat",
            font=("Segoe UI", 9, "underline"),
            cursor="hand2",
        ).pack(side=tk.RIGHT)

        # Live throughput sparkline canvas
        self._canvas = tk.Canvas(
            root, height=64, bg=BG_INPUT, highlightthickness=1, highlightbackground=BORDER_COLOR
        )
        self._canvas.pack(fill=tk.X, padx=16, pady=(0, 8))

        # Queue Treeview
        tree_wrap = ttk.Frame(root)
        tree_wrap.pack(fill=tk.BOTH, expand=True, padx=16, pady=(0, 8))

        cols = ("filename", "status", "progress", "size", "speed", "folder")
        self._tree = ttk.Treeview(tree_wrap, columns=cols, show="headings", selectmode="browse")
        headings = {
            "filename": ("File Name", 250, "w"),
            "status": ("Status", 100, "center"),
            "progress": ("Progress", 80, "e"),
            "size": ("Size", 110, "e"),
            "speed": ("Speed", 105, "e"),
            "folder": ("Save Folder", 250, "w"),
        }
        for key, (title, width, anchor) in headings.items():
            self._tree.heading(key, text=title)
            self._tree.column(key, width=width, anchor=anchor)  # type: ignore[arg-type]

        scroll = ttk.Scrollbar(tree_wrap, orient=tk.VERTICAL, command=self._tree.yview)
        self._tree.configure(yscrollcommand=scroll.set)
        self._tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)

        self._tree.bind("<Double-1>", lambda _e: self._open_selected_folder())

        # Footer
        foot = tk.Frame(root, bg=BG_DARK)
        foot.pack(fill=tk.X, padx=16, pady=(0, 10))
        self._status_footer = tk.StringVar(
            value=f"Edge Extension API: http://{self.server.host}:{self.server.port}"
        )
        tk.Label(
            foot, textvariable=self._status_footer, bg=BG_DARK, fg=FG_MUTED, font=("Segoe UI", 9), anchor="w"
        ).pack(side=tk.LEFT)

        root.protocol("WM_DELETE_WINDOW", self._on_close_button)
        return root

    def open_add_dialog(self, initial_url: str = "") -> None:
        if self._root is not None:
            self._show_window()
            NewDownloadDialog(self._root, self, initial_url=initial_url)

    def _show_window(self) -> None:
        if self._root is not None:
            with contextlib.suppress(Exception):
                self._root.deiconify()
                self._root.lift()
                self._root.focus_force()

    def _on_close_button(self) -> None:
        if self.server.settings.minimize_to_tray_on_close and self._icon is not None and self._root is not None:
            self._root.withdraw()
        else:
            self.shutdown()

    def shutdown(self) -> None:
        self._stop_flag.set()
        if self._icon is not None:
            with contextlib.suppress(Exception):
                self._icon.stop()
        if self._root is not None:
            with contextlib.suppress(Exception):
                self._root.quit()
                self._root.destroy()

    def _selected_job_id(self) -> str | None:
        if self._tree is None:
            return None
        sel = self._tree.selection()
        return str(sel[0]) if sel else None

    def _change_default_folder(self) -> None:
        chosen = browse_folder_dialog(str(self.server.download_dir), parent=self._root)
        if chosen:
            self.submit_async(self._set_default_dir_async(chosen))

    async def _set_default_dir_async(self, chosen: str) -> None:
        self.server.update_settings(default_download_dir=chosen)

    def _pause_selected(self) -> None:
        jid = self._selected_job_id()
        if not jid:
            return

        async def _act() -> None:
            job = self.server.jobs.get(jid)
            if job and job.status in ("queued", "downloading"):
                if job.stop_event is not None:
                    job.stop_event.set()
                if job.status == "queued":
                    job.status = "paused"
                self.server._save_queue()
                self.server._broadcast_snapshot()

        self.submit_async(_act())

    def _resume_selected(self) -> None:
        jid = self._selected_job_id()
        if not jid:
            return
        job = self.server.jobs.get(jid)
        if job and job.status == "awaiting_save" and self._root is not None:
            NewDownloadDialog(self._root, self, existing_job=job)
            return

        async def _act() -> None:
            j = self.server.jobs.get(jid)
            if j and j.status in ("paused", "failed"):
                j.status = "queued"
                j.error = None
                j.cancel_requested = False
                self.server._save_queue()
                self.server._broadcast_snapshot()
                self.server._schedule_pending()

        self.submit_async(_act())

    def _open_selected_folder(self) -> None:
        jid = self._selected_job_id()
        if not jid:
            return
        job = self.server.jobs.get(jid)
        if not job:
            return
        target = Path(job.output_path) if job.output_path else self.server.download_dir
        if sys.platform == "win32":
            with contextlib.suppress(OSError):
                if target.exists() and target.is_file():
                    subprocess.Popen(["explorer.exe", f"/select,{target}"])
                else:
                    folder = target if target.is_dir() else Path(job.save_dir or self.server.download_dir)
                    if folder.exists():
                        os.startfile(str(folder))  # type: ignore[attr-defined]

    def _remove_selected(self) -> None:
        jid = self._selected_job_id()
        if not jid:
            return

        async def _act() -> None:
            job = self.server.jobs.get(jid)
            if not job:
                return
            if job.status == "downloading":
                job.cancel_requested = True
                if job.stop_event is not None:
                    job.stop_event.set()
            else:
                self.server.jobs.pop(jid, None)
                self.server._save_queue()
                self.server._broadcast_snapshot()

        self.submit_async(_act())

    def _pause_all(self) -> None:
        async def _act() -> None:
            for job in self.server.jobs.values():
                if job.status in ("queued", "downloading"):
                    if job.stop_event is not None:
                        job.stop_event.set()
                    if job.status == "queued":
                        job.status = "paused"
            self.server._save_queue()
            self.server._broadcast_snapshot()

        self.submit_async(_act())

    def _refresh_ui(self) -> None:
        if self._root is None or self._tree is None:
            return
        try:
            if not self._root.winfo_exists():
                return
        except Exception:
            return
        if self._stop_flag.is_set():
            self.shutdown()
            return

        # Drain queued cross-thread GUI events
        while True:
            try:
                kind, payload = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "confirm_save":
                job = self.server.jobs.get(str(payload))
                if job is not None and job.status == "awaiting_save":
                    self._show_window()
                    existing = self._open_job_dialogs.get(job.id)
                    if existing is not None:
                        with contextlib.suppress(Exception):
                            if existing.win.winfo_exists():
                                existing.win.lift()
                                existing.win.focus_force()
                                continue
                    NewDownloadDialog(self._root, self, existing_job=job)
            elif kind == "show_window":
                self._show_window()
            elif kind == "add_url":
                self.open_add_dialog(str(payload or ""))
            elif kind == "change_default":
                self._show_window()
                self._change_default_folder()
            elif kind == "browse_folder":
                init_dir, fut = payload  # type: ignore[misc]
                try:
                    chosen = browse_folder_dialog(init_dir, parent=self._root)
                    fut.set_result(chosen)
                except Exception as exc:
                    fut.set_exception(exc)
            elif kind == "status_msg":
                self._status_footer.set(str(payload))
            elif kind == "quit":
                self.shutdown()
                return

        # Clipboard monitoring (routes through NewDownloadDialog if ask_where_to_save=True)
        if self.clipboard_watch:
            import tkinter as tk
            from .tray import is_downloadable_clipboard_url

            with contextlib.suppress(tk.TclError):
                clip = self._root.clipboard_get()
                if clip != self._last_clip and is_downloadable_clipboard_url(clip):
                    self._last_clip = clip
                    if self.server.settings.ask_where_to_save:
                        self.open_add_dialog(clip.strip())
                    else:
                        self.submit_async(self._quick_enqueue_clipboard(clip.strip()))

        # Update speed + interface bar
        jobs = sorted(self.server.jobs.values(), key=lambda j: j.created_at, reverse=True)
        total_bps = sum(j.speed_bps for j in jobs if j.status == "downloading")
        self._speed_var.set(f"{format_speed(total_bps)} ({(total_bps * 8) / 1e6:.0f} Mbps)")
        self._default_dir_var.set(f"Save Folder: {self.server.download_dir}")

        ifaces = self.server._get_candidates()
        if ifaces:
            self._ifaces_var.set("Adapters: " + "  +  ".join(f"{i.name} ({i.ip})" for i in ifaces))
        else:
            self._ifaces_var.set("No active adapters detected")

        # Update sparkline canvas
        self._speed_history.append(total_bps)
        w = max(200, self._canvas.winfo_width())
        h = max(40, self._canvas.winfo_height())
        self._canvas.delete("all")
        max_bps = max(1024 * 1024, max(self._speed_history))
        pts: list[float] = []
        n_samples = len(self._speed_history)
        for idx, bps in enumerate(self._speed_history):
            x = (idx / max(1, n_samples - 1)) * (w - 8) + 4
            y = (h - 6) - (bps / max_bps) * (h - 14)
            pts.extend((x, y))
        if len(pts) >= 4:
            self._canvas.create_line(*pts, fill=ACCENT_BLUE, width=2, smooth=True)

        # Sync Treeview rows preserving selection
        selected = self._selected_job_id()
        existing_ids = set(self._tree.get_children())
        wanted_ids = [j.id for j in jobs]
        for old_id in existing_ids - set(wanted_ids):
            self._tree.delete(old_id)
        for pos, job in enumerate(jobs):
            d = job.to_dict()
            vals = (
                d["filename"],
                d["status"],
                f"{d['progress_pct']:.1f}%",
                f"{format_bytes(d['completed_bytes'])} / {format_bytes(d['total_size']) if d['total_size'] else '?'}",
                format_speed(d["speed_bps"]) if d["status"] == "downloading" else "-",
                d["save_dir"],
            )
            if job.id in existing_ids:
                self._tree.item(job.id, values=vals)
                self._tree.move(job.id, "", pos)
            else:
                self._tree.insert("", pos, iid=job.id, values=vals)
        if selected and selected in wanted_ids:
            with contextlib.suppress(Exception):
                self._tree.selection_set(selected)

        self._root.after(300, self._refresh_ui)

    async def _quick_enqueue_clipboard(self, url: str) -> None:
        fname, out_path = self.server._safe_target_path(None, url)
        job = DownloadJob(
            id=uuid.uuid4().hex[:12],
            url=url,
            filename=fname or "pending",
            output_path=out_path,
            save_dir=str(self.server.download_dir),
            source="clipboard",
            status="queued",
        )
        self.server.jobs[job.id] = job
        self.server._save_queue()
        self.server._broadcast_snapshot()
        self.server._schedule_pending()

    def _start_tray_icon(self) -> None:
        import pystray
        from .tray import create_tray_icon_image

        menu = pystray.Menu(
            pystray.MenuItem(
                "Open SpeedForge", lambda *_: self.enqueue_ui("show_window", None), default=True
            ),
            pystray.MenuItem("New Download...", lambda *_: self.enqueue_ui("add_url", "")),
            pystray.MenuItem(
                "Change Default Save Folder...", lambda *_: self.enqueue_ui("change_default", None)
            ),
            pystray.MenuItem(
                "Clipboard Link Monitor",
                self._toggle_clipboard,
                checked=lambda _item: self.clipboard_watch,
            ),
            pystray.MenuItem("Pause All Downloads", lambda *_: self._pause_all()),
            pystray.MenuItem("Open Web Dashboard (Browser)", lambda *_: webbrowser.open(self.dashboard_url())),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Quit SpeedForge",
                lambda *_: (self._stop_flag.set(), self.enqueue_ui("quit", None)),
            ),
        )
        self._icon = pystray.Icon("SpeedForge", create_tray_icon_image(), "SpeedForge", menu)
        self._icon.run_detached()

    def _toggle_clipboard(self, *_args) -> None:
        self.clipboard_watch = not self.clipboard_watch

    def run(self) -> None:
        import tkinter as tk

        daemon_thread = threading.Thread(target=self._run_daemon_thread, daemon=True)
        daemon_thread.start()
        self._server_ready.wait(timeout=5.0)

        root = tk.Tk()
        self._build_main_window(root)
        if self.start_minimized:
            root.withdraw()
        if self.open_browser:
            webbrowser.open(self.dashboard_url())

        with contextlib.suppress(Exception):
            self._start_tray_icon()

        root.after(250, self._refresh_ui)
        try:
            root.mainloop()
        finally:
            self._stop_flag.set()
            if self._icon is not None:
                with contextlib.suppress(Exception):
                    self._icon.stop()
            daemon_thread.join(timeout=5.0)
