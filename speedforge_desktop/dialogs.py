from __future__ import annotations

import contextlib
import ctypes
from pathlib import Path
import subprocess
import sys
from urllib.parse import parse_qs, unquote, urlparse
import uuid
import webbrowser

from speedforge_bridge.native_host import install_native_host
from speedforge_bridge.server import DownloadJob
from speedforge_core.models import APP_VERSION, DownloadError
from speedforge_core.post_actions import (
    get_ffmpeg_install_command,
    get_windows_autostart,
    is_ffmpeg_available,
)
from speedforge_core.settings import validate_save_dir
from speedforge_core.storage import has_file_extension, sanitize_filename
from speedforge_core.time_schedule import parse_time_window
from speedforge_core.torrents import is_libtorrent_available, is_torrent_target
from speedforge_core.updater import (
    check_for_updates,
    download_and_verify_update,
    launch_installer,
    resolve_update_sha256,
)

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


def browse_folder_dialog(
    initial_dir: str | Path | None = None,
    title: str = "Select Save Folder — SpeedForge",
    parent=None,
) -> str | None:
    """Open a native OS directory picker dialog synchronously."""
    import tkinter as tk
    from tkinter import filedialog

    init_str = str(initial_dir or (Path.home() / "Downloads"))
    owns_root = parent is None
    root = parent
    if owns_root:
        root = tk.Tk()
        root.withdraw()
        with contextlib.suppress(tk.TclError):
            root.attributes("-topmost", True)
    try:
        chosen = filedialog.askdirectory(parent=root, initialdir=init_str, title=title, mustexist=False)
        return str(Path(chosen).resolve()) if chosen else None
    finally:
        if owns_root and root is not None:
            with contextlib.suppress(tk.TclError):
                root.destroy()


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
        self.win.geometry("640x430")
        self.win.minsize(560, 390)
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

        # Adapter selection
        ttk.Label(form, text="Network Links:").grid(row=6, column=0, sticky="w", pady=4, padx=(0, 10))
        iface_frame = ttk.Frame(form)
        iface_frame.grid(row=6, column=1, columnspan=2, sticky="w", pady=4)
        self._iface_vars: list[tuple[str, tk.BooleanVar]] = []
        avail_ifaces = self.server._get_candidates()
        pre_allowed = {x.lower() for x in (existing_job.allowed_interfaces if existing_job else [])}
        for iface in avail_ifaces:
            checked = (
                (not pre_allowed)
                or (iface.name.lower() in pre_allowed)
                or (iface.ip.lower() in pre_allowed)
            )
            bv = tk.BooleanVar(value=checked)
            self._iface_vars.append((iface.name, bv))
            ttk.Checkbutton(
                iface_frame, text=f"{iface.name} ({iface.ip})", variable=bv
            ).pack(side=tk.LEFT, padx=(0, 10))
        if not avail_ifaces:
            ttk.Label(iface_frame, text="No active adapters detected", style="Muted.TLabel").pack(side=tk.LEFT)

        size_text = (
            f"Size: {format_bytes(existing_job.total_size)} (leave Save As blank or omit extension to auto-detect)"
            if existing_job and existing_job.total_size
            else "Leave 'Save As' blank (or omit extension) to auto-detect filename & extension from server"
        )
        ttk.Label(form, text=size_text, style="Muted.TLabel").grid(
            row=7, column=0, columnspan=3, sticky="w", pady=(8, 4)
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
        if existing_job is not None:
            app._open_job_dialogs[existing_job.id] = self
            self.win.bind(
                "<Destroy>",
                lambda ev, jid=existing_job.id: (
                    app._open_job_dialogs.pop(jid, None) if ev.widget is self.win else None
                ),
            )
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
        allowed_interfaces: list[str] = []
        if self._iface_vars:
            selected_names = [name for name, bv in self._iface_vars if bv.get()]
            if not selected_names:
                self.messagebox.showerror(
                    "No Network Selected",
                    "Please keep at least one network adapter checked.",
                    parent=self.win,
                )
                return
            if len(selected_names) < len(self._iface_vars):
                allowed_interfaces = selected_names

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
                    allowed_interfaces=allowed_interfaces,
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
                    allowed_interfaces=allowed_interfaces,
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
        allowed_interfaces: list[str],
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
        job.allowed_interfaces = list(allowed_interfaces)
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
        allowed_interfaces: list[str],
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
            allowed_interfaces=list(allowed_interfaces),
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
        self.win.geometry("600x520")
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
        self.autostart_var = tk.BooleanVar(
            value=bool(self.server.settings.start_with_windows or get_windows_autostart())
        )
        self.sched_enabled_var = tk.BooleanVar(value=bool(self.server.settings.schedule_enabled))
        self.sched_window_var = tk.StringVar(value=self.server.settings.schedule_window)
        self.sched_power_var = tk.StringVar(value=self.server.settings.schedule_power_action)

        ttk.Checkbutton(
            frame, text="Ask where to save downloads (Edge & clipboard links)", variable=self.ask_var
        ).grid(row=1, column=0, columnspan=3, sticky="w", pady=3)
        ttk.Checkbutton(
            frame, text="Minimize to Windows System Tray when closing window", variable=self.tray_close_var
        ).grid(row=2, column=0, columnspan=3, sticky="w", pady=3)
        ttk.Checkbutton(
            frame, text="Auto-sort by type (Archives / Videos / ISOs / Programs) when not prompted", variable=self.cat_var
        ).grid(row=3, column=0, columnspan=3, sticky="w", pady=3)
        ttk.Checkbutton(
            frame, text="Monitor clipboard for downloadable URLs", variable=self.clip_var
        ).grid(row=4, column=0, columnspan=3, sticky="w", pady=3)
        ttk.Checkbutton(
            frame, text="Start SpeedForge minimized to tray when Windows signs in", variable=self.autostart_var
        ).grid(row=5, column=0, columnspan=3, sticky="w", pady=3)

        # Night-Mode Scheduler row
        sched_box = ttk.Frame(frame)
        sched_box.grid(row=6, column=0, columnspan=3, sticky="ew", pady=(10, 4))
        ttk.Checkbutton(
            sched_box, text="Night Schedule (HH:MM-HH:MM):", variable=self.sched_enabled_var
        ).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Entry(sched_box, textvariable=self.sched_window_var, width=14).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Label(sched_box, text="After finish:").pack(side=tk.LEFT, padx=(0, 6))
        ttk.Combobox(
            sched_box,
            textvariable=self.sched_power_var,
            values=("none", "sleep", "shutdown"),
            state="readonly",
            width=10,
        ).pack(side=tk.LEFT)

        # Runtime capabilities (FFmpeg & Torrents)
        ff_ok = is_ffmpeg_available()
        tor_ok = is_libtorrent_available()
        cap_row = ttk.Frame(frame)
        cap_row.grid(row=7, column=0, columnspan=3, sticky="ew", pady=(10, 4))
        cap_text = (
            f"FFmpeg (HLS/DASH muxing): {'Ready' if ff_ok else 'Missing'}   •   "
            f"Torrents (libtorrent): {'Ready' if tor_ok else 'Not installed'}"
        )
        ttk.Label(cap_row, text=cap_text, style="Muted.TLabel").pack(side=tk.LEFT)
        if not ff_ok:
            tk.Button(
                cap_row,
                text="Install FFmpeg...",
                command=self._install_ffmpeg,
                bg=BG_CARD,
                fg=ACCENT_BLUE,
                relief="flat",
                padx=8,
                pady=2,
            ).pack(side=tk.RIGHT)

        self.status_var = tk.StringVar(
            value=f"Extension Bridge: http://{self.server.host}:{self.server.port} (Native Host: com.dualdl.host)"
        )
        ttk.Label(frame, textvariable=self.status_var, style="Muted.TLabel").grid(
            row=8, column=0, columnspan=3, sticky="w", pady=(10, 6)
        )

        tools_row = ttk.Frame(frame)
        tools_row.grid(row=9, column=0, columnspan=3, sticky="w", pady=6)
        tk.Button(
            tools_row,
            text="Install Browser Native Host (Edge/Chrome/Firefox)",
            command=self._install_native,
            bg=BG_CARD,
            fg=FG_TEXT,
            relief="flat",
            padx=10,
            pady=5,
        ).pack(side=tk.LEFT, padx=(0, 8))
        tk.Button(
            tools_row,
            text="Check & Install Updates",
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
            self.status_var.set("Native Messaging host registered for Edge, Chrome & Firefox!")
        except Exception as exc:
            self.messagebox.showerror("Native Host Error", str(exc), parent=self.win)

    def _install_ffmpeg(self) -> None:
        cmd = get_ffmpeg_install_command()
        if sys.platform == "win32":
            try:
                subprocess.Popen(["cmd", "/k", cmd])
                self.status_var.set(f"Opened installer terminal: {cmd} (restart SpeedForge after completion)")
                return
            except OSError:
                pass
        self.messagebox.showinfo("Install FFmpeg", f"Run in terminal:\n\n{cmd}", parent=self.win)

    def _check_updates(self) -> None:
        self.status_var.set("Checking GitHub Releases...")

        async def _check() -> None:
            info = None
            resolved_sha = None
            err_msg: str | None = None
            try:
                info = await check_for_updates(current_version=APP_VERSION)
                if info.update_available:
                    resolved_sha = await resolve_update_sha256(info)
            except Exception as exc:
                err_msg = f"Update check failed: {exc}"

            def _apply_local() -> None:
                if err_msg is not None or info is None:
                    msg = err_msg or "Update check failed"
                    self.app.enqueue_ui("status_msg", msg)
                    with contextlib.suppress(Exception):
                        if self.win.winfo_exists():
                            self.status_var.set(msg)
                    return

                if not info.update_available:
                    msg = f"Up to date (v{info.current_version})"
                    self.app.enqueue_ui("status_msg", msg)
                    with contextlib.suppress(Exception):
                        if self.win.winfo_exists():
                            self.status_var.set(msg)
                    return

                if info.asset_url:
                    msg = f"Update v{info.latest_version} ready!"
                    self.app.enqueue_ui("status_msg", msg)
                    with contextlib.suppress(Exception):
                        if self.win.winfo_exists():
                            self.status_var.set(msg)
                    want_auto = self.messagebox.askyesnocancel(
                        "SpeedForge Update Available",
                        f"New version v{info.latest_version} is available (installed: v{info.current_version}).\n\n"
                        f"Download {info.asset_name or 'installer'} now via SpeedForge, verify SHA-256, and run setup?\n\n"
                        "(Choose No to open the GitHub Releases page instead.)",
                        parent=self.win if self.win.winfo_exists() else self.app._root,
                    )
                    if want_auto is True:
                        self.app.submit_async(self._download_and_run_update(info, resolved_sha))
                    elif want_auto is False:
                        webbrowser.open(info.release_url)
                else:
                    msg = f"Update available: v{info.latest_version} — opening Releases"
                    self.app.enqueue_ui("status_msg", msg)
                    webbrowser.open(info.release_url)

            with contextlib.suppress(Exception):
                self.win.after(0, _apply_local)

        self.app.submit_async(_check())

    async def _download_and_run_update(self, info, expected_sha: str | None) -> None:
        self.app.enqueue_ui("status_msg", f"Downloading v{info.latest_version} installer...")
        try:
            candidates = self.server._get_candidates()
            if not candidates:
                raise DownloadError("No active network adapters available")
            dl_path = await download_and_verify_update(
                info,
                self.server.download_dir,
                candidates,
                expected_sha256=expected_sha,
            )
            self.app.enqueue_ui("status_msg", f"Verified v{info.latest_version} installer: {dl_path.name}")
            launch_installer(dl_path)
        except Exception as exc:
            self.app.enqueue_ui("status_msg", f"Update download failed: {exc}")

    def _save(self) -> None:
        try:
            validated = validate_save_dir(self.dir_var.get().strip())
        except DownloadError as exc:
            self.messagebox.showerror("Invalid Folder", str(exc), parent=self.win)
            return

        raw_win = self.sched_window_var.get().strip() or "01:00-07:00"
        if bool(self.sched_enabled_var.get()) or raw_win:
            try:
                raw_win = parse_time_window(raw_win).raw
            except DownloadError as exc:
                self.messagebox.showerror("Invalid Schedule Window", str(exc), parent=self.win)
                return

        self.app.clipboard_watch = bool(self.clip_var.get())
        ask = bool(self.ask_var.get())
        tray_close = bool(self.tray_close_var.get())
        cat_folders = bool(self.cat_var.get())
        autostart = bool(self.autostart_var.get())
        sched_enabled = bool(self.sched_enabled_var.get())
        sched_power = self.sched_power_var.get().strip() or "none"

        self.app.submit_async(
            self._apply(
                str(validated),
                ask=ask,
                tray_close=tray_close,
                cat_folders=cat_folders,
                autostart=autostart,
                sched_enabled=sched_enabled,
                sched_window=raw_win,
                sched_power=sched_power,
            )
        )
        self.win.destroy()

    async def _apply(
        self,
        path: str,
        *,
        ask: bool,
        tray_close: bool,
        cat_folders: bool,
        autostart: bool,
        sched_enabled: bool,
        sched_window: str,
        sched_power: str,
    ) -> None:
        try:
            self.server.update_settings(
                default_download_dir=path,
                ask_where_to_save=ask,
                minimize_to_tray_on_close=tray_close,
                auto_category_folders=cat_folders,
                schedule_enabled=sched_enabled,
                schedule_window=sched_window,
                schedule_power_action=sched_power,
                start_with_windows=autostart,
            )
        except Exception as exc:
            self.app.enqueue_ui("status_msg", f"Failed to save settings: {exc}")
