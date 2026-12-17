from __future__ import annotations

from pathlib import Path
import re
from urllib.parse import urlparse

from PIL import Image, ImageDraw

from .desktop_ui import SpeedForgeDesktopApp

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


class SpeedForgeTrayApp(SpeedForgeDesktopApp):
    """Windows System Tray + Native Desktop GUI controller sharing DownloadQueueServer."""

    pass
