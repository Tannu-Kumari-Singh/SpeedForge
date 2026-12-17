from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
import json
from pathlib import Path
import sys
from typing import Any

from .models import DownloadError, WINDOWS_RESERVED_NAMES
from .storage import save_meta_atomic

DEFAULT_STATE_DIR = Path.home() / ".dual_dl"

DEFAULT_CATEGORY_FOLDERS: dict[str, tuple[str, ...]] = {
    "Archives": (".zip", ".7z", ".rar", ".tar", ".gz", ".xz", ".bz2"),
    "Videos": (".mp4", ".mkv", ".avi", ".mov", ".webm", ".ts"),
    "ISOs": (".iso", ".img", ".bin"),
    "Programs": (".exe", ".msi", ".apk", ".dmg"),
}


def validate_save_dir(raw_path: str | Path) -> Path:
    """Validate and ensure a local destination folder exists and is writable."""
    text = str(raw_path or "").strip()
    if not text or "\x00" in text:
        raise DownloadError("Save folder path cannot be empty")
    if text.startswith("\\\\.\\"):
        raise DownloadError(f"Unsafe device path rejected: {text!r}")

    try:
        candidate = Path(text).expanduser().resolve()
    except OSError as exc:
        raise DownloadError(f"Invalid save folder {text!r}: {exc}") from exc

    if candidate.name and candidate.name.upper() in WINDOWS_RESERVED_NAMES:
        raise DownloadError(f"Reserved Windows name cannot be used as folder: {candidate}")

    if candidate.exists() and not candidate.is_dir():
        raise DownloadError(f"Save destination exists and is a file, not a folder: {candidate}")

    try:
        candidate.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DownloadError(f"Cannot create or access folder {candidate}: {exc}") from exc

    return candidate


@dataclass
class AppSettings:
    default_download_dir: str = field(default_factory=lambda: str((Path.home() / "Downloads").resolve()))
    recent_folders: list[str] = field(default_factory=list)
    ask_where_to_save: bool = True
    minimize_to_tray_on_close: bool = True
    auto_category_folders: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "default_download_dir": self.default_download_dir,
            "recent_folders": list(self.recent_folders),
            "ask_where_to_save": bool(self.ask_where_to_save),
            "minimize_to_tray_on_close": bool(self.minimize_to_tray_on_close),
            "auto_category_folders": bool(self.auto_category_folders),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AppSettings":
        fallback = str((Path.home() / "Downloads").resolve())
        default_dir = str(raw.get("default_download_dir") or fallback).strip() or fallback
        recents = [str(p).strip() for p in (raw.get("recent_folders") or []) if str(p).strip()]
        return cls(
            default_download_dir=default_dir,
            recent_folders=recents[:10],
            ask_where_to_save=bool(raw.get("ask_where_to_save", True)),
            minimize_to_tray_on_close=bool(raw.get("minimize_to_tray_on_close", True)),
            auto_category_folders=bool(raw.get("auto_category_folders", False)),
        )


def load_settings(
    state_dir: Path = DEFAULT_STATE_DIR,
    *,
    fallback_download_dir: Path | None = None,
) -> AppSettings:
    cfg_path = state_dir / "settings.json"
    default_dl = (fallback_download_dir or (Path.home() / "Downloads")).resolve()
    if cfg_path.exists():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                loaded = AppSettings.from_dict(raw)
                if fallback_download_dir is not None and "default_download_dir" not in raw:
                    loaded.default_download_dir = str(default_dl)
                return loaded
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            pass
    return AppSettings(default_download_dir=str(default_dl))


def save_settings(settings: AppSettings, state_dir: Path = DEFAULT_STATE_DIR) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = state_dir / "settings.json"
    save_meta_atomic(cfg_path, settings.to_dict())
    return cfg_path


def record_recent_folder(settings: AppSettings, folder: str | Path, *, limit: int = 10) -> AppSettings:
    resolved = str(Path(folder).expanduser().resolve())
    norm_new = resolved.lower() if sys.platform == "win32" else resolved
    kept = [
        p
        for p in settings.recent_folders
        if (p.lower() if sys.platform == "win32" else p) != norm_new
    ]
    settings.recent_folders = [resolved, *kept][: max(1, limit)]
    return settings


def pick_category_subfolder(base_dir: Path, filename: str, settings: AppSettings) -> Path:
    if not settings.auto_category_folders:
        return base_dir
    ext = Path(filename).suffix.lower()
    if not ext:
        return base_dir
    for cat, exts in DEFAULT_CATEGORY_FOLDERS.items():
        if ext in exts:
            sub = (base_dir / cat).resolve()
            sub.mkdir(parents=True, exist_ok=True)
            return sub
    return base_dir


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
