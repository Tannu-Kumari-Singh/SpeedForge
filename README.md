# SpeedForge

**Combine your Wi-Fi and 5G/4G USB Tethering bandwidth natively on Windows — no VPN subscriptions, no third-party proxy apps, zero monthly data caps.**

SpeedForge bonds active Windows network adapters directly at the TCP socket layer using Win32 `IP_UNICAST_IF` / `IPV6_UNICAST_IF` socket pinning and per-adapter DNS resolution. Each interface downloads byte ranges from a shared work-stealing queue in parallel, automatically scaling concurrency and shifting remaining chunks to whichever link stays fastest.

---

## Key Features

- **Native Multi-Adapter Bonding**: Simultaneously binds workers to Wi-Fi, Ethernet, and USB RNDIS/tethering adapters (IPv4 + optional `--ipv6` for IPv6-only cellular carriers).
- **Per-Adapter DNS & CDN Affinity**: Queries each adapter's own DNS server so broadband hits broadband CDN nodes and cellular hits mobile CDN nodes.
- **Work-Stealing & BDP Auto-Scaling**: Dynamically ramps workers per interface up to `--max-workers`, backs off on `429`/`503`, and splits slow tail chunks across faster links.
- **Mid-Download Fail-Safe & NTFS Sparse Pre-Allocation**:
  - `FSCTL_SET_SPARSE` instant pre-allocation on Windows NTFS without blocking on multi-gigabyte zero-fills.
  - Persistent atomic `.part.meta.json` resume state, offline watchdog, and presigned-URL expiry refresh on `403`/`410`.
- **Multiple Transport Backends**: `aiohttp` (HTTP/1.1), `httpx` + `h2` (HTTP/2), and `curl_cffi` (browser TLS impersonation).
- **Desktop System Tray & Local Web Dashboard (`--tray` / `--server`)**: Dark SPA dashboard (`http://127.0.0.1:9742`) with live throughput sparkline, per-adapter stats, pause/resume/cancel controls, clipboard monitor, and always-on-top floating drop widget.
- **Zero-Config Chrome & Edge Extension**: Intercepts browser downloads with cookies/referer/User-Agent and auto-pairs with the local daemon via Chrome/Edge Native Messaging (`com.dualdl.host`).
- **Media, Streams & Torrents**:
  - Multi-interface HLS (`.m3u8`) and DASH (`.mpd`) segment downloader with `ffmpeg` muxing.
  - Media page URL extraction via `yt-dlp` (`--extract-media`).
  - Optional multi-interface BitTorrent / `magnet:?` engine (`--torrent`, requires `libtorrent`).
- **Post-Download Actions**: Auto-extract archives (`--extract`), Windows notifications (`--notify`), and sleep/shutdown (`--power-action`), plus SHA-256 verified update checks (`--check-update`).

---

## Quick Start (Windows)

### Option A: Windows Installer / Portable Build
Download `SpeedForge-Setup-1.0.0-win64.exe` or `SpeedForge-Portable-1.0.0-win64.zip` from [GitHub Releases](https://github.com/nycure/SpeedForge/releases).

Start the System Tray app + Web Dashboard:
```powershell
SpeedForge.exe --tray --open-browser
```

### Option B: Run from Python Source
Requires **Python 3.11+**:
```powershell
git clone https://github.com/nycure/SpeedForge.git
cd SpeedForge
pip install -r requirements.txt
```

List active adapters detected on your PC:
```powershell
python dual_dl.py --list-interfaces
```

Run a multi-interface CLI download:
```powershell
python dual_dl.py https://fsn1-speed.hetzner.com/1GB.bin
```

---

## Browser Extension Setup (Chrome / Edge / Brave)

1. Open `chrome://extensions` (or `edge://extensions`), enable **Developer mode**, click **Load unpacked**, and select the `extension/` folder.
2. Copy the shown Extension ID, then register Native Messaging so the extension auto-starts SpeedForge with zero manual token copy-pasting:
   ```powershell
   python dual_dl.py --install-native-host --extension-id YOUR_EXTENSION_ID
   ```
   *(If using the Windows Installer, Native Messaging is registered automatically; click the extension popup's **Reconnect** button if needed.)*

See [PRIVACY.md](PRIVACY.md) for extension data-handling details.

---

## Common CLI Examples

```powershell
# Launch Windows System Tray + Web UI dashboard
python dual_dl.py --tray --open-browser

# Tune initial workers per interface & use HTTP/2 or Chrome TLS backend
python dual_dl.py https://example.com/large.iso --iface-workers "Ethernet 2=8" "Wi-Fi=4" --backend curl_cffi

# Bond across multiple mirror URLs simultaneously
python dual_dl.py https://mirror1.example.com/file.zip --mirror https://mirror2.example.com/file.zip

# Download & auto-extract an archive, then notify Windows
python dual_dl.py https://example.com/bundle.zip --extract --notify

# Resolve a video page via yt-dlp and download chunks across all adapters
python dual_dl.py "https://example.com/watch?v=..." --extract-media --quality 1080p

# Include IPv6-only cellular adapters
python dual_dl.py --list-interfaces --ipv6

# Batch download from a text file (2 concurrent jobs)
python dual_dl.py --input-file urls.txt --max-jobs 2

# Check GitHub Releases for updates
python dual_dl.py --check-update
```

---

## Building the Windows Executable & Installer Yourself

Requires PyInstaller (and optionally Inno Setup 6 for the `.exe` installer):
```powershell
pip install pyinstaller
.\packaging\build_windows.ps1
```
Output artifacts (`SpeedForge.exe`, Portable ZIP, Extension ZIP, optional Setup EXE, and `SHA256SUMS.txt`) are placed in `dist/`.

---

## Development & Testing

```powershell
pip install pytest pytest-asyncio
python -m pytest -v
```

---

## Architecture

- `dual_dl.py` — Compatibility CLI/GUI entrypoint
- `dual_dl_core/interfaces.py` — Adapter enumeration, Win32 `iphlpapi` DNS & interface index resolution, socket pinning (`IP_UNICAST_IF` / `IPV6_UNICAST_IF`)
- `dual_dl_core/engine.py` — Multi-interface work-stealing downloader, presigned URL refresh, offline watchdog, hot-plug loop
- `dual_dl_core/scheduler.py` — Adaptive chunk sizing, BDP worker scaling, tail-splitting
- `dual_dl_core/storage.py` — NTFS `FSCTL_SET_SPARSE` pre-allocation, `RangeTracker`, atomic metadata persistence
- `dual_dl_core/backends.py` — `aiohttp`, `httpx` (HTTP/2), and `curl_cffi` transport abstraction
- `dual_dl_core/queue_daemon.py` — Authenticated localhost HTTP/SSE daemon + batch runner
- `dual_dl_core/native_host.py` — Chrome/Edge stdio Native Messaging host + HKCU registry management
- `dual_dl_core/tray.py` — Windows System Tray UI, clipboard watcher, `tkinter` floating drop target
- `dual_dl_core/web_ui/index.html` — Single-page localhost dashboard served at `/`
- `dual_dl_core/extractors.py` & `dual_dl_core/torrents.py` — Optional `yt-dlp` & `libtorrent` integrations
- `dual_dl_core/updater.py` — GitHub Releases version check & SHA-256 verification
- `extension/` — Chromium Manifest V3 extension

---

## License

MIT License — see [LICENSE](LICENSE).
