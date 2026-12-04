# IDM Reverse-Engineering Architectural Report

**Target Analyzed**: Internet Download Manager (IDM) (`C:\Program Files (x86)\Internet Download Manager\`) and Chromium/Edge Integration Module (`IDMGCExt.crx` v6.43.1 / Edge unpacked `6.43.18_0`).  
**Tooling Used**: REA (`rea@6.7.0` `inspect-artifact`, `analyze-javascript-application`), PE header/import/export/string inspection, Windows registry Native Messaging inspection, and sanitized download-log structural inspection.  
**Scope & Ethics**: Static & behavioral protocol analysis only. Zero proprietary assets, decompiled source code, personal credentials/cookies, or DRM-bypass logic are reproduced in FluxGet.

---

## 1. Confirmed Facts (with Evidence)

### 1.1 Desktop Binaries & Native Architecture
| Artifact | Arch | Key Observed Facts & Evidence |
|---|---|---|
| `IDMan.exe` | x86 PE | Main desktop coordinator, download engine, and Win32 UI. Imports `KERNEL32.dll` (`PeekNamedPipe`, `SuspendThread`/`ResumeThread`, `SetThreadPriority`), `USER32.dll` (`PostThreadMessageA`), `GDI32.dll`. Protocol strings confirm HTTP `Range: bytes=%I64d-%I64d`, `Range: bytes=%I64d-`, `Content-Range:`, `Accept-Ranges`, `If-Range:`, `ETag:`, `Last-Modified:`, `Content-Disposition:`, and FTP `PASV`, `EPSV`, `REST %I64d`, `RETR %s`. TLS handshakes use Windows Schannel (`InitializeSecurityContext` logged in `DwnlData\...\*.log`) alongside `libcrypto.dll` and `libssl.dll`. |
| `IDMMsgHost.exe` | x86 PE | REA `inspect-artifact` SHA-256 `dba25a49adb88f675db26d2dc7a0fa9d4a5db2326858cb9d2515f6f34b8e0b65` (39,168 bytes). Chrome/Edge Native Messaging stdio host (`IDMMsgHost.json`: `"name": "com.tonec.idm"`, `"type": "stdio"`). Strings confirm bridge primitives: named pipe `\\.\pipe\IDMNetworkMonitor.`, event `Local\IDMEventMonitor`, `OpenMutexW`, `CreateEventW`, `MSG#0#17#1#0:9:`, and `idmcmd://startnetmon/`. |
| `IDMNetMon64.dll` | x64 PE | Exports `ControlMonitoring`. Imports `WS2_32.dll` (`WSAEventSelect`, `WSAEnumNetworkEvents`), `KERNEL32.dll` (`CreateNamedPipeW`, `ConnectNamedPipe`), and `USER32.dll` (`SetWinEventHook`, `PostThreadMessageW`, `SendMessageW`). |
| `idmBroker.exe` | x86 PE | Cross-process broker using shared memory (`CreateFileMappingW`, `MapViewOfFile`, `CreateEventW`, `PostThreadMessageW`). |
| `IDMVMPrs64.dll` | x64 PE | Exports `GetMPDParserInfo`, `Parse1`. Embeds `libxml2` (`__xmlParserVersion`, `AdaptationSet`, `Representation`, `Bandwidth`, `BitstreamSwitching`, `Initialization`, `"Building media segment list using this template: %s"`). |
| `idmvconv.dll` | x86 PE | Exports `ConvertTsToMp4`, `ConvertTsAndAACToMp4_withProgress2`, `ConvertFlvToMp4`, `MuxTSandTStoMP4`, `MuxTSandTStoMKV`, `MuxMKVAndMKVToMKV`, `MuxMP4AndMKVToMKV`, `MuxTSAndAACToTS`, `NormalizeWebmAudioStream_withProgress`. Internal C++ symbols show MP4 atom tables (`STCO`, `CO64`, `STTS`, `CTTS`, `STSC`, `STSS`, `STSZ`) and MKV/TS/FLV/AAC container muxers. |

### 1.2 Native Messaging Registration
- `C:\Program Files (x86)\Internet Download Manager\IDMMsgHost.json` declares `"name": "com.tonec.idm"`, `"type": "stdio"`, `"path": "IDMMsgHost.exe"`, and `"allowed_origins"` for both Chrome (`ngpampappnmepgilojfohadhhmbhlaek`) and Edge (`llbjbkhnmlidjebalopleeepgdfgcpec`).
- Registered in Windows Registry under:
  - `HKCU\Software\Google\Chrome\NativeMessagingHosts\com.tonec.idm`
  - `HKLM\Software\Google\Chrome\NativeMessagingHosts\com.tonec.idm`
  - `HKLM\Software\WOW6432Node\Google\Chrome\NativeMessagingHosts\com.tonec.idm`
  - `HKCU\Software\Microsoft\Edge\NativeMessagingHosts\com.tonec.idm`

### 1.3 Dynamic Multi-Connection Segmentation (Verified via `DwnlData` Logs)
Observed in multi-part transfer logs (e.g., `DwnlData\...\log_547.log`):
1. **Initial Probe (`C0`)**: Opens connection `0`, receives `200 OK` / `206 Partial Content`, reads `Content-Length` and `Accept-Ranges: bytes`.
2. **Open-to-EOF Range Requests + Mutable Logical Bounds**: Workers send HTTP `Range` requests extending to EOF (`C1: 116800-11689122`, `C2: 5910097-11689122`, `C3: 3020584-11689122`) while tracking a tighter logical boundary (`C3: 3020584-5910096, 3020584-11689122`).
3. **In-Place Dynamic Bisection**: When a worker finishes or a new connection slot opens (`C0: conn. 0 dowload complete`), the scheduler splits the largest active segment in half, shrinks the donor's logical `endPos` in-place (`C1: stratPos=116800, endPos=3020583`) without dropping the donor's TCP/TLS connection, and assigns the upper half to the newly available connection (`C3` / `C0`).
4. **Disk & State Persistence**:
   - Temporary part files live in `AppData\Roaming\IDM\DwnlData\<user>\<name>_<id>\` as `<base>`, `<base>1`, `<base>2`... plus `<name>.log`.
   - Download queue, categories (`HKCU\Software\DownloadManager\FoldersTree`: `Compressed`, `Documents`, `Music`, `Programs`, `Video`), `DwnlPanel` media extension toggles, and per-item state live in `HKCU\Software\DownloadManager\<id>`.

### 1.4 Manifest V3 Extension (`manifest.json`, `background.js`, `content.js`, `document.js`, `captured.js`)
- **MV3 Permissions** (`manifest.json`): `scripting`, `tabs`, `cookies`, `contextMenus`, `webNavigation`, `webRequest`, `declarativeNetRequest`, `downloads`, `downloads.shelf`, `downloads.ui`, `management`, `storage`, `proxy`, `nativeMessaging`, plus `<all_urls>` host permissions.
- **Transport Cycle & Wire Protocol** (`background.js`):
  - Cycles across `ws://127.0.0.1:1001`, `ws://0.1.0.1:1001` (subprotocol `"plugin.v3.internetdownloadmanager.com"`), and `chrome.runtime.connectNative("com.tonec.idm")` with exponential backoff.
  - Frames messages as `MSG#<seq>#<type>#<subtype>#<flags><positional_args>,<key=len:val>;` (supporting base64 binary payloads on host `M >= 99`).
- **Download Interception** (`background.js`):
  - Disables browser download shelf (`downloads.setUiOptions` / `setShelfEnabled(false)`).
  - Non-blocking `webRequest` listeners (`onBeforeRequest` with `requestBody`, `onBeforeSendHeaders` with `requestHeaders`/`extraHeaders`, `onHeadersReceived`, `onResponseStarted`) cache request headers (`Cookie`, `Referer`, `User-Agent`, `Authorization`), `POST` bodies, pre-redirect URLs/headers across `301/302/303/307/308`, `Content-Disposition` (including RFC 5987 `filename*`), `Content-Type`, and server IP.
  - `downloads.onCreated` immediately calls `downloads.pause(id)` and pairs with `webRequest` state; `downloads.onDeterminingFilename` forwards full metadata (`type=13`) to the native host, canceling via `downloads.cancel(id)` if accepted (`d[1] == 3`) or resuming via `downloads.resume(id)` otherwise.
  - `blob:` and `data:` schemes are excluded by scheme allowlist (`http, https, ftp, ftps`).
- **Media Sniffing & Overlay Coordination** (`background.js`, `content.js`, `document.js`):
  - `webRequest` detects media extensions/MIME types and streaming manifests (`M3U8`, `MPD`, `F4M`, `F4F`, `M4S`, `ASF`), filtering small ad payloads (`<= 100 KB`).
  - `document.js` is injected into the page `MAIN` world via `web_accessible_resources` (`<script src="...">`), wrapping `XMLHttpRequest`, `fetch`, and `Response.prototype` to correlate manifest/API text back to `content.js` via `window.postMessage`.
  - `content.js` watches `<video>`, `<audio>`, `<object>`, `<embed>` via `ResizeObserver`, `IntersectionObserver`, and `MutationObserver`, checks occlusion via `document.elementsFromPoint`, measures fixed-header insets, captures modifier keys (`Shift`, `Ctrl`, `Alt`, `Insert`, `Delete`), scrapes page/selection links (`<a>`, `<area>`, `<img>`, `<iframe>`, selection text), and streams telemetry to `background.js` over a persistent `runtime.Port`.
  - `content.js` creates **zero** overlay DOM nodes itself; in IDM, the desktop native app renders the floating button/panel externally using streamed coordinates. (In FluxGet, we improve cross-platform cleanliness by rendering a sleek Shadow-DOM floating overlay directly in `content.js`.)
- **Tab Cleanup** (`captured.html`, `captured.js`): Redirected download tabs navigate back if `history.length > 1` or request self-close via runtime message `[38]`.

---

## 2. Inferences & Unknowns
- **Inferred**: Desktop-side media manifest grouping (bitrate/resolution deduplication), quality menu rendering, and Windows HWND overlay positioning are handled inside `IDMan.exe` / `IDMNetMon64.dll` rather than inside `background.js`.
- **Unknown (out of static JS scope)**: Exact bit-field definitions for all undocumented internal numeric flags inside `type=4` global rule tables and `type=13` host replies, as well as the internal desktop algorithm for matching refreshed download addresses when an expired URL is updated from a browser tab.
