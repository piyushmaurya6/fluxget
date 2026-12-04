# FluxGet

FluxGet is a native Windows multi-connection download accelerator and Chrome/Edge Manifest V3 companion built with Python (`asyncio`, FastAPI, SQLite WAL, `pywebview`, `pystray`) featuring a modern 3-zone 6-theme UI (`Obsidian`, `Fluent Mica`, `Daylight`, `Aurora`, `Nordic`, `Studio`), `Ctrl+K` Command Palette, Dynamic Segments Inspector, and built-in GitHub Releases update detection.

## Key Features

- **Native Windows Desktop App (`FluxGet.exe` + `FluxGet-Setup-1.0.0.exe`)**:
  - Modern 3-zone frameless workspace with unified search, `Ctrl+K` Command Palette, switchable Spacious List / Airy Cards views, Live Speed Sparkline, and right-side Inspector Drawer with real-time Dynamic Segments map.
  - Windows System Tray minimization (`Open`, `Pause All`, `Resume All`, `Speed limit`, `Exit`), native folder picker, and auto-focus on browser download capture.
  - Direct GitHub Releases update checker (`Settings -> GitHub Updates`, configured to `piyushmaurya6/fluxget`) with 1-click installer download.
  - Zero-Python installer (`FluxGet-Setup-1.0.0.exe`) + portable ZIP (`FluxGet-Portable-win64.zip`) ready for GitHub Releases.
- **Dynamic Multi-Connection Segmentation**: Automatic byte-range probing, in-place segment bisection (`segment_scheduler.py`), and resumable part tracking persisted in SQLite (`fluxget.db`).
- **Protocols & Media Streams**:
  - **HTTP / HTTPS** with custom headers, cookies, referer, POST replay, RFC 5987 `Content-Disposition` parsing, and `ETag`/`If-Range` verification.
  - **FTP / FTPS** passive/binary transfers with `REST` resume support (`ftp_downloader.py`).
  - **Non-DRM HLS (`.m3u8`) & DASH (`.mpd`)** manifest inspection, selectable quality variants, parallel segment downloading, and lossless `ffmpeg` muxing (`media_parser.py`, `stream_downloader.py`). DRM-protected streams are strictly detected and refused.
- **Queues, Schedules & Bandwidth Control**:
  - Multi-queue concurrency, day/time start-stop schedules, rolling 1-hour SQLite-backed bandwidth quota, global/per-download speed limits, and `.txt` / `.ef2` / `.json` import & export.
- **Chrome / Edge MV3 Extension (`extension/`) & Native Messaging (`FluxGetNativeHost.exe`)**:
  - Automatic download interception, context-menu actions, Shadow-DOM `"Download with FluxGet"` player overlay, batch link grabber, and 1-click Chrome/Edge Native Messaging registration inside Settings.

---

## Install on Windows (End Users)

1. Download **`FluxGet-Setup-1.0.0.exe`** from GitHub Releases (or build locally with `.\scripts\build_windows.ps1`).
2. Run the installer (per-user install to `%LOCALAPPDATA%\Programs\FluxGet`, no admin elevation required).
3. Launch **FluxGet** from your Start Menu or Desktop shortcut.

### Connect Chrome / Edge Extension (1-Click Setup)
1. Open **FluxGet -> Settings**.
2. Click **Open Extension Folder** (`extension/` inside the install directory).
3. In Chrome (`chrome://extensions`) or Edge (`edge://extensions`), enable **Developer mode**, click **Load unpacked**, and select that `extension` folder.
4. Copy the generated 32-letter **Extension ID**, paste it into **FluxGet -> Settings -> Browser Integration**, and click **Connect Chrome & Edge**.

---

## Build From Source & Share on GitHub

### Prerequisites (Developer Machine)
- Python 3.12+ (`pip install -r requirements.txt`)
- Inno Setup 6 (`winget install JRSoftware.InnoSetup`)
- Optional for HLS/DASH muxing: `ffmpeg` and `ffprobe` on `PATH`

### Run From Source
```powershell
python run_fluxget.py
# Or headless server mode:
python run_fluxget.py --headless
```

### Build `.exe` + Windows Installer
```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\build_windows.ps1
```
Outputs in `dist/`:
- `dist\FluxGet-Setup-1.0.0.exe` — Full Windows installer (recommended for GitHub Releases)
- `dist\FluxGet-Portable-win64.zip` — Standalone portable folder (`FluxGet.exe` + `FluxGetNativeHost.exe` + `extension/`)
- `dist\FluxGet-Chrome-Extension.zip` — Standalone extension package

### Automated GitHub Releases
Tagging a commit (`git tag v1.0.0 && git push origin v1.0.0`) triggers [`.github/workflows/release.yml`](.github/workflows/release.yml) on `windows-latest`, running `pytest -v tests`, building the installer and ZIPs, and attaching them to a GitHub Release automatically.

---

## Automated Tests

```powershell
python -m pytest -v tests
```
