from __future__ import annotations

import asyncio
from collections import deque
from concurrent.futures import Future
import contextlib
import ctypes
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
from urllib.parse import parse_qs, unquote, urlparse
import uuid
import webbrowser

from .models import APP_NAME, APP_VERSION, DownloadError
from .native_host import install_native_host
from .queue_daemon import DownloadJob, DownloadQueueServer
from .settings import browse_folder_dialog, validate_save_dir
from .storage import has_file_extension, sanitize_filename
from .torrents import is_torrent_target
from .updater import check_for_updates

# Dark slate theme palette matching SpeedForge Web UI & icons
BG_DARK = "#0f172a"
BG_CARD = "#1e293b"
BG_INPUT = "#0b1220"
BORDER_COLOR = "#334155"
FG_TEXT = "#f8fafc"
FG_MUTED = "#94a3b8"
ACCENT_BLUE = "#38bdf8"
ACCENT_GREEN = "#22c55e"
ACCENT_RED = "#ef4444"
ACCENT_AMBER = "#f59e0b"


def enable_windows_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    with contextlib.suppress(Exception):
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # type: ignore[attr-defined]


def apply_dark_titlebar(window) -> None:
    """Enable Windows 10/11 dark mode window frame via DWM API."""
    if sys.platform != "win32":
        return
    with contextlib.suppress(Exception):
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())  # type: ignore[attr-defined]
        if not hwnd:
            hwnd = window.winfo_id()
        DWMWA_USE_IMMERSIVE_DARK_MODE = 20
        val = ctypes.c_int(1)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(  # type: ignore[attr-defined]
            hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, ctypes.byref(val), ctypes.sizeof(val)
        )


def format_bytes(n: int | float | None) -> str:
    if not n or n <= 0:
        return "0 B"
    units = ("B", "KB", "MB", "GB", "TB")
    val = float(n)
    idx = 0
    while val >= 1024.0 and idx < len(units) - 1:
        val /= 1024.0
        idx += 1
    return f"{val:.0f} {units[idx]}" if idx == 0 else f"{val:.1f} {units[idx]}"


def format_speed(bps: float | None) -> str:
    if not bps or bps <= 0:
        return "0.0 MB/s"
    return f"{bps / (1024 * 1024):.1f} MB/s"


def derive_default_filename(url: str) -> str:
    clean = url.strip()
    parsed = urlparse(clean)
    if clean.lower().startswith("magnet:?"):
        dn = parse_qs(parsed.query).get("dn", [""])[0]
        return sanitize_filename(dn) if dn else "torrent_download"
    leaf = unquote(parsed.path.rstrip("/").split("/")[-1]) if parsed.path else ""
    if leaf and has_file_extension(leaf):
        return sanitize_filename(leaf)
    qs = parse_qs(parsed.query)
    for key in ("filename", "file", "name", "download"):
        cand = (qs.get(key) or [""])[0].strip()
        if cand:
            return sanitize_filename(cand.replace("\\", "/").split("/")[-1])
    return sanitize_filename(leaf) if leaf else "downloaded_file"


def _configure_dark_ttk_styles(root) -> None:
    from tkinter import ttk

    style = ttk.Style(root)
    with contextlib.suppress(Exception):
        style.theme_use("clam")

    style.configure(".", background=BG_DARK, foreground=FG_TEXT, fieldbackground=BG_INPUT, bordercolor=BORDER_COLOR)
    style.configure("TFrame", background=BG_DARK)
    style.configure("Card.TFrame", background=BG_CARD, relief="flat")
    style.configure("TLabel", background=BG_DARK, foreground=FG_TEXT, font=("Segoe UI", 10))
    style.configure("Card.TLabel", background=BG_CARD, foreground=FG_TEXT, font=("Segoe UI", 10))
    style.configure("Muted.TLabel", background=BG_DARK, foreground=FG_MUTED, font=("Segoe UI", 9))
    style.configure("CardMuted.TLabel", background=BG_CARD, foreground=FG_MUTED, font=("Segoe UI", 9))
    style.configure("TCheckbutton", background=BG_DARK, foreground=FG_TEXT, font=("Segoe UI", 9))
    style.map("TCheckbutton", background=[("active", BG_DARK)])
    style.configure(
        "TEntry",
        fieldbackground=BG_INPUT,
        foreground=FG_TEXT,
        insertcolor=FG_TEXT,
        bordercolor=BORDER_COLOR,
        padding=5,
    )
    style.configure(
        "TCombobox",
        fieldbackground=BG_INPUT,
        background=BG_CARD,
        foreground=FG_TEXT,
        arrowcolor=FG_TEXT,
        bordercolor=BORDER_COLOR,
        padding=4,
    )
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", BG_INPUT)],
        selectbackground=[("readonly", BG_INPUT)],
        selectforeground=[("readonly", FG_TEXT)],
    )
    style.configure(
        "Treeview",
        background=BG_CARD,
        fieldbackground=BG_CARD,
        foreground=FG_TEXT,
        rowheight=28,
        borderwidth=0,
        font=("Segoe UI", 9),
    )
    style.configure(
        "Treeview.Heading",
        background=BG_INPUT,
        foreground=ACCENT_BLUE,
        relief="flat",
        font=("Segoe UI", 9, "bold"),
    )
    style.map("Treeview", background=[("selected", "#1d4ed8")], foreground=[("selected", FG_TEXT)])


class NewDownloadDialog:
    """IDM-style modal dialog for picking Save Location & Filename before starting a download."""

    def __init__(
        self,
        parent,
        app: "SpeedForgeDesktopApp",
        *,
        existing_job: DownloadJob | None = None,
        initial_url: str = "",
    ) -> None:
        import tkinter as tk
        from tkinter import messagebox, ttk

        self.tk = tk
        self.messagebox = messagebox
        self.app = app
        self.server = app.server
        self.existing_job = existing_job

        self.win = tk.Toplevel(parent)
        self.win.title("Save File — SpeedForge" if existing_job else "New Download — SpeedForge")
        self.win.geometry("620x400")
        self.win.minsize(540, 360)
        self.win.configure(bg=BG_DARK)
        self.win.transient(parent)
        with contextlib.suppress(tk.TclError):
            self.win.attributes("-topmost", True)
        apply_dark_titlebar(self.win)

        source_label = (
            f"Incoming download from {existing_job.source.title()}"
            if existing_job is not None
            else "Add new multi-interface download (Wi-Fi + 5G)"
        )
        header = tk.Label(
            self.win, text=source_label, bg=BG_DARK, fg=ACCENT_BLUE, font=("Segoe UI", 11, "bold"), anchor="w"
        )
        header.pack(fill=tk.X, padx=16, pady=(14, 8))

        form = ttk.Frame(self.win)
        form.pack(fill=tk.BOTH, expand=True, padx=16, pady=4)
        form.columnconfigure(1, weight=1)

        # URL
        ttk.Label(form, text="Download URL:").grid(row=0, column=0, sticky="w", pady=5, padx=(0, 10))
        self.url_var = tk.StringVar(value=existing_job.url if existing_job else initial_url)
        self.url_entry = ttk.Entry(form, textvariable=self.url_var)
        self.url_entry.grid(row=0, column=1, columnspan=2, sticky="ew", pady=5)
        if existing_job is not None:
            self.url_entry.configure(state="readonly")

        # Filename (only auto-fill when URL/job actually includes a file extension;
        # leave blank otherwise so server Content-Disposition / Content-Type picks name + extension)
        initial_name = ""
        if (
            existing_job is not None
            and existing_job.filename not in ("", "pending")
            and has_file_extension(existing_job.filename)
        ):
            initial_name = existing_job.filename
        elif initial_url:
            guessed = derive_default_filename(initial_url)
            if has_file_extension(guessed):
                initial_name = guessed

        ttk.Label(form, text="Save As (File):").grid(row=1, column=0, sticky="w", pady=5, padx=(0, 10))
        self.name_var = tk.StringVar(value=initial_name)
        self.name_entry = ttk.Entry(form, textvariable=self.name_var)
        self.name_entry.grid(row=1, column=1, columnspan=2, sticky="ew", pady=5)

        if existing_job is None:
            self._last_auto_name = initial_name

            def _on_url_change(*_args) -> None:
                cur_name = self.name_var.get().strip()
                if not cur_name or cur_name == self._last_auto_name:
                    raw_u = self.url_var.get().strip()
                    if raw_u:
                        guessed = derive_default_filename(raw_u)
                        if has_file_extension(guessed):
                            self._last_auto_name = guessed
                            self.name_var.set(guessed)
                        elif cur_name == self._last_auto_name:
                            self._last_auto_name = ""
                            self.name_var.set("")

            self.url_var.trace_add("write", _on_url_change)

        # Save To Folder + Recent Folders dropdown + Browse button
        ttk.Label(form, text="Save To Folder:").grid(row=2, column=0, sticky="w", pady=5, padx=(0, 10))
        default_dir = (
            existing_job.save_dir
            if (existing_job and existing_job.save_dir)
            else self.server.settings.default_download_dir
        )
        choices = []
        for candidate in [default_dir, *self.server.settings.recent_folders]:
            if candidate and candidate not in choices:
                choices.append(candidate)

        self.dir_var = tk.StringVar(value=default_dir)
        self.dir_combo = ttk.Combobox(form, textvariable=self.dir_var, values=choices)
        self.dir_combo.grid(row=2, column=1, sticky="ew", pady=5, padx=(0, 6))

        browse_btn = tk.Button(
            form,
            text="Browse...",
            command=self._browse,
            bg=BG_CARD,
            fg=FG_TEXT,
            activebackground=BORDER_COLOR,
            activeforeground=FG_TEXT,
            relief="flat",
            padx=12,
            pady=4,
            cursor="hand2",
        )
        browse_btn.grid(row=2, column=2, sticky="e", pady=5)

        # Optional mirrors
        ttk.Label(form, text="Mirrors (optional):").grid(row=3, column=0, sticky="w", pady=5, padx=(0, 10))
        self.mirrors_var = tk.StringVar(
            value=", ".join(existing_job.mirrors) if existing_job and existing_job.mirrors else ""
        )
        ttk.Entry(form, textvariable=self.mirrors_var).grid(row=3, column=1, columnspan=2, sticky="ew", pady=5)

        # Checkboxes
        opts_frame = ttk.Frame(form)
        opts_frame.grid(row=4, column=1, columnspan=2, sticky="w", pady=(8, 4))

        self.extract_var = tk.BooleanVar(value=bool(existing_job.extract) if existing_job else False)
        self.media_var = tk.BooleanVar(value=bool(existing_job.extract_media) if existing_job else False)
        ttk.Checkbutton(opts_frame, text="Auto-extract .zip/.tar", variable=self.extract_var).pack(
            side=tk.LEFT, padx=(0, 14)
        )
        ttk.Checkbutton(opts_frame, text="Resolve via yt-dlp", variable=self.media_var).pack(side=tk.LEFT)

        pref_frame = ttk.Frame(form)
        pref_frame.grid(row=5, column=1, columnspan=2, sticky="w", pady=(4, 4))
        self.remember_default_var = tk.BooleanVar(value=False)
        self.always_ask_var = tk.BooleanVar(value=bool(self.server.settings.ask_where_to_save))
        ttk.Checkbutton(
            pref_frame, text="Set as default folder", variable=self.remember_default_var
        ).pack(side=tk.LEFT, padx=(0, 14))
        ttk.Checkbutton(
            pref_frame, text="Always ask where to save", variable=self.always_ask_var
        ).pack(side=tk.LEFT)

        size_text = (
            f"Size: {format_bytes(existing_job.total_size)} (leave Save As blank or omit extension to auto-detect)"
            if existing_job and existing_job.total_size
            else "Leave 'Save As' blank (or omit extension) to auto-detect filename & extension from server"
        )
        ttk.Label(form, text=size_text, style="Muted.TLabel").grid(
            row=6, column=0, columnspan=3, sticky="w", pady=(10, 4)
        )

        # Action Buttons
        btn_row = ttk.Frame(self.win)
        btn_row.pack(fill=tk.X, padx=16, pady=(6, 14))

        tk.Button(
            btn_row,
            text="Start Download",
            command=lambda: self._submit(start_now=True),
            bg=ACCENT_GREEN,
            fg="#052e16",
            font=("Segoe UI", 10, "bold"),
            relief="flat",
            padx=16,
            pady=6,
            cursor="hand2",
        ).pack(side=tk.RIGHT, padx=(8, 0))

        tk.Button(
            btn_row,
            text="Add Paused",
            command=lambda: self._submit(start_now=False),
            bg=BG_CARD,
            fg=FG_TEXT,
            font=("Segoe UI", 9),
            relief="flat",
            padx=12,
            pady=6,
            cursor="hand2",
        ).pack(side=tk.RIGHT, padx=(8, 0))

        tk.Button(
            btn_row,
            text="Cancel",
            command=self._cancel,
            bg=BORDER_COLOR,
            fg=FG_TEXT,
            font=("Segoe UI", 9),
            relief="flat",
            padx=12,
            pady=6,
            cursor="hand2",
        ).pack(side=tk.RIGHT)

        self.win.protocol("WM_DELETE_WINDOW", self._cancel)
        self.win.bind("<Return>", lambda _e: self._submit(start_now=True))
        self.win.bind("<Escape>", lambda _e: self._cancel())
        if existing_job is None:
            self.url_entry.focus_set()
        else:
            self.name_entry.focus_set()

    def _browse(self) -> None:
        chosen = browse_folder_dialog(self.dir_var.get().strip(), parent=self.win)
        if chosen:
            self.dir_var.set(chosen)

    def _submit(self, *, start_now: bool) -> None:
        raw_url = self.url_var.get().strip()
        parsed = urlparse(raw_url)
        if not is_torrent_target(raw_url) and (
            parsed.scheme.lower() not in ("http", "https") or not parsed.netloc
        ):
            self.messagebox.showerror("Invalid URL", "Please enter a valid http://, https://, magnet:?, or .torrent URL.", parent=self.win)
            return

        raw_dir = self.dir_var.get().strip()
        try:
            chosen_dir = validate_save_dir(raw_dir)
        except DownloadError as exc:
            self.messagebox.showerror("Invalid Folder", str(exc), parent=self.win)
            return

        custom_name = self.name_var.get().strip() or None
        mirrors = [
            m.strip()
            for m in self.mirrors_var.get().split(",")
            if m.strip() and urlparse(m.strip()).scheme.lower() in ("http", "https")
        ]
        extract_flag = bool(self.extract_var.get())
        media_flag = bool(self.media_var.get())
        remember = bool(self.remember_default_var.get())
        always_ask = bool(self.always_ask_var.get())

        if self.existing_job is not None:
            job_id = self.existing_job.id
            self.app.submit_async(
                self._confirm_existing(
                    job_id,
                    chosen_dir=str(chosen_dir),
                    filename=custom_name,
                    mirrors=mirrors,
                    extract_flag=extract_flag,
                    media_flag=media_flag,
                    start_now=start_now,
                    remember=remember,
                    always_ask=always_ask,
                )
            )
        else:
            self.app.submit_async(
                self._create_new(
                    url=raw_url,
                    chosen_dir=str(chosen_dir),
                    filename=custom_name,
                    mirrors=mirrors,
                    extract_flag=extract_flag,
                    media_flag=media_flag,
                    start_now=start_now,
                    remember=remember,
                    always_ask=always_ask,
                )
            )

        self.win.destroy()

    async def _confirm_existing(
        self,
        job_id: str,
        *,
        chosen_dir: str,
        filename: str | None,
        mirrors: list[str],
        extract_flag: bool,
        media_flag: bool,
        start_now: bool,
        remember: bool,
        always_ask: bool,
    ) -> None:
        job = self.server.jobs.get(job_id)
        if job is None:
            return
        job.mirrors = mirrors
        job.extract = extract_flag
        job.extract_media = media_flag
        self.server.confirm_job_destination(
            job_id,
            save_dir=chosen_dir,
            filename=filename,
            start_now=start_now,
            remember_default=remember,
            ask_where_to_save=always_ask,
        )

    async def _create_new(
        self,
        *,
        url: str,
        chosen_dir: str,
        filename: str | None,
        mirrors: list[str],
        extract_flag: bool,
        media_flag: bool,
        start_now: bool,
        remember: bool,
        always_ask: bool,
    ) -> None:
        self.server.update_settings(
            default_download_dir=chosen_dir if remember else None,
            recent_folder=chosen_dir,
            ask_where_to_save=always_ask,
        )
        if media_flag and not filename:
            fname, out_path = "pending", chosen_dir.rstrip("\\/") + "\\"
        else:
            fname, out_path = self.server._safe_target_path(filename, url, save_dir=chosen_dir)
        job = DownloadJob(
            id=uuid.uuid4().hex[:12],
            url=url,
            filename=fname or "pending",
            output_path=out_path,
            save_dir=chosen_dir,
            source="desktop",
            status="queued" if start_now else "paused",
            mirrors=mirrors,
            extract=extract_flag,
            extract_media=media_flag,
        )
        self.server.jobs[job.id] = job
        self.server._save_queue()
        self.server._broadcast_snapshot()
        if start_now:
            self.server._schedule_pending()

    def _cancel(self) -> None:
        if self.existing_job is not None and self.existing_job.status == "awaiting_save":
            job_id = self.existing_job.id

            async def _discard() -> None:
                self.server.jobs.pop(job_id, None)
                self.server._save_queue()
                self.server._broadcast_snapshot()

            self.app.submit_async(_discard())
        self.win.destroy()


class SettingsDialog:
    """Native Preferences dialog for Default Folder, Native Messaging, & Update check."""

    def __init__(self, parent, app: "SpeedForgeDesktopApp") -> None:
        import tkinter as tk
        from tkinter import messagebox, ttk

        self.tk = tk
        self.messagebox = messagebox
        self.app = app
        self.server = app.server

        self.win = tk.Toplevel(parent)
        self.win.title("Settings — SpeedForge")
        self.win.geometry("560x360")
        self.win.configure(bg=BG_DARK)
        self.win.transient(parent)
        apply_dark_titlebar(self.win)

        frame = ttk.Frame(self.win)
        frame.pack(fill=tk.BOTH, expand=True, padx=16, pady=14)
        frame.columnconfigure(1, weight=1)

        ttk.Label(frame, text="Default Save Folder:").grid(row=0, column=0, sticky="w", pady=6, padx=(0, 10))
        self.dir_var = tk.StringVar(value=self.server.settings.default_download_dir)
        ttk.Entry(frame, textvariable=self.dir_var).grid(row=0, column=1, sticky="ew", pady=6, padx=(0, 6))
        tk.Button(
            frame,
            text="Browse...",
            command=self._browse,
            bg=BG_CARD,
            fg=FG_TEXT,
            relief="flat",
            padx=10,
            pady=4,
        ).grid(row=0, column=2, pady=6)

        self.ask_var = tk.BooleanVar(value=bool(self.server.settings.ask_where_to_save))
        self.tray_close_var = tk.BooleanVar(value=bool(self.server.settings.minimize_to_tray_on_close))
        self.cat_var = tk.BooleanVar(value=bool(self.server.settings.auto_category_folders))
        self.clip_var = tk.BooleanVar(value=bool(app.clipboard_watch))

        ttk.Checkbutton(
            frame, text="Ask where to save downloads (Edge & clipboard links)", variable=self.ask_var
        ).grid(row=1, column=0, columnspan=3, sticky="w", pady=4)
        ttk.Checkbutton(
            frame, text="Minimize to Windows System Tray when closing window", variable=self.tray_close_var
        ).grid(row=2, column=0, columnspan=3, sticky="w", pady=4)
        ttk.Checkbutton(
            frame, text="Auto-sort by type (Archives / Videos / ISOs / Programs) when not prompted", variable=self.cat_var
        ).grid(row=3, column=0, columnspan=3, sticky="w", pady=4)
        ttk.Checkbutton(
            frame, text="Monitor clipboard for downloadable URLs", variable=self.clip_var
        ).grid(row=4, column=0, columnspan=3, sticky="w", pady=4)

        self.status_var = tk.StringVar(
            value=f"Edge / Extension Bridge: http://{self.server.host}:{self.server.port} (Native Host: com.dualdl.host)"
        )
        ttk.Label(frame, textvariable=self.status_var, style="Muted.TLabel").grid(
            row=5, column=0, columnspan=3, sticky="w", pady=(12, 6)
        )

        tools_row = ttk.Frame(frame)
        tools_row.grid(row=6, column=0, columnspan=3, sticky="w", pady=6)
        tk.Button(
            tools_row,
            text="Install Chrome & Edge Native Host",
            command=self._install_native,
            bg=BG_CARD,
            fg=FG_TEXT,
            relief="flat",
            padx=10,
            pady=5,
        ).pack(side=tk.LEFT, padx=(0, 8))
        tk.Button(
            tools_row,
            text="Check for Updates",
            command=self._check_updates,
            bg=BG_CARD,
            fg=FG_TEXT,
            relief="flat",
            padx=10,
            pady=5,
        ).pack(side=tk.LEFT)

        bottom = ttk.Frame(self.win)
        bottom.pack(fill=tk.X, padx=16, pady=(4, 14))
        tk.Button(
            bottom,
            text="Save",
            command=self._save,
            bg=ACCENT_GREEN,
            fg="#052e16",
            font=("Segoe UI", 10, "bold"),
            relief="flat",
            padx=16,
            pady=5,
        ).pack(side=tk.RIGHT, padx=(8, 0))
        tk.Button(
            bottom, text="Cancel", command=self.win.destroy, bg=BORDER_COLOR, fg=FG_TEXT, relief="flat", padx=12, pady=5
        ).pack(side=tk.RIGHT)

    def _browse(self) -> None:
        chosen = browse_folder_dialog(self.dir_var.get().strip(), parent=self.win)
        if chosen:
            self.dir_var.set(chosen)

    def _install_native(self) -> None:
        try:
            install_native_host()
            self.status_var.set("Native Messaging host registered for Microsoft Edge & Google Chrome!")
        except Exception as exc:
            self.messagebox.showerror("Native Host Error", str(exc), parent=self.win)

    def _check_updates(self) -> None:
        self.status_var.set("Checking GitHub Releases...")

        async def _check() -> None:
            try:
                info = await check_for_updates(current_version=APP_VERSION)
                if info.update_available:
                    msg = f"Update available: v{info.latest_version} — opening Releases"
                    self.app.enqueue_ui("status_msg", msg)
                    webbrowser.open(info.release_url)
                else:
                    self.app.enqueue_ui("status_msg", f"Up to date (v{info.current_version})")
            except Exception as exc:
                self.app.enqueue_ui("status_msg", f"Update check failed: {exc}")

        self.app.submit_async(_check())

    def _save(self) -> None:
        try:
            validated = validate_save_dir(self.dir_var.get().strip())
        except DownloadError as exc:
            self.messagebox.showerror("Invalid Folder", str(exc), parent=self.win)
            return

        self.app.clipboard_watch = bool(self.clip_var.get())
        ask = bool(self.ask_var.get())
        tray_close = bool(self.tray_close_var.get())
        cat_folders = bool(self.cat_var.get())
        self.app.submit_async(
            self._apply(
                str(validated), ask=ask, tray_close=tray_close, cat_folders=cat_folders
            )
        )
        self.win.destroy()

    async def _apply(self, path: str, *, ask: bool, tray_close: bool, cat_folders: bool) -> None:
        self.server.update_settings(
            default_download_dir=path,
            ask_where_to_save=ask,
            minimize_to_tray_on_close=tray_close,
            auto_category_folders=cat_folders,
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
