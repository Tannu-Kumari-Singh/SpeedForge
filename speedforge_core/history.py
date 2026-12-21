from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from .settings import DEFAULT_STATE_DIR
from .storage import save_meta_atomic

MAX_HISTORY_ENTRIES = 500


def _history_path(state_dir: Path = DEFAULT_STATE_DIR) -> Path:
    return state_dir / "history.json"


def load_history(state_dir: Path = DEFAULT_STATE_DIR) -> list[dict[str, Any]]:
    path = _history_path(state_dir)
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, list) else []
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return []


def clear_history(state_dir: Path = DEFAULT_STATE_DIR) -> None:
    path = _history_path(state_dir)
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def estimate_time_saved_sec(
    total_bytes: int,
    elapsed_sec: float,
    interfaces: dict[str, dict[str, Any]] | None,
) -> float:
    """Estimate seconds saved vs running solely on the fastest contributing adapter."""
    if total_bytes <= 0 or elapsed_sec <= 0.0 or not interfaces:
        return 0.0
    contributing = [
        (name, info)
        for name, info in interfaces.items()
        if isinstance(info, dict) and float(info.get("bytes", 0) or 0) > 0
    ]
    if len(contributing) < 2:
        return 0.0
    # Infer each adapter's average bps from its bytes over the shared elapsed window
    # (more reliable than final instant bps which drops to 0.0 upon completion).
    fastest_bps = max(float(info.get("bytes", 0) or 0) / elapsed_sec for _, info in contributing)
    if fastest_bps <= 0.0:
        return 0.0
    single_link_sec = total_bytes / fastest_bps
    return max(0.0, single_link_sec - elapsed_sec)


def record_history_entry(
    *,
    filename: str,
    url: str,
    total_bytes: int,
    elapsed_sec: float,
    interfaces: dict[str, dict[str, Any]] | None = None,
    state_dir: Path = DEFAULT_STATE_DIR,
) -> dict[str, Any]:
    """Append a completed download entry to history.json and return it."""
    clean_bytes = max(0, int(total_bytes))
    clean_elapsed = max(0.001, float(elapsed_sec))
    avg_bps = clean_bytes / clean_elapsed
    iface_clean: dict[str, dict[str, Any]] = {}
    for name, info in (interfaces or {}).items():
        if not isinstance(info, dict):
            continue
        b = max(0, int(info.get("bytes", 0) or 0))
        share = (b / clean_bytes * 100.0) if clean_bytes > 0 else 0.0
        iface_clean[str(name)] = {
            "bytes": b,
            "share_pct": round(share, 1),
            "avg_bps": round(b / clean_elapsed, 1),
        }
    saved = estimate_time_saved_sec(clean_bytes, clean_elapsed, iface_clean)
    entry: dict[str, Any] = {
        "filename": str(filename or url),
        "url": str(url or ""),
        "total_bytes": clean_bytes,
        "elapsed_sec": round(clean_elapsed, 2),
        "avg_bps": round(avg_bps, 1),
        "time_saved_sec": round(saved, 2),
        "interfaces": iface_clean,
        "completed_at": datetime.now(timezone.utc).isoformat(),
    }
    entries = load_history(state_dir)
    entries.insert(0, entry)
    entries = entries[:MAX_HISTORY_ENTRIES]
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        save_meta_atomic(_history_path(state_dir), entries)
    except OSError:
        pass
    return entry


def summarize_history(entries: list[dict[str, Any]]) -> dict[str, Any]:
    total_jobs = len(entries)
    total_bytes = sum(max(0, int(e.get("total_bytes", 0) or 0)) for e in entries)
    total_elapsed = sum(max(0.0, float(e.get("elapsed_sec", 0.0) or 0.0)) for e in entries)
    total_saved = sum(max(0.0, float(e.get("time_saved_sec", 0.0) or 0.0)) for e in entries)
    avg_bps = (total_bytes / total_elapsed) if total_elapsed > 0.0 else 0.0
    adapter_totals: dict[str, int] = {}
    for e in entries:
        for name, info in (e.get("interfaces") or {}).items():
            if isinstance(info, dict):
                adapter_totals[name] = adapter_totals.get(name, 0) + max(0, int(info.get("bytes", 0) or 0))
    return {
        "total_jobs": total_jobs,
        "total_bytes": total_bytes,
        "total_elapsed_sec": round(total_elapsed, 2),
        "total_time_saved_sec": round(total_saved, 2),
        "avg_speed_bps": round(avg_bps, 1),
        "adapter_totals": adapter_totals,
    }
