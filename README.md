<div align="center">

<img src="docs/images/hero-banner.png" alt="FluxGet — Multi-Stream Downloads, Reimagined" width="100%" />

<br />

# FluxGet

**Modern multi-connection download accelerator for Windows 10/11 & Chrome/Edge MV3 — zero Win32 clutter, 8× dynamic range segmentation, 6 built-in themes, and direct GitHub release auto-updates.**

<p>
  <a href="https://github.com/piyushmaurya6/fluxget/releases/latest/download/FluxGet-Setup-1.2.0.exe"><img src="https://img.shields.io/badge/Download-FluxGet--Setup--1.2.0.exe-FF6B2C?style=for-the-badge&logo=windows&logoColor=white" alt="Download FluxGet-Setup-1.2.0.exe" /></a>
  <a href="https://piyushmaurya6.github.io/fluxget/"><img src="https://img.shields.io/badge/Website-Live%20Showcase-38BDF8?style=for-the-badge&logo=googlechrome&logoColor=white" alt="Live Website" /></a>
  <a href="https://github.com/piyushmaurya6/fluxget/releases/latest"><img src="https://img.shields.io/github/v/release/piyushmaurya6/fluxget?style=for-the-badge&label=Version&color=22C55E" alt="Latest Release" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-A78BFA?style=for-the-badge" alt="License" /></a>
</p>

<p>
  <a href="https://piyushmaurya6.github.io/fluxget/"><b>Live Showcase Site</b></a> •
  <a href="#-download--install"><b>Download &amp; Install</b></a> •
  <a href="#-product-launch-film"><b>Launch Video</b></a> •
  <a href="#-screenshots--6-theme-engine"><b>Screenshots</b></a> •
  <a href="#-chrome--edge-mv3-extension"><b>Chrome Extension</b></a> •
  <a href="#-keyboard-shortcuts"><b>Shortcuts</b></a> •
  <a href="#-build-from-source"><b>Build from Source</b></a>
</p>

</div>

---

## 🎬 Product Launch Film

<div align="center">
  <a href="https://piyushmaurya6.github.io/fluxget/#demo">
    <img src="docs/media/fluxget-demo.gif" alt="FluxGet High-Motion Launch Video Preview" width="92%" />
  </a>
  <p>
    <sub><b>720p HD Launch Video (with Sound Design):</b> <a href="https://piyushmaurya6.github.io/fluxget/#demo">Watch on Live Website</a> • <a href="https://github.com/piyushmaurya6/fluxget/releases/latest/download/fluxget-launch.mp4">Download MP4 (`fluxget-launch.mp4`)</a></sub>
  </p>
</div>

---

## 📥 Download & Install

| Package | Platform | Contents & Direct Download |
| :--- | :--- | :--- |
| **`FluxGet-Setup-1.2.0.exe`** *(Recommended)* | Windows 10 / 11 (64-bit) | [**⬇ Download Installer (`FluxGet-Setup-1.2.0.exe`)**](https://github.com/piyushmaurya6/fluxget/releases/latest/download/FluxGet-Setup-1.2.0.exe) — Installs `FluxGet.exe`, `FluxGetNativeHost.exe`, Windows startup tray autostart, Start Menu/Desktop shortcuts, and Chrome/Edge Native Messaging keys (per-user, no admin required, seamless upgrades). |
| **`FluxGet-Portable-win64.zip`** | Windows 10 / 11 (64-bit) | [**⬇ Download Portable Bundle (`.zip`)**](https://github.com/piyushmaurya6/fluxget/releases/latest/download/FluxGet-Portable-win64.zip) — Self-contained `FluxGet.exe`, `FluxGetNativeHost.exe`, and `extension/`. |
| **`FluxGet-Chrome-Extension.zip`** | Chrome / Edge / Brave (MV3) | [**⬇ Download MV3 Extension (`.zip`)**](https://github.com/piyushmaurya6/fluxget/releases/latest/download/FluxGet-Chrome-Extension.zip) — Companion video/stream sniffer, download interceptor, and batch link grabber. |

1. Download and run **`FluxGet-Setup-1.2.0.exe`**.
2. **FluxGet** launches automatically minimized in your system tray on Windows login (toggleable anytime in **Settings → Engine & Behavior**).
3. Future versions are automatically checked via **Settings → GitHub Updates** (`piyushmaurya6/fluxget`).

---

## ✨ Key Features

- **Clipboard Auto-Paste, Enter/Tab UX & Bulk Cleanup (`v1.2.0`)** — Automatically detects copied download links on launch/focus, pre-fills **New Download**, submits instantly with **Enter** with full **Tab** focus trapping, adds **Select All** (`Ctrl+A`), **Shift+Click** range selection, bulk **Resume/Pause/Retry/Delete**, and **Clear Failed**.
- **Pre-Download Confirm, Success & Error Popups (`v1.2.0`)** — Surfaces a topmost pre-download confirmation dialog before browser captures begin, blocks Chrome/IDM historical download replay, shows a hover-pausable countdown popup on completion, and keeps failed downloads visible until dismissed or retried.
- **Auto-Closing Floating Download Popup & Windows Autostart (`v1.1.0`)** — Shows a single sleek, theme-matched bottom-right telemetry card (filename, speed, ETA, streams, segments, save folder, `Pause`, and `×` dismiss) while downloading and closes automatically once completed, plus tray autostart on Windows login.
- **8× Dynamic Multi-Connection Segmentation** — Probes byte ranges (`Accept-Ranges`), splits active transfers across up to 32 parallel streams, bisects remaining chunks dynamically when fast connections finish early, and tracks every byte offset safely in **SQLite WAL**.
- **Modern 3-Zone Workspace & Inspector Drawer** — Frameless unified header, 240 px sidebar with **Live Speed Sparkline** + disk free space, switchable **Spacious List** and **Airy Cards** layouts, and a right-side **Inspector Drawer** showing live **Dynamic Segments** and ETA (zero Win32 menu bars or popup storms).
- **6 Instant Runtime Themes** — Switch between **Obsidian Precision**, **Fluent Mica**, **Calm Daylight**, **Aurora Glass**, **Nordic Slate**, and **Warm Studio** via the Themes studio or `Ctrl+K` Command Palette.
- **HLS (`.m3u8`) & DASH (`.mpd`) Stream Muxer** — Inspects non-DRM adaptive playlists, lets you pick quality variants right in the UI or Chrome popup, downloads audio + video segments in parallel, and muxes cleanly with FFmpeg. *(DRM streams are strictly rejected.)*
- **Direct GitHub Releases Auto-Updater** — Queries GitHub Releases (`piyushmaurya6/fluxget`), compares semantic versions, displays release notes, and lets you download the next `FluxGet-Setup-*.exe` inside FluxGet in one click.
- **Paused & Expired Link Recovery** — Resume partial files safely across restarts using `ETag`/`If-Range` checks, or click **Refresh Link & Retry** on `403`/`410` expired URLs to capture a fresh address from Chrome without losing downloaded bytes.
- **Queues, Schedules & Bandwidth Control** — Organize transfers across `Main`, `Media`, `Overnight`, or custom queues with concurrency caps, start/stop schedules, global/per-download speed caps, rolling hourly quotas, and `.txt` / `.ef2` / `.json` import & export.

---

## 🖼️ Screenshots & 6-Theme Engine

### Obsidian Precision (Spacious List) & Fluent Mica (Airy Cards)
<table>
  <tr>
    <td width="50%">
      <img src="docs/images/app-obsidian-list.png" alt="FluxGet Obsidian Precision — Spacious List & Dynamic Segments Inspector" width="100%" />
      <p align="center"><sub><b>Obsidian Precision</b> — Active 8-stream transfer, Live Sparkline &amp; Dynamic Segments</sub></p>
    </td>
    <td width="50%">
      <img src="docs/images/app-fluent-cards.png" alt="FluxGet Fluent Mica — Airy Cards Grid" width="100%" />
      <p align="center"><sub><b>Fluent Mica</b> — 2-column Airy Cards layout with Windows 11 slate glass</sub></p>
    </td>
  </tr>
  <tr>
    <td width="50%">
      <img src="docs/images/app-daylight.png" alt="FluxGet Calm Daylight Theme" width="100%" />
      <p align="center"><sub><b>Calm Daylight</b> — Crisp high-contrast editorial light theme</sub></p>
    </td>
    <td width="50%">
      <img src="docs/images/app-aurora.png" alt="FluxGet Aurora Glass Theme" width="100%" />
      <p align="center"><sub><b>Aurora Glass</b> — Deep violet translucent canvas &amp; teal progress bars</sub></p>
    </td>
  </tr>
</table>

### Studio Overlays, `Ctrl+K` Command Palette & GitHub Updater
<table>
  <tr>
    <td width="50%">
      <img src="docs/images/app-themes-studio.png" alt="FluxGet Theme Studio Modal" width="100%" />
      <p align="center"><sub><b>Appearance &amp; Themes Studio</b> — Instant 6-theme switcher &amp; layout toggle</sub></p>
    </td>
    <td width="50%">
      <img src="docs/images/app-command-palette.png" alt="FluxGet Ctrl+K Command Palette" width="100%" />
      <p align="center"><sub><b>Command Palette (`Ctrl+K`)</b> — Fuzzy keyboard control across actions &amp; themes</sub></p>
    </td>
  </tr>
  <tr>
    <td width="50%">
      <img src="docs/images/app-github-updates.png" alt="FluxGet Direct GitHub Updates" width="100%" />
      <p align="center"><sub><b>GitHub Updates</b> — Live release verification &amp; 1-click installer download</sub></p>
    </td>
    <td width="50%">
      <img src="docs/images/extension-popup.png" alt="FluxGet Chrome MV3 Extension Popup" width="100%" />
      <p align="center"><sub><b>Chrome / Edge MV3 Extension</b> — Theme-synced popup &amp; stream grabber</sub></p>
    </td>
  </tr>
</table>

---

## 🧩 Chrome & Edge MV3 Extension Setup

1. Open **FluxGet** and click **Extension** in the top header.
2. Click **Open Extension Folder** (`extension/` inside `%LOCALAPPDATA%\Programs\FluxGet` or the repo).
3. In Chrome (`chrome://extensions`) or Edge (`edge://extensions`), enable **Developer mode**, click **Load unpacked**, and select the `extension/` folder.
4. Copy the generated 32-letter **Extension ID**, paste it into FluxGet's **Extension** popover, and click **Pair** to register Windows Native Messaging (`FluxGetNativeHost.exe`).

> Tip: Hold **`Alt`** while clicking any download link in Chrome to bypass interception and let Chrome handle that single link directly.

---

## ⌨️ Keyboard Shortcuts

| Shortcut | Action |
| :--- | :--- |
| **`Ctrl + K`** | Open Command Palette (jump filters, switch themes, pause/resume, check GitHub updates) |
| **`Ctrl + N`** | Open **New Download** sheet |
| **`Enter`** *(in filter bar)* | Instantly open **New Download** when a URL is pasted |
| **`Esc`** | Close active modal, popover, or Command Palette |
| **`Alt + Shift + F`** *(Browser)* | Open the FluxGet Chrome/Edge extension popup |

---

## 🏗️ Architecture & Stack

- **Download Engine**: Python `asyncio` + `aiohttp` (`fluxget/downloader.py`, `fluxget/segment_scheduler.py`, `fluxget/ftp_downloader.py`, `fluxget/stream_downloader.py`)
- **State & API**: FastAPI + WebSockets + SQLite WAL (`fluxget/server.py`, `fluxget/store.py`, `fluxget/manager.py`, `fluxget/updater.py`)
- **Desktop Shell**: Frameless `pywebview` (Edge WebView2) + dynamic 4-bar progress tray icon (`pystray`) in `fluxget/desktop.py`
- **Frontend UI**: Offline zero-CDN modern CSS (`ui/theme-tokens.css`, `ui/styles.css`), inline Lucide SVGs (`ui/icons.js`), and reactive state client (`ui/app.js`)
- **Companion Extension**: Chrome/Edge Manifest V3 (`extension/`) + Win32 Native Messaging bridge (`native_host/fluxget_native_host.py`)

---

## 🛠️ Build From Source

### Prerequisites
- Python 3.12+ (`pip install -r requirements.txt`)
- [Inno Setup 6](https://jrsoftware.org/isinfo.php) (`winget install JRSoftware.InnoSetup`)
- Optional for HLS/DASH muxing: `ffmpeg` and `ffprobe` on `PATH`

### Run & Test Locally
```powershell
# Run automated test suite (18 tests)
python -m pytest -v tests

# Launch desktop app from source
python run_fluxget.py

# Or build standalone EXE + Windows Installer + ZIP archives in dist/
powershell -ExecutionPolicy Bypass -File .\scripts\build_windows.ps1
```

Tagging any release (`git tag v1.1.0 && git push origin v1.1.0`) automatically triggers [`.github/workflows/release.yml`](.github/workflows/release.yml) on Windows runners to test, compile, and publish updated assets straight to GitHub Releases.

---

<div align="center">
  <sub>MIT License • Built by <a href="https://github.com/piyushmaurya6">Piyush Maurya</a></sub>
</div>
