from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import re

from .models import DownloadError

_WINDOW_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")


@dataclass(frozen=True)
class TimeWindow:
    """Daily 24-hour scheduling window supporting overnight wrap-around."""

    start_minutes: int
    end_minutes: int
    raw: str

    @property
    def overnight(self) -> bool:
        return self.start_minutes > self.end_minutes

    def contains(self, now: datetime | None = None) -> bool:
        dt = now or datetime.now()
        cur = dt.hour * 60 + dt.minute
        if self.start_minutes < self.end_minutes:
            return self.start_minutes <= cur < self.end_minutes
        return cur >= self.start_minutes or cur < self.end_minutes

    def seconds_until_change(self, now: datetime | None = None) -> float:
        dt = now or datetime.now()
        cur_sec = dt.hour * 3600 + dt.minute * 60 + dt.second
        start_sec = self.start_minutes * 60
        end_sec = self.end_minutes * 60
        target_sec = end_sec if self.contains(dt) else start_sec
        delta = (target_sec - cur_sec) % 86400
        return float(delta if delta > 0 else 86400)


def parse_time_window(spec: str) -> TimeWindow:
    """Parse a 'HH:MM-HH:MM' 24-hour schedule window specification."""
    m = _WINDOW_RE.match(spec or "")
    if not m:
        raise DownloadError(f"Invalid schedule window {spec!r}; expected 'HH:MM-HH:MM' (e.g. '01:00-07:00')")
    sh, sm, eh, em = (int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)))
    if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
        raise DownloadError(f"Out-of-range time in schedule window {spec!r}")
    start_min = sh * 60 + sm
    end_min = eh * 60 + em
    if start_min == end_min:
        raise DownloadError("Schedule start and end times cannot be identical")
    normalized = f"{sh:02d}:{sm:02d}-{eh:02d}:{em:02d}"
    return TimeWindow(start_minutes=start_min, end_minutes=end_min, raw=normalized)


def is_within_schedule(spec: str, now: datetime | None = None) -> bool:
    return parse_time_window(spec).contains(now=now)


def seconds_until_window_change(spec: str, now: datetime | None = None) -> float:
    return parse_time_window(spec).seconds_until_change(now=now)


def format_next_transition(spec: str, now: datetime | None = None) -> str:
    dt = now or datetime.now()
    sec = int(seconds_until_window_change(spec, dt))
    nxt = dt + timedelta(seconds=sec)
    return nxt.strftime("%H:%M")
