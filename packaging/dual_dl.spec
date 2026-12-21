# -*- mode: python ; coding: utf-8 -*-
import importlib.util
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = Path(SPECPATH).resolve().parent

datas = [
    (str(ROOT / "speedforge_bridge" / "web_ui" / "index.html"), "speedforge_bridge/web_ui"),
    (str(ROOT / "extension"), "extension"),
    (str(ROOT / "PRIVACY.md"), "."),
]
binaries = []
hiddenimports = [
    *collect_submodules("speedforge_core"),
    *collect_submodules("speedforge_bridge"),
    *collect_submodules("speedforge_cli"),
    *collect_submodules("speedforge_desktop"),
    *collect_submodules("dual_dl_core"),
    "pystray._win32",
    "PIL._tkinter_finder",
    "webview",
    "webview.platforms.edgechromium",
    "webview.platforms.winforms",
    "pythonnet",
    "clr_loader",
    "httpx",
    "h2",
    "yt_dlp",
    "tkinter",
    "winreg",
]

spec_excludes = [] if importlib.util.find_spec("libtorrent") is not None else ["libtorrent"]
bundle_pkgs = ["curl_cffi", "certifi", "cryptography", "webview", "pythonnet", "clr_loader"]
if not spec_excludes:
    bundle_pkgs.append("libtorrent")
    hiddenimports.append("libtorrent")

for pkg in bundle_pkgs:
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
    [str(ROOT / "dual_dl.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=spec_excludes,
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="SpeedForge",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    icon=icon_arg,
)

gui_a = Analysis(
    [str(ROOT / "speedforge_gui.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=spec_excludes,
    noarchive=False,
)
gui_pyz = PYZ(gui_a.pure)

gui_exe = EXE(
    gui_pyz,
    gui_a.scripts,
    [],
    exclude_binaries=True,
    name="SpeedForgeGUI",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=icon_arg,
)

coll = COLLECT(
    exe,
    gui_exe,
    a.binaries,
    a.datas,
    gui_a.binaries,
    gui_a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="SpeedForge",
)
