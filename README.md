# SpeedForge

**Combine your Wi-Fi and 5G/4G USB Tethering bandwidth natively on Windows — no VPN subscriptions, no external proxies, zero monthly data caps.**

[![Microsoft Edge Add-on](https://img.shields.io/badge/Microsoft%20Edge-Extension%20Live-0078D7?logo=microsoftedge&logoColor=white)](https://microsoftedge.microsoft.com/addons/detail/kleflgkjpejdnlpfolgieaendghjpncf)
[![PyPI](https://img.shields.io/pypi/v/speedforge?label=PyPI&color=3776ab)](https://pypi.org/project/speedforge/)
[![GitHub Releases](https://img.shields.io/github/v/release/nycure/SpeedForge?label=Download&color=22c55e)](https://github.com/nycure/SpeedForge/releases)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011-0ea5e9)](#quick-start)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776ab)](#run-from-python-source)
[![License: MIT](https://img.shields.io/badge/License-MIT-slate)](LICENSE)

Windows normally routes all traffic over a single adapter even when both Wi-Fi and Phone USB Tethering are connected. **SpeedForge** bypasses that bottleneck by bonding multiple network interfaces directly at the TCP/UDP socket layer (`IP_UNICAST_IF` / `IPV6_UNICAST_IF`), letting one download pull byte ranges across both connections simultaneously.

---

## How It Works

```mermaid
flowchart LR
    Src["Browser Extension / Desktop GUI / CLI"] --> Core["SpeedForge Core Engine"]
    Core --> Queue["Shared Work-Stealing Byte-Range Queue"]
    Queue -->|"DNS + Socket Pinning"| Wifi["Wi-Fi Adapter (e.g. 150 Mbps)"]
    Queue -->|"DNS + Socket Pinning"| Cell["Phone 5G USB Tethering (e.g. 350 Mbps)"]
    Wifi -->|"Offset Writes"| Disk["NTFS Sparse .part File"]
    Cell -->|"Offset Writes"| Disk
```

1. **Connect both links** (e.g. home/office Wi-Fi + smartphone connected over USB Tethering).
2. **Preflight verification**: Probes file size, `ETag`, and `Accept-Ranges: bytes` per interface to filter captive portals or mismatched mirrors.
3. **Socket & DNS pinning**: Each adapter queries its own DNS server (`iphlpapi`) for nearest-edge CDN affinity and binds outgoing sockets directly to that interface.
4. **Work-stealing & BDP auto-scaling**: Workers pull byte chunks from a shared queue—faster adapters naturally take more chunks, BDP auto-scaling ramps concurrency per link, and stalled tail chunks get split across healthy links.

---

## Features

| Area | Capabilities |
| :--- | :--- |
| **Multi-Interface Bonding** | Simultaneous IPv4 + optional `--ipv6` bonding across Wi-Fi, Ethernet, and USB RNDIS/tethering adapters, speed-weighted initial workers with remembered adapter stats, metered byte caps (`--iface-cap`), and multi-mirror bonding (`--mirror`) |
| **Resilience & Disk Speed** | NTFS `FSCTL_SET_SPARSE` instant pre-allocation, crash-safe atomic `.part.meta.json` resume, RTT/TTFT-adaptive stall rescue, mid-download backend failover (`aiohttp` → `curl_cffi` / `h2`), offline watchdog, and presigned-URL expiry refresh (`403`/`410`) |
| **HTTP Transports & Routing** | `aiohttp` (HTTP/1.1), `httpx` + `h2` (HTTP/2 with per-interface DNS pinning), and `curl_cffi` (browser TLS impersonation), plus opt-in DNS-over-HTTPS fallback (`--doh`) and `--proxy` support |
| **Desktop App & Tray** | Native Windows **Warm Editorial** WebView2 UI (`SpeedForgeGUI.exe` / `--tray`, Tkinter fallback) with Save-As confirmation, scaled live throughput graph, ETA, per-adapter icons, Bonding Benchmark modal, History & "Time Saved" analytics, bulk URL / `.txt` drag-and-drop, folder memory, clipboard link watcher, and start-with-Windows toggle in Settings |
| **Browser Extension & Web UI** | Official [Microsoft Edge Add-on](https://microsoftedge.microsoft.com/addons/detail/kleflgkjpejdnlpfolgieaendghjpncf), Chromium MV3, and **Firefox** (`extension/targets/firefox/manifest.json`) with live toolbar speed badge (`alarms`), optional **Media Stream Sniffer**, **Batch Link Grabber**, per-job adapter selection, and localhost SSE dashboard at `http://127.0.0.1:9742` |
| **Streams, Media & Torrents** | Multi-interface HLS (`.m3u8`) and DASH (`.mpd`) downloader with pre-download disk-space check, cross-adapter AES-128 key retry, subtitle track (`.vtt`) downloads, and `ffmpeg` muxing; `yt-dlp` extraction (`--extract-media`); optional BitTorrent / `magnet:?` (`libtorrent`) with `.fastresume` persistence |
| **Benchmarking & Automation** | Built-in Bonding Benchmark (`--benchmark` / UI button), **Night-Mode Scheduler**, Zip-Slip-safe archive extraction (`--extract`), Windows notifications (`--notify`), `--power-action sleep\|shutdown`, SHA-256 verification (`--sha256`), and in-app / CLI GitHub release auto-updater (`--check-update`) |

---

## Quick Start

### 1. Connect Your Networks
Keep your laptop connected to **Wi-Fi** and plug in your phone with **USB Tethering** enabled (use a good USB data cable if your 5G link exceeds ~300 Mbps).

### 2. Choose How You Want to Use SpeedForge

#### Option A: Browser Extension + Lightweight Companion *(Recommended for Browser Users)*
1. Install **SpeedForge — Wi-Fi + 5G Download Combiner** from [Microsoft Edge Add-ons](https://microsoftedge.microsoft.com/addons/detail/kleflgkjpejdnlpfolgieaendghjpncf) *(or unzip `SpeedForge-Extension-Chromium-*.zip` from [GitHub Releases](https://github.com/nycure/SpeedForge/releases) — or build it with `python packaging/build_extensions.py` — and load it unpacked in Chrome/Brave Developer mode)*.
2. On first install, the extension automatically opens a 2-step **Setup Guide** (`setup.html`) to download and install the lightweight **`SpeedForgeCompanion-Setup-win64.exe`** helper (with zero desktop GUI bloat; registers Native Messaging automatically).
3. Once installed, the setup page auto-connects in seconds — no terminal windows or manual Bearer tokens needed.

#### Option B: Standalone Windows Desktop App & CLI *(No Browser Extension Needed)*
Download **`SpeedForge-Setup-*-win64.exe`** (or Portable ZIP) from [GitHub Releases](https://github.com/nycure/SpeedForge/releases):

- Launch **SpeedForge** (`SpeedForgeGUI.exe`) for the standalone Desktop Window + Save-As modal + System Tray, or
- Use `SpeedForge.exe` in PowerShell / Command Prompt for CLI downloads & scripting.

#### Option C: Install via PyPI (`pip`)
```powershell
pip install speedforge
```
Then run `speedforge --list-interfaces` or launch the desktop app with `speedforge-gui`.

*(Both Companion and Full Desktop/CLI can safely coexist on the same Windows PC without breaking Native Messaging.)*

See [PRIVACY.md](PRIVACY.md) for extension permissions and local-only data handling details.

---

## How the Local Bearer Token Works (FAQ)

SpeedForge runs a private HTTP/SSE server on `http://127.0.0.1:9742` so your browser extension and Web Dashboard can queue, pause, and monitor downloads. To block random websites from accessing that local API, SpeedForge automatically creates a 64-character secret **Bearer token** saved locally at:

```text
%USERPROFILE%\.dual_dl\server_token.json
```

**Do I need to enter it manually?**
- **No, under normal use:**
  - With **Native Messaging** installed, your Edge/Chrome extension automatically retrieves the token (`com.dualdl.host`) and even wakes up the daemon if it isn't running.
  - Clicking **Dashboard** in the browser extension (or running `--tray --open-browser`) opens `http://127.0.0.1:9742/#token=...` and authenticates automatically; the Desktop app (`SpeedForgeGUI.exe`) embeds the live dashboard directly inside WebView2.
- **If Edge or the Web Dashboard ever prompts for a token:**
  1. **Easiest fix:** Open `SpeedForgeGUI.exe` → **Settings** → **Install Browser Native Host (Edge/Chrome/Firefox)**, then reopen the extension popup.
  2. **Manual fallback:** Run `SpeedForge.exe --server` (which prints both the dashboard link and token), or copy the `"token"` field from `%USERPROFILE%\.dual_dl\server_token.json`.

---

## Run from Python Source

Requires **Python 3.11+**:

```powershell
git clone https://github.com/nycure/SpeedForge.git
cd SpeedForge
pip install -r requirements.txt
```

Verify active network adapters:

```powershell
python dual_dl.py --list-interfaces
```

Launch Desktop GUI + System Tray:

```powershell
python speedforge_gui.py
```

---

## Common CLI Examples

```powershell
# Basic multi-interface download (auto-detects Wi-Fi + USB Tethering)
python dual_dl.py https://fsn1-speed.hetzner.com/1GB.bin

# Launch Desktop GUI + Tray and open the local Web Dashboard in your browser
python dual_dl.py --tray --open-browser

# Run headless HTTP/SSE queue daemon for browser extension integration
python dual_dl.py --server

# Tune per-interface workers and use Chrome TLS impersonation (curl_cffi)
python dual_dl.py https://example.com/large.iso --iface-workers "Ethernet 2=8" "Wi-Fi=4" --backend curl_cffi

# Cap metered mobile data usage (stop using 5G after 2 GB, let Wi-Fi finish)
python dual_dl.py https://example.com/large.iso --iface-cap "Ethernet 2=2GB" "Wi-Fi=500MB"

# Benchmark each adapter solo vs combined bonding throughput
python dual_dl.py --benchmark
python dual_dl.py --benchmark --benchmark-url https://fsn1-speed.hetzner.com/100MB.bin

# Enable opt-in DNS-over-HTTPS fallback (1.1.1.1) or route via HTTP/SOCKS5 proxy
python dual_dl.py https://example.com/file.bin --doh
python dual_dl.py https://example.com/file.bin --proxy socks5://127.0.0.1:1080

# Bond across multiple mirror URLs simultaneously
python dual_dl.py https://mirror1.example.com/file.zip --mirror https://mirror2.example.com/file.zip

# Download & auto-extract an archive, verify SHA-256, and show Windows toast notification
python dual_dl.py https://example.com/bundle.zip --sha256 <HEX> --extract --notify

# Resolve a video page via yt-dlp and download across all adapters
python dual_dl.py "https://example.com/watch?v=..." --extract-media --quality 1080p

# Include IPv6-only mobile carriers
python dual_dl.py --list-interfaces --ipv6

# Batch download from a file (lines: `<url>` or `<url> | <output_name>`)
python dual_dl.py --input-file urls.txt --max-jobs 2

# Check GitHub Releases for a newer version
python dual_dl.py --check-update
```

> [!NOTE]
> - **HLS/DASH audio+video muxing** automatically merges tracks when `ffmpeg` is available on `PATH` (otherwise saves separate `.video` / `.audio` tracks).
> - **BitTorrent / `magnet:?` bonding** (`--torrent`) is optional and requires installing `libtorrent` separately for your Python version.

---

## Architecture

SpeedForge is structured into four cleanly separated layers so the core downloader has zero UI or terminal dependencies:

```text
speedforge_core/      Headless download engine (zero rich / tkinter / pystray imports)
  ├── interfaces.py    Adapter discovery, Win32 iphlpapi DNS & socket pinning (IP_UNICAST_IF)
  ├── adapter_stats.py Remembered per-adapter speed/TTFB stats, speed-weighted workers, byte caps
  ├── resolver.py      Per-interface UDP DNS resolver, opt-in DoH fallback & CDN IP rotation
  ├── backends.py      aiohttp, httpx (HTTP/2 + DNS pinning), and curl_cffi transport sessions
  ├── probe.py         Preflight Range/ETag checks & multi-mirror verification
  ├── scheduler.py     Adaptive chunk sizing, BDP worker scaling, ETA tail-splitting & cap reservations
  ├── storage.py       NTFS FSCTL_SET_SPARSE pre-allocation, RangeTracker, atomic checkpoints
  ├── engine.py        Work-stealing coordinator & presigned URL refresh
  ├── workers.py       Per-chunk worker loop, TTFT-adaptive stall rescue & backend failover
  ├── single_stream.py Non-Range fallback downloader with EMA speed smoothing
  ├── hotplug.py       Mid-download network adapter hot-plug discovery
  ├── streams.py       Parallel HLS (.m3u8) / DASH (.mpd) downloader, AES-128 key retry & subtitles
  ├── benchmark.py     Solo vs combined adapter bonding benchmark runner
  ├── history.py       Persistent completed-job history & "Time Saved" analytics
  ├── extractors.py    yt-dlp media resolver
  ├── torrents.py      Optional libtorrent session wrapper with .fastresume support
  ├── batch.py         Batch queue parser & multi-job runner
  ├── post_actions.py  Zip-Slip-safe extraction, notifications, sleep/shutdown
  ├── settings.py      Persistent settings & folder validation
  ├── time_schedule.py Night-mode download window scheduler
  ├── progress.py      Headless ProgressReporter / ProgressBar interfaces
  └── updater.py       GitHub Releases version check & SHA-256 verification

speedforge_bridge/    Local HTTP/SSE daemon & browser integration (no tkinter / rich)
  ├── server.py       Authenticated 127.0.0.1:9742 REST + SSE server
  ├── native_host.py  Chrome/Edge/Firefox stdio Native Messaging host (com.dualdl.host)
  └── web_ui/         Single-page Web Dashboard (index.html)

speedforge_desktop/   Native Windows GUI & tray (WebView2/pywebview + tkinter fallback + pystray + Pillow)
  ├── app.py          Main SpeedForge Desktop window (WebView2 shell + Tkinter fallback)
  ├── dialogs.py      Save-As destination confirmation & Settings dialogs
  └── tray.py         Windows System Tray icon & clipboard URL monitor

speedforge_cli/       Terminal CLI & Rich progress bar adapter
  ├── main.py         Argument parser, single-instance launcher, CLI/GUI entrypoints
  └── reporter.py     RichProgressReporter adapter

dual_dl_core/         Backwards-compatible facade & module aliases
speedforge_companion.py Standalone slim Companion entrypoint (bridge + core + yt-dlp)
dual_dl.py            CLI / compatibility entrypoint
speedforge_gui.py     GUI / Tray entrypoint
extension/            Shared extension UI/logic (common/) + per-browser manifests (targets/chromium, targets/firefox)
packaging/            build_extensions.py, PyInstaller specs, Inno Setup scripts, winget/ & winget-companion/ manifests
```

---

## Development, Testing & Windows Packaging

Run the full test suite (`python -m pytest -v`) covering engine recovery, HTTP/2 & `curl_cffi`, HLS/DASH, daemon auth/SSE, desktop dialogs, Companion coexistence, and package isolation:

```powershell
pip install -r requirements.txt pytest
python -m pytest -v
```

Build **all standalone deliverables** (`SpeedForge.exe`, `SpeedForgeGUI.exe`, `SpeedForgeCompanion.exe`, Portable ZIPs, Chromium & Firefox extension ZIPs, `SHA256SUMS.txt`, and optional Inno Setup installers `SpeedForge-Setup-*.exe` & `SpeedForgeCompanion-Setup-win64.exe`):

```powershell
pip install pyinstaller
.\packaging\build_windows.ps1
```

Outputs are written to `dist/`.

---

## License

MIT License — see [LICENSE](LICENSE).
