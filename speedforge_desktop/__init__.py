from .app import SpeedForgeDesktopApp
from .dialogs import (
    NewDownloadDialog,
    SettingsDialog,
    apply_dark_titlebar,
    browse_folder_dialog,
    derive_default_filename,
    enable_windows_dpi_awareness,
    format_bytes,
    format_speed,
)
from .tray import SpeedForgeTrayApp, create_tray_icon_image, is_downloadable_clipboard_url

__all__ = [
    "NewDownloadDialog",
    "SettingsDialog",
    "SpeedForgeDesktopApp",
    "SpeedForgeTrayApp",
    "apply_dark_titlebar",
    "browse_folder_dialog",
    "create_tray_icon_image",
    "derive_default_filename",
    "enable_windows_dpi_awareness",
    "format_bytes",
    "format_speed",
    "is_downloadable_clipboard_url",
]
