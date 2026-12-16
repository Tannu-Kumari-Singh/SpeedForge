from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import zipfile

from .models import DownloadError


def _is_within_directory(base: Path, target: Path) -> bool:
    try:
        target.resolve().relative_to(base.resolve())
        return True
    except ValueError:
        return False


def is_supported_archive(path: Path) -> bool:
    name = path.name.lower()
    return name.endswith((".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz"))


def safe_extract_archive(archive_path: Path, dest_dir: Path | None = None) -> Path:
    """Safely extract .zip or .tar.* archives while blocking Zip-Slip path traversal."""
    if not archive_path.exists():
        raise DownloadError(f"Archive not found: {archive_path}")
    target_dir = dest_dir if dest_dir is not None else archive_path.parent / archive_path.stem
    target_dir.mkdir(parents=True, exist_ok=True)
    resolved_root = target_dir.resolve()
    name = archive_path.name.lower()

    if name.endswith(".zip"):
        with zipfile.ZipFile(archive_path, "r") as zf:
            for member in zf.infolist():
                member_path = (resolved_root / member.filename).resolve()
                if not _is_within_directory(resolved_root, member_path):
                    raise DownloadError(
                        f"Blocked unsafe archive member path (Zip-Slip): {member.filename}"
                    )
            zf.extractall(resolved_root)
        return target_dir

    if any(name.endswith(ext) for ext in (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")):
        with tarfile.open(archive_path, "r:*") as tf:
            for member in tf.getmembers():
                member_path = (resolved_root / member.name).resolve()
                if not _is_within_directory(resolved_root, member_path):
                    raise DownloadError(
                        f"Blocked unsafe tar member path (traversal): {member.name}"
                    )
                if member.issym() or member.islnk():
                    link_target = (member_path.parent / member.linkname).resolve()
                    if not _is_within_directory(resolved_root, link_target):
                        raise DownloadError(
                            f"Blocked unsafe tar symlink target: {member.name} -> {member.linkname}"
                        )
            tf.extractall(resolved_root)
        return target_dir

    raise DownloadError(f"Unsupported archive format: {archive_path.name}")


def send_windows_notification(title: str, message: str) -> bool:
    """Best-effort native Windows desktop notification without external dependencies."""
    if sys.platform != "win32":
        return False
    safe_title = title.replace("'", "''")
    safe_msg = message.replace("'", "''")
    ps_script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$n = New-Object System.Windows.Forms.NotifyIcon; "
        "$n.Icon = [System.Drawing.SystemIcons]::Information; "
        "$n.BalloonTipTitle = '" + safe_title + "'; "
        "$n.BalloonTipText = '" + safe_msg + "'; "
        "$n.Visible = $true; "
        "$n.ShowBalloonTip(5000); "
        "Start-Sleep -Milliseconds 300; "
        "$n.Dispose()"
    )
    try:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except OSError:
        return False


def execute_power_action(
    action: str | None,
    *,
    delay_sec: int = 60,
    dry_run: bool = False,
) -> list[str] | None:
    """Execute or simulate Windows sleep / shutdown after download completion."""
    if not action or action == "none":
        return None
    act = action.lower()
    if act == "sleep":
        cmd = ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"]
    elif act == "shutdown":
        cmd = ["shutdown", "/s", "/t", str(max(0, delay_sec))]
    else:
        raise DownloadError(f"Unsupported power action {action!r}; expected 'sleep' or 'shutdown'")

    if dry_run:
        return cmd

    if sys.platform == "win32":
        subprocess.run(cmd, check=False)
    return cmd


def run_post_actions(
    final_path: Path,
    *,
    extract: bool = False,
    extract_dir: Path | None = None,
    notify: bool = False,
    power_action: str | None = None,
    dry_run_power: bool = False,
) -> dict[str, object]:
    """Run archive extraction, toast notification, and power actions safely."""
    summary: dict[str, object] = {}
    if extract and is_supported_archive(final_path):
        out_dir = safe_extract_archive(final_path, dest_dir=extract_dir)
        summary["extracted_to"] = out_dir
    if notify:
        summary["notified"] = send_windows_notification(
            "dual_dl Download Complete", f"Saved: {final_path.name}"
        )
    if power_action and power_action != "none":
        summary["power_cmd"] = execute_power_action(power_action, dry_run=dry_run_power)
    return summary
