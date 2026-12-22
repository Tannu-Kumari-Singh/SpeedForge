from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from typing import Any

from .models import DownloadError, InterfaceInfo
from .settings import DEFAULT_STATE_DIR
from .storage import save_meta_atomic

_BYTE_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kKmMgGtTpP]?[iI]?[bB]?)\s*$")
_UNIT_MULT = {
    "": 1,
    "b": 1,
    "k": 1000,
    "kb": 1000,
    "ki": 1024,
    "kib": 1024,
    "m": 1_000_000,
    "mb": 1_000_000,
    "mi": 1024**2,
    "mib": 1024**2,
    "g": 1_000_000_000,
    "gb": 1_000_000_000,
    "gi": 1024**3,
    "gib": 1024**3,
    "t": 1_000_000_000_000,
    "tb": 1_000_000_000_000,
    "ti": 1024**4,
    "tib": 1024**4,
}


def parse_byte_size(raw: str) -> int:
    """Parse human-readable byte budgets like '2GB', '500MB', '1.5GiB', or raw bytes."""
    m = _BYTE_SIZE_RE.match(str(raw or ""))
    if not m:
        raise DownloadError(f"Invalid byte size {raw!r}; expected e.g. '2GB', '500MB', or '1.5GiB'")
    value = float(m.group(1))
    unit = m.group(2).lower()
    if unit not in _UNIT_MULT:
        raise DownloadError(f"Unsupported size unit in {raw!r}")
    total = int(round(value * _UNIT_MULT[unit]))
    if total <= 0:
        raise DownloadError(f"Byte cap must be > 0, got {raw!r}")
    return total


def parse_iface_caps(specs: list[str] | None) -> dict[str, int]:
    """Parse repeatable --iface-cap entries like ['Ethernet 2=2GB', 'Wi-Fi=500MB']."""
    mapping: dict[str, int] = {}
    for spec in specs or []:
        if "=" not in spec:
            raise DownloadError(
                f"Invalid --iface-cap {spec!r}; expected 'InterfaceName=Size' (e.g. 'Ethernet 2=2GB')"
            )
        name, raw_size = spec.rsplit("=", 1)
        clean_name = name.strip()
        if not clean_name:
            raise DownloadError(f"Missing interface name in --iface-cap {spec!r}")
        mapping[clean_name] = parse_byte_size(raw_size)
    return mapping


def _match_iface_key(iface: InterfaceInfo, mapping: dict[str, int] | None) -> int | None:
    if not mapping:
        return None
    ip_low = iface.ip.lower()
    name_low = iface.name.lower()
    # Exact IP or exact name pass before substring fallback
    for key, val in mapping.items():
        kl = key.lower()
        if kl == ip_low or kl == name_low:
            return int(val)
    for key, val in mapping.items():
        if key.lower() in name_low:
            return int(val)
    return None


def resolve_iface_byte_cap(
    iface: InterfaceInfo,
    iface_caps_map: dict[str, int] | None,
) -> int | None:
    val = _match_iface_key(iface, iface_caps_map)
    return max(1, val) if val is not None else None


def _effective_state_dir(state_dir: Path | None = None) -> Path:
    if state_dir is not None:
        return state_dir
    env_dir = os.environ.get("SPEEDFORGE_STATE_DIR", "").strip()
    return Path(env_dir) if env_dir else DEFAULT_STATE_DIR


def _stats_path(state_dir: Path | None = None) -> Path:
    return _effective_state_dir(state_dir) / "adapter_stats.json"


def load_adapter_stats(state_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    path = _stats_path(state_dir)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return {}


def record_adapter_stats(
    observations: dict[str, dict[str, float]],
    *,
    state_dir: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Update rolling EMA throughput and TTFB stats for adapters."""
    target_dir = _effective_state_dir(state_dir)
    if not observations:
        return load_adapter_stats(target_dir)
    stats = load_adapter_stats(target_dir)
    now_iso = datetime.now(timezone.utc).isoformat()
    for name, obs in observations.items():
        bps = float(obs.get("avg_bps", 0.0) or 0.0)
        ttfb = float(obs.get("avg_ttfb_sec", 0.0) or 0.0)
        if bps <= 0.0 and ttfb <= 0.0:
            continue
        prev = stats.get(name) if isinstance(stats.get(name), dict) else {}
        prev_bps = float(prev.get("avg_bps", 0.0) or 0.0)
        prev_ttfb = float(prev.get("avg_ttfb_sec", 0.0) or 0.0)
        samples = int(prev.get("samples", 0) or 0) + 1
        new_bps = prev_bps
        if bps > 0.0:
            new_bps = bps if prev_bps <= 0.0 else (0.65 * prev_bps + 0.35 * bps)
        new_ttfb = prev_ttfb
        if ttfb > 0.0:
            new_ttfb = ttfb if prev_ttfb <= 0.0 else (0.65 * prev_ttfb + 0.35 * ttfb)
        stats[name] = {
            "avg_bps": round(new_bps, 1),
            "avg_ttfb_sec": round(new_ttfb, 4),
            "samples": samples,
            "updated_at": now_iso,
        }
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        save_meta_atomic(_stats_path(target_dir), stats)
    except OSError:
        pass
    return stats


def compute_weighted_workers(
    ifaces: list[InterfaceInfo],
    default_workers: int,
    max_workers: int,
    stats: dict[str, dict[str, Any]] | None = None,
    explicit_map: dict[str, int] | None = None,
) -> dict[str, int]:
    """Allocate initial workers proportionally to remembered avg_bps or link speed_mbps."""
    base = max(1, int(default_workers))
    cap = max(base, int(max_workers))
    result: dict[str, int] = {}
    stats_map = stats or {}

    def _explicit(iface: InterfaceInfo) -> int | None:
        val = _match_iface_key(iface, explicit_map)
        return max(1, val) if val is not None else None

    if len(ifaces) < 2:
        for iface in ifaces:
            result[iface.ip] = _explicit(iface) or base
        return result

    weights: list[float] = []
    has_signal = False
    for iface in ifaces:
        entry = stats_map.get(iface.name) if isinstance(stats_map.get(iface.name), dict) else {}
        hist_bps = float(entry.get("avg_bps", 0.0) or 0.0)
        if hist_bps > 0.0:
            weights.append(hist_bps)
            has_signal = True
        elif iface.speed_mbps > 0:
            weights.append(float(iface.speed_mbps) * 125_000.0)
            has_signal = True
        else:
            weights.append(0.0)

    if not has_signal:
        for iface in ifaces:
            result[iface.ip] = _explicit(iface) or base
        return result

    positive = [w for w in weights if w > 0.0]
    fallback_w = (sum(positive) / len(positive)) if positive else 1.0
    norm_weights = [w if w > 0.0 else fallback_w for w in weights]
    total_w = sum(norm_weights)
    budget = base * len(ifaces)

    for iface, w in zip(ifaces, norm_weights):
        exp = _explicit(iface)
        if exp is not None:
            result[iface.ip] = exp
            continue
        raw = int(round((w / total_w) * budget))
        result[iface.ip] = max(1, min(cap, raw))
    return result
