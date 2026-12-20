from __future__ import annotations

import re
from urllib.parse import urlparse

from PIL import Image, ImageDraw

from .app import SpeedForgeDesktopApp

_CLIPBOARD_EXT_RE = re.compile(
    r"\.(?:zip|7z|rar|tar|gz|xz|bz2|iso|img|exe|msi|bin|dat|apk|dmg|mkv|mp4|avi|mov|mp3|flac)(?:$|[?#])",
    re.IGNORECASE,
)


def create_tray_icon_image(size: int = 64) -> Image.Image:
    """Create an anti-aliased Obsidian + Warm Parchment SpeedForge icon image."""
    scale = 4
    s = max(16, int(size) * scale)
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = max(4, s // 16)
    radius = max(12, round(s * 0.22))
    border_w = max(2, s // 48)
    draw.rounded_rectangle(
        [pad, pad, s - pad, s - pad],
        radius=radius,
        fill=(15, 14, 13, 255),        # Obsidian #0F0E0D
        outline=(74, 68, 62, 255),     # Subtle warm charcoal edge
        width=border_w,
    )

    # Twin network stream bars converging into one download arrowhead
    bar_w = max(6, round(s * 0.13))
    left_cx = round(s * 0.34)
    right_cx = round(s * 0.66)
    top_y = round(s * 0.22)
    bar_bot_y = round(s * 0.56)

    draw.rounded_rectangle(
        [left_cx - bar_w // 2, top_y, left_cx + bar_w // 2, bar_bot_y],
        radius=max(3, bar_w // 4),
        fill=(244, 239, 234, 255),     # Warm parchment #F4EFEA (Stream A)
    )
    draw.rounded_rectangle(
        [right_cx - bar_w // 2, top_y, right_cx + bar_w // 2, bar_bot_y],
        radius=max(3, bar_w // 4),
        fill=(214, 205, 195, 255),     # Warm sand #D6CDC3 (Stream B)
    )

    arrow_top_y = round(s * 0.52)
    tip_y = round(s * 0.80)
    wing_pad = max(6, round(s * 0.12))
    draw.polygon(
        [
            (left_cx - wing_pad, arrow_top_y),
            (right_cx + wing_pad, arrow_top_y),
            (s // 2, tip_y),
        ],
        fill=(255, 255, 255, 255),     # Pure white #FFFFFF arrow
    )
    resample = getattr(Image, "Resampling", Image).LANCZOS
    return img.resize((size, size), resample)


def is_downloadable_clipboard_url(text: str) -> bool:
    stripped = text.strip()
    if len(stripped) > 2048 or "\n" in stripped or " " in stripped:
        return False
    parsed = urlparse(stripped)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return False
    return bool(_CLIPBOARD_EXT_RE.search(parsed.path))


class SpeedForgeTrayApp(SpeedForgeDesktopApp):
    """Windows System Tray + Native Desktop GUI controller sharing DownloadQueueServer."""

    pass
