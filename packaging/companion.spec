# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = Path(SPECPATH).resolve().parent

datas = [
    (str(ROOT / "speedforge_bridge" / "web_ui" / "index.html"), "speedforge_bridge/web_ui"),
    (str(ROOT / "PRIVACY.md"), "."),
]
binaries = []
hiddenimports = [
    *collect_submodules("speedforge_core"),
    *collect_submodules("speedforge_bridge"),
    "httpx",
    "h2",
    "yt_dlp",
    "winreg",
]

for pkg in ("curl_cffi", "certifi", "cryptography"):
    try:
        pkg_datas, pkg_bins, pkg_hidden = collect_all(pkg)
        datas.extend(pkg_datas)
        binaries.extend(pkg_bins)
        hiddenimports.extend(pkg_hidden)
    except Exception:
        pass

optional_ffmpeg = ROOT / "packaging" / "bin" / "ffmpeg.exe"
if optional_ffmpeg.exists():
    binaries.append((str(optional_ffmpeg), "."))

icon_file = ROOT / "packaging" / "speedforge.ico"
icon_arg = str(icon_file) if icon_file.exists() else None

a = Analysis(
    [str(ROOT / "speedforge_companion.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "libtorrent",
        "tkinter",
        "_tkinter",
        "pystray",
        "PIL",
        "Pillow",
        "rich",
        "pygments",
        "speedforge_desktop",
        "speedforge_cli",
        "dual_dl_core",
    ],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="SpeedForgeCompanion",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    icon=icon_arg,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="SpeedForgeCompanion",
)
