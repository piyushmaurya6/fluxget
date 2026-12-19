/**
 * FluxGet Manifest V3 Service Worker
 * - Dual-transport IPC: Native Messaging ("com.fluxget.native") + HTTP/WS fallback
 * - webRequest header, POST body, redirect & media sniffer
 * - Download interception (chrome.downloads.onCreated + onDeterminingFilename)
 * - Context menus & popup/content message coordination
 */

const NATIVE_HOST_NAME = "com.fluxget.native";
const MAX_REQUEST_CACHE = 500;
const MAX_TAB_MEDIA = 50;
const TINY_MEDIA_PROBE_BYTES = 32768;
const NATIVE_RETRY_COOLDOWN_MS = 15000;

const DEFAULT_MONITORED_EXTENSIONS = [
  "zip", "rar", "7z", "tar", "gz", "bz2", "xz", "iso",
  "exe", "msi", "msix", "apk", "dmg", "deb", "rpm",
  "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx",
  "mp3", "wav", "flac", "aac", "m4a", "ogg", "opus",
  "mp4", "mkv", "webm", "avi", "mov", "wmv", "flv", "m4v",
  "ts", "bin", "whl", "jar"
];

const DEFAULT_SETTINGS = {
  enabled: true,
  disabledHosts: [],
  apiUrl: "http://127.0.0.1:17890",
  apiToken: "",
  monitoredExtensions: DEFAULT_MONITORED_EXTENSIONS,
  minCaptureSizeKb: 256,
  showVideoBar: true,
  defaultVideoQuality: "highest",
  hiddenVideoHosts: [],
  bypassModifier: "alt",
};

const MEDIA_EXTENSIONS = new Set([
  "mp4", "webm", "mkv", "m4v", "mov", "mp3", "m4a", "m3u8", "mpd"
]);

const MANIFEST_EXTENSIONS = new Set(["m3u8", "mpd"]);

const MANIFEST_MIMES = new Set([
  "application/vnd.apple.mpegurl",
  "application/x-mpegurl",
  "audio/mpegurl",
  "audio/x-mpegurl",
  "application/dash+xml"
]);

const MONITORED_MIMES = new Set([
  "application/zip",
  "application/x-zip-compressed",
  "application/x-rar-compressed",
  "application/vnd.rar",
  "application/x-7z-compressed",
  "application/gzip",
  "application/x-gzip",
  "application/x-tar",
  "application/x-bzip2",
  "application/x-xz",
  "application/x-iso9660-image",
  "application/pdf",
  "application/msword",
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  "application/vnd.ms-excel",
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  "application/vnd.ms-powerpoint",
  "application/vnd.openxmlformats-officedocument.presentationml.presentation",
  "application/x-msdownload",
  "application/x-dosexec",
  "application/x-msi",
  "application/vnd.android.package-archive",
  "application/x-apple-diskimage",
  "application/x-debian-package",
  "application/x-rpm",
  "application/java-archive",
  "application/x-bittorrent"
]);

const AD_HOST_PATTERNS = [
  /(^|\.)doubleclick\.net$/i,
  /(^|\.)googlesyndication\.com$/i,
  /(^|\.)googleadservices\.com$/i,
  /(^|\.)adservice\.google\./i,
  /(^|\.)adnxs\.com$/i,
  /(^|\.)taboola\.com$/i,
  /(^|\.)outbrain\.com$/i,
  /(^|\.)scorecardresearch\.com$/i,
  /(^|\.)criteo\.(com|net)$/i,
  /(^|\.)pubmatic\.com$/i,
  /(^|\.)rubiconproject\.com$/i,
  /(^|\.)moatads\.com$/i,
  /(^|\.)amazon-adsystem\.com$/i,
  /(^|\.)adsrvr\.org$/i,
  /(^|\.)2mdn\.net$/i,
  /(^|\.)quantserve\.com$/i
];

// ---- Runtime state ----
const WORKER_STARTED_AT_MS = Date.now();
const LIVE_DOWNLOAD_MAX_AGE_MS = 30000;
let settings = { ...DEFAULT_SETTINGS };
let settingsLoaded = false;
let settingsPromise = null;

let altBypassActive = false;
const tabAltState = new Map(); // tabId -> boolean

const requestCache = new Map(); // requestId -> entry
const urlRequestCache = new Map(); // url -> entry
const tabMedia = new Map(); // tabId -> Array<MediaItem>
const inspectedManifests = new Map(); // `${tabId}:${url}` -> timestamp
const handledDownloadIds = new Set();

// Native Messaging state
let nativePort = null;
let nativeReqCounter = 0;
let nativeUnavailableUntil = 0;
const pendingNativeRequests = new Map(); // reqId -> { resolve, reject, timer }
const nativeState = {
  connected: false,
  lastError: "",
  lastCheckedAt: 0,
};

// HTTP + WS fallback state
const httpState = {
  connected: false,
  authError: false,
  version: "",
  lastError: "",
  lastCheckedAt: 0,
};

let wsSocket = null;
let wsReconnectTimer = null;
let cachedRefreshMode = { armed: false, download_id: "" };

// ---- Settings Management ----

function normalizeExtensions(val) {
  if (Array.isArray(val)) {
    return val
      .map((e) => String(e).trim().toLowerCase().replace(/^\./, ""))
      .filter(Boolean);
  }
  if (typeof val === "string") {
    return val
      .split(/[\s,;]+/)
      .map((e) => e.trim().toLowerCase().replace(/^\./, ""))
      .filter(Boolean);
  }
  return [...DEFAULT_MONITORED_EXTENSIONS];
}

function normalizeSettings(raw) {
  const merged = { ...DEFAULT_SETTINGS, ...(raw || {}) };
  merged.enabled = Boolean(merged.enabled);
  merged.disabledHosts = Array.isArray(merged.disabledHosts)
    ? [...new Set(merged.disabledHosts.map((h) => String(h).trim().toLowerCase()).filter(Boolean))]
    : [];
  merged.apiUrl = String(merged.apiUrl || DEFAULT_SETTINGS.apiUrl).trim().replace(/\/+$/, "");
  merged.apiToken = String(merged.apiToken || "");
  merged.monitoredExtensions = normalizeExtensions(merged.monitoredExtensions);
  merged.minCaptureSizeKb = Math.max(0, Number(merged.minCaptureSizeKb ?? 256) || 0);
  merged.showVideoBar = merged.showVideoBar !== false;
  merged.defaultVideoQuality = String(merged.defaultVideoQuality || "highest");
  merged.hiddenVideoHosts = Array.isArray(merged.hiddenVideoHosts)
    ? [...new Set(merged.hiddenVideoHosts.map((h) => String(h).trim().toLowerCase()).filter(Boolean))]
    : [];
  merged.bypassModifier = String(merged.bypassModifier || "alt").toLowerCase();
  return merged;
}

async function ensureSettingsLoaded() {
  if (settingsLoaded) return settings;
  if (!settingsPromise) {
    settingsPromise = chrome.storage.local
      .get(DEFAULT_SETTINGS)
      .then((stored) => {
        settings = normalizeSettings(stored);
        settingsLoaded = true;
        return settings;
      })
      .catch(() => {
        settings = { ...DEFAULT_SETTINGS };
        settingsLoaded = true;
        return settings;
      });
  }
  return settingsPromise;
}

chrome.storage.onChanged.addListener((changes, areaName) => {
  if (areaName !== "local") return;
  const next = { ...settings };
  for (const [key, change] of Object.entries(changes)) {
    if (key in DEFAULT_SETTINGS) {
      next[key] = change.newValue;
    }
  }
  settings = normalizeSettings(next);
  settingsLoaded = true;
  if (changes.apiUrl || changes.apiToken) {
    closeFallbackWebSocket();
  }
});

// Kick off load immediately on worker startup
ensureSettingsLoaded();

// ---- Utility Helpers ----

function setBoundedMap(map, key, value, maxSize = MAX_REQUEST_CACHE) {
  if (!key) return;
  if (map.has(key)) {
    map.delete(key);
  }
  while (map.size >= maxSize) {
    const oldestKey = map.keys().next().value;
    if (oldestKey === undefined) break;
    map.delete(oldestKey);
  }
  map.set(key, value);
}

function isValidHttpOrFtpUrl(url) {
  return typeof url === "string" && /^(https?|ftps?):\/\//i.test(url);
}

function getHostname(url) {
  try {
    return new URL(url).hostname.toLowerCase();
  } catch {
    return "";
  }
}

function isHostDisabled(url, referrer) {
  const disabled = settings.disabledHosts || [];
  if (disabled.length === 0) return false;
  const hosts = [getHostname(url), getHostname(referrer)].filter(Boolean);
  for (const host of hosts) {
    if (disabled.includes(host)) return true;
  }
  return false;
}

function getUrlExtension(url) {
  try {
    const pathname = new URL(url).pathname;
    const base = pathname.split("/").pop() || "";
    const dotIdx = base.lastIndexOf(".");
    if (dotIdx <= 0 || dotIdx === base.length - 1) return "";
    return decodeURIComponent(base.slice(dotIdx + 1)).toLowerCase();
  } catch {
    return "";
  }
}

function getFilenameExtension(filename) {
  if (!filename || typeof filename !== "string") return "";
  const clean = filename.split(/[\\/]/).pop() || "";
  const dotIdx = clean.lastIndexOf(".");
  if (dotIdx <= 0 || dotIdx === clean.length - 1) return "";
  return clean.slice(dotIdx + 1).toLowerCase();
}

function parseContentDispositionFilename(headerVal) {
  if (!headerVal) return "";
  const extMatch = headerVal.match(/filename\*\s*=\s*([^;]+)/i);
  if (extMatch) {
    const raw = extMatch[1].trim().replace(/^["']|["']$/g, "");
    const parts = raw.split("''");
    const encoded = parts.length > 1 ? parts.slice(1).join("''") : raw;
    try {
      return decodeURIComponent(encoded);
    } catch {
      return encoded;
    }
  }
  const quoted = headerVal.match(/filename\s*=\s*"([^"]+)"/i);
  if (quoted) {
    try {
      return decodeURIComponent(quoted[1].trim());
    } catch {
      return quoted[1].trim();
    }
  }
  const unquoted = headerVal.match(/filename\s*=\s*([^;\s]+)/i);
  if (unquoted) {
    const clean = unquoted[1].trim().replace(/^["']|["']$/g, "");
    try {
      return decodeURIComponent(clean);
    } catch {
      return clean;
    }
  }
  return "";
}

function inferMediaFilename(url, contentDisposition, mimeType) {
  const cdName = parseContentDispositionFilename(contentDisposition);
  if (cdName) return cdName;
  try {
    const u = new URL(url);
    const seg = decodeURIComponent(u.pathname.split("/").filter(Boolean).pop() || "");
    if (seg) return seg;
  } catch {
    // ignore
  }
  const baseMime = (mimeType || "").split(";")[0].trim().toLowerCase();
  if (baseMime.includes("mpegurl")) return "stream.m3u8";
  if (baseMime.includes("dash+xml")) return "manifest.mpd";
  if (baseMime.startsWith("video/")) return `video.${baseMime.split("/")[1] || "mp4"}`;
  if (baseMime.startsWith("audio/")) return `audio.${baseMime.split("/")[1] || "mp3"}`;
  return "media.bin";
}

function hashString(str) {
  let h = 2166136261;
  for (let i = 0; i < str.length; i++) {
    h ^= str.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return (h >>> 0).toString(36);
}

function uint8ToBase64(bytes) {
  if (!bytes || bytes.length === 0) return "";
  let binary = "";
  const chunkSize = 0x8000;
  for (let i = 0; i < bytes.length; i += chunkSize) {
    const sub = bytes.subarray(i, i + chunkSize);
    binary += String.fromCharCode(...sub);
  }
  return btoa(binary);
}

function extractPostBodyB64(requestBody) {
  if (!requestBody) return "";
  try {
    if (Array.isArray(requestBody.raw) && requestBody.raw.length > 0) {
      let total = 0;
      const arrays = [];
      for (const part of requestBody.raw) {
        if (part && part.bytes) {
          const u8 = new Uint8Array(part.bytes);
          arrays.push(u8);
          total += u8.byteLength;
        }
      }
      if (total === 0) return "";
      const combined = new Uint8Array(total);
      let offset = 0;
      for (const arr of arrays) {
        combined.set(arr, offset);
        offset += arr.byteLength;
      }
      return uint8ToBase64(combined);
    }
    if (requestBody.formData && typeof requestBody.formData === "object") {
      const params = new URLSearchParams();
      for (const [k, vals] of Object.entries(requestBody.formData)) {
        if (Array.isArray(vals)) {
          for (const v of vals) params.append(k, String(v));
        } else {
          params.append(k, String(vals));
        }
      }
      const encoded = new TextEncoder().encode(params.toString());
      return uint8ToBase64(encoded);
    }
  } catch {
    // ignore malformed bodies
  }
  return "";
}

function isAdOrTrackerUrl(url) {
  const host = getHostname(url);
  if (!host) return false;
  if (AD_HOST_PATTERNS.some((re) => re.test(host))) return true;
  if (/(\/adserver\/|\/vast\/|\/vpaid\/|\/pagead\/)/i.test(url)) return true;
  return false;
}

function parseContentRangeSpan(headerVal) {
  if (!headerVal) return -1;
  const m = headerVal.match(/bytes\s+(\d+)-(\d+)\/(\d+|\*)/i);
  if (!m) return -1;
  const start = Number(m[1]);
  const end = Number(m[2]);
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return -1;
  return end - start + 1;
}

async function collectCookiesForUrls(urls) {
  const cookieMap = new Map();
  const uniqueUrls = [...new Set((urls || []).filter(isValidHttpOrFtpUrl))];
  for (const targetUrl of uniqueUrls) {
    try {
      const cookies = await chrome.cookies.getAll({ url: targetUrl });
      for (const c of cookies) {
        if (c && c.name) {
          cookieMap.set(c.name, c.value ?? "");
        }
      }
    } catch {
      // ignore invalid URL or permission edge case
    }
  }
  if (cookieMap.size === 0) return "";
  return Array.from(cookieMap.entries())
    .map(([k, v]) => `${k}=${v}`)
    .join("; ");
}

function showNotification(title, message) {
  try {
    chrome.notifications.create({
      type: "basic",
      iconUrl: "icons/icon48.png",
      title,
      message,
    });
  } catch {
    // ignore notification failures
  }
}

// ---- Dual-Transport IPC (Native Messaging -> HTTP/WS Fallback) ----

function rejectAllPendingNative(err) {
  for (const [reqId, pending] of pendingNativeRequests.entries()) {
    clearTimeout(pending.timer);
    pending.reject(err);
    pendingNativeRequests.delete(reqId);
  }
}

function connectNativeHost() {
  if (nativePort) return nativePort;
  const port = chrome.runtime.connectNative(NATIVE_HOST_NAME);
  nativePort = port;
  nativeState.connected = true;
  nativeState.lastError = "";
  nativeState.lastCheckedAt = Date.now();

  port.onMessage.addListener((msg) => {
    if (!msg || typeof msg !== "object") return;
    if (msg.type === "refresh_mode" || msg.event === "refresh_mode") {
      cachedRefreshMode = {
        armed: Boolean(msg.armed),
        download_id: msg.download_id || "",
      };
      return;
    }
    const reqId = msg.reqId;
    if (!reqId || !pendingNativeRequests.has(reqId)) return;
    const pending = pendingNativeRequests.get(reqId);
    pendingNativeRequests.delete(reqId);
    clearTimeout(pending.timer);
    if (msg.ok === false || (msg.error && msg.ok !== true)) {
      pending.reject(new Error(String(msg.error || "Native host rejected request")));
    } else {
      const result = msg.data !== undefined ? msg.data : msg;
      pending.resolve(result);
    }
  });

  port.onDisconnect.addListener(() => {
    const errMsg = chrome.runtime.lastError?.message || "Native host disconnected";
    if (nativePort === port) {
      nativePort = null;
    }
    nativeState.connected = false;
    nativeState.lastError = errMsg;
    nativeState.lastCheckedAt = Date.now();
    if (/not found|forbidden|exited|specified native messaging host/i.test(errMsg)) {
      nativeUnavailableUntil = Date.now() + NATIVE_RETRY_COOLDOWN_MS;
    }
    rejectAllPendingNative(new Error(errMsg));
  });

  return port;
}

function sendViaNative(action, payload, timeoutMs = 5000) {
  return new Promise((resolve, reject) => {
    let port;
    try {
      port = connectNativeHost();
    } catch (err) {
      nativeState.connected = false;
      nativeState.lastError = err?.message || "Failed to connect native host";
      nativeUnavailableUntil = Date.now() + NATIVE_RETRY_COOLDOWN_MS;
      reject(err);
      return;
    }

    const reqId =
      typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
        ? crypto.randomUUID()
        : `${Date.now()}-${++nativeReqCounter}`;

    const timer = setTimeout(() => {
      if (pendingNativeRequests.has(reqId)) {
        pendingNativeRequests.delete(reqId);
        reject(new Error(`Native host timeout for action ${action}`));
      }
    }, timeoutMs);

    pendingNativeRequests.set(reqId, { resolve, reject, timer });

    try {
      port.postMessage({ reqId, action, payload: payload || {} });
    } catch (err) {
      clearTimeout(timer);
      pendingNativeRequests.delete(reqId);
      nativePort = null;
      nativeState.connected = false;
      nativeState.lastError = err?.message || "Native postMessage failed";
      reject(err);
    }
  });
}

function mapActionToHttp(action, payload) {
  switch (action) {
    case "health":
      return { method: "GET", path: "/api/health" };
    case "intercept_download":
    case "add_download":
      return { method: "POST", path: "/api/downloads", body: payload || {} };
    case "batch_downloads":
      return { method: "POST", path: "/api/downloads/batch", body: payload || {} };
    case "inspect_media":
      return { method: "POST", path: "/api/media/inspect", body: payload || {} };
    case "refresh_url": {
      const dlId = encodeURIComponent(String(payload?.download_id || ""));
      return { method: "POST", path: `/api/downloads/${dlId}/refresh-url`, body: payload || {} };
    }
    case "get_refresh_mode":
      return { method: "GET", path: "/api/refresh-mode" };
    case "set_refresh_mode":
      return { method: "POST", path: "/api/refresh-mode", body: payload || {} };
    case "get_status":
      return { method: "GET", path: "/api/stats" };
    case "get_settings":
      return { method: "GET", path: "/api/settings" };
    case "list_downloads":
      return { method: "GET", path: "/api/downloads" };
    case "pause_download":
      return { method: "POST", path: `/api/downloads/${encodeURIComponent(String(payload?.download_id || payload?.id || ""))}/pause`, body: {} };
    case "resume_download":
      return { method: "POST", path: `/api/downloads/${encodeURIComponent(String(payload?.download_id || payload?.id || ""))}/resume`, body: {} };
    case "pause_all":
      return { method: "POST", path: "/api/downloads/pause-all", body: {} };
    case "open_file":
      return { method: "POST", path: "/api/native/open-file", body: { download_id: String(payload?.download_id || payload?.id || "") } };
    case "show_in_folder":
      return { method: "POST", path: "/api/native/show-in-folder", body: { download_id: String(payload?.download_id || payload?.id || "") } };
    case "show_window":
      return { method: "POST", path: "/api/window/show", body: {} };
    default:
      throw new Error(`Unsupported FluxGet HTTP action: ${action}`);
  }
}

async function bootstrapLocalToken(baseUrl) {
  try {
    const cleanBase = (baseUrl || settings.apiUrl || DEFAULT_SETTINGS.apiUrl).replace(/\/+$/, "");
    const resp = await fetch(`${cleanBase}/api/bootstrap`, {
      method: "GET",
      headers: {
        "Accept": "application/json",
        "X-FluxGet-Extension": "1",
      },
    });
    if (!resp.ok) return false;
    const data = await resp.json().catch(() => ({}));
    const token = String(data?.api_token || "").trim();
    if (!token) return false;

    settings.apiToken = token;
    httpState.authError = false;
    httpState.connected = true;
    httpState.lastError = "";
    chrome.storage.local.set({ apiToken: token }).catch(() => {});

    const extId = String(chrome.runtime?.id || "").trim().toLowerCase();
    if (/^[a-p]{32}$/.test(extId)) {
      fetch(`${cleanBase}/api/native/register-extension`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-FluxGet-Token": token,
        },
        body: JSON.stringify({ extension_id: extId }),
      }).catch(() => {});
    }
    return true;
  } catch {
    return false;
  }
}

async function sendViaHttp(action, payload, timeoutMs = 6000, retried = false) {
  await ensureSettingsLoaded();
  const spec = mapActionToHttp(action, payload);
  const baseUrl = (settings.apiUrl || DEFAULT_SETTINGS.apiUrl).replace(/\/+$/, "");
  if (!retried && action !== "health" && !settings.apiToken) {
    await bootstrapLocalToken(baseUrl);
  }
  const url = `${baseUrl}${spec.path}`;

  const headers = {
    "Accept": "application/json",
    "X-FluxGet-Token": settings.apiToken || "",
  };
  const init = {
    method: spec.method,
    headers,
  };
  if (spec.method !== "GET" && spec.body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(spec.body);
  }

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  init.signal = controller.signal;

  try {
    const resp = await fetch(url, init);
    httpState.lastCheckedAt = Date.now();

    if (resp.status === 401 || resp.status === 403) {
      if (!retried) {
        const refreshed = await bootstrapLocalToken(baseUrl);
        if (refreshed) {
          clearTimeout(timer);
          return sendViaHttp(action, payload, timeoutMs, true);
        }
      }
      httpState.connected = false;
      httpState.authError = true;
      httpState.lastError = "Unauthorized (check API Token)";
      throw new Error("FluxGet API authentication failed (invalid or missing API token)");
    }

    const text = await resp.text();
    let json = {};
    if (text) {
      try {
        json = JSON.parse(text);
      } catch {
        json = { raw: text };
      }
    }

    if (!resp.ok) {
      httpState.lastError = json?.detail || json?.error || `HTTP ${resp.status}`;
      throw new Error(httpState.lastError);
    }

    httpState.connected = true;
    httpState.authError = false;
    httpState.lastError = "";
    if (json && typeof json.version === "string") {
      httpState.version = json.version;
    }

    if (action === "intercept_download" && json && json.accepted === undefined) {
      return { accepted: true, ...json };
    }
    return json;
  } catch (err) {
    httpState.lastCheckedAt = Date.now();
    if (!httpState.authError) {
      httpState.connected = false;
      httpState.lastError = err?.name === "AbortError" ? "HTTP request timed out" : (err?.message || "Daemon unreachable");
    }
    throw err;
  } finally {
    clearTimeout(timer);
  }
}

function closeFallbackWebSocket() {
  if (wsReconnectTimer) {
    clearTimeout(wsReconnectTimer);
    wsReconnectTimer = null;
  }
  if (wsSocket) {
    try {
      wsSocket.close();
    } catch {
      // ignore
    }
    wsSocket = null;
  }
}

function ensureFallbackWebSocket() {
  if (nativePort && nativeState.connected) return;
  if (wsSocket && (wsSocket.readyState === WebSocket.OPEN || wsSocket.readyState === WebSocket.CONNECTING)) {
    return;
  }
  try {
    const base = (settings.apiUrl || DEFAULT_SETTINGS.apiUrl).replace(/^http/i, "ws").replace(/\/+$/, "");
    const tokenParam = settings.apiToken ? `?token=${encodeURIComponent(settings.apiToken)}` : "";
    const ws = new WebSocket(`${base}/ws${tokenParam}`);
    wsSocket = ws;

    ws.addEventListener("open", () => {
      httpState.connected = true;
      httpState.authError = false;
      httpState.lastError = "";
    });

    ws.addEventListener("message", (event) => {
      try {
        const msg = JSON.parse(String(event.data || "{}"));
        if (msg.type === "refresh_mode" || msg.event === "refresh_mode") {
          cachedRefreshMode = {
            armed: Boolean(msg.armed),
            download_id: msg.download_id || "",
          };
        }
      } catch {
        // ignore non-JSON frames
      }
    });

    ws.addEventListener("close", () => {
      if (wsSocket === ws) {
        wsSocket = null;
      }
    });

    ws.addEventListener("error", () => {
      if (wsSocket === ws) {
        wsSocket = null;
      }
    });
  } catch {
    wsSocket = null;
  }
}

async function sendToFluxGet(action, payload = {}, options = {}) {
  await ensureSettingsLoaded();
  const timeoutMs = options.timeoutMs || (action === "inspect_media" ? 12000 : 5000);
  const canTryNative = !options.forceHttp && (Boolean(nativePort) || Date.now() >= nativeUnavailableUntil);

  if (canTryNative) {
    try {
      const res = await sendViaNative(action, payload, timeoutMs);
      return res;
    } catch {
      // Fall back to HTTP API cleanly
    }
  }

  const httpRes = await sendViaHttp(action, payload, timeoutMs);
  ensureFallbackWebSocket();
  return httpRes;
}

// ---- webRequest Header & Media Sniffer ----

function parseHeadersToObject(headersList) {
  const out = {};
  if (!Array.isArray(headersList)) return out;
  for (const h of headersList) {
    if (!h || !h.name) continue;
    out[h.name.toLowerCase()] = h.value || "";
  }
  return out;
}

function getOrCreateRequestEntry(details) {
  let entry = requestCache.get(details.requestId);
  if (!entry) {
    entry = {
      requestId: details.requestId,
      tabId: details.tabId,
      frameId: details.frameId,
      type: details.type,
      url: details.url,
      initialUrl: details.url,
      method: details.method || "GET",
      postBodyB64: "",
      requestHeaders: {},
      responseHeaders: {},
      statusCode: 0,
      timestamp: Date.now(),
    };
    setBoundedMap(requestCache, details.requestId, entry);
  }
  return entry;
}

chrome.webRequest.onBeforeRequest.addListener(
  (details) => {
    if (!isValidHttpOrFtpUrl(details.url)) return;
    const entry = getOrCreateRequestEntry(details);
    entry.url = details.url;
    entry.method = details.method || entry.method;
    entry.tabId = details.tabId;
    entry.type = details.type;
    entry.timestamp = Date.now();
    if (details.requestBody) {
      const b64 = extractPostBodyB64(details.requestBody);
      if (b64) entry.postBodyB64 = b64;
    }
    setBoundedMap(urlRequestCache, details.url, entry);
  },
  { urls: ["<all_urls>"] },
  ["requestBody"]
);

chrome.webRequest.onBeforeSendHeaders.addListener(
  (details) => {
    if (!isValidHttpOrFtpUrl(details.url)) return;
    const entry = getOrCreateRequestEntry(details);
    const parsed = parseHeadersToObject(details.requestHeaders);
    const interesting = {};
    for (const key of ["cookie", "referer", "user-agent", "authorization", "origin"]) {
      if (parsed[key] !== undefined) {
        interesting[key] = parsed[key];
      }
    }
    entry.requestHeaders = { ...entry.requestHeaders, ...interesting };
    entry.timestamp = Date.now();
    setBoundedMap(urlRequestCache, details.url, entry);
  },
  { urls: ["<all_urls>"] },
  ["requestHeaders", "extraHeaders"]
);

chrome.webRequest.onBeforeRedirect.addListener(
  (details) => {
    if (!isValidHttpOrFtpUrl(details.redirectUrl)) return;
    const entry = getOrCreateRequestEntry(details);
    if (!entry.initialUrl) {
      entry.initialUrl = details.url;
    }
    entry.url = details.redirectUrl;
    entry.responseHeaders = {
      ...entry.responseHeaders,
      ...parseHeadersToObject(details.responseHeaders),
    };
    entry.timestamp = Date.now();
    setBoundedMap(urlRequestCache, details.url, entry);
    setBoundedMap(urlRequestCache, details.redirectUrl, entry);
  },
  { urls: ["<all_urls>"] },
  ["responseHeaders", "extraHeaders"]
);

chrome.webRequest.onHeadersReceived.addListener(
  (details) => {
    if (!isValidHttpOrFtpUrl(details.url)) return;
    const entry = getOrCreateRequestEntry(details);
    entry.statusCode = details.statusCode || 0;
    const respHeaders = parseHeadersToObject(details.responseHeaders);
    for (const key of ["content-type", "content-disposition", "content-length", "accept-ranges", "content-range"]) {
      if (respHeaders[key] !== undefined) {
        entry.responseHeaders[key] = respHeaders[key];
      }
    }
    entry.timestamp = Date.now();
    setBoundedMap(urlRequestCache, details.url, entry);
    maybeSniffMedia(details, entry);
  },
  { urls: ["<all_urls>"] },
  ["responseHeaders", "extraHeaders"]
);

chrome.webRequest.onCompleted.addListener(
  (details) => {
    if (!isValidHttpOrFtpUrl(details.url)) return;
    const entry = getOrCreateRequestEntry(details);
    entry.statusCode = details.statusCode || entry.statusCode;
    if (details.responseHeaders) {
      const respHeaders = parseHeadersToObject(details.responseHeaders);
      for (const key of ["content-type", "content-disposition", "content-length", "accept-ranges", "content-range"]) {
        if (respHeaders[key] !== undefined) {
          entry.responseHeaders[key] = respHeaders[key];
        }
      }
    }
    setBoundedMap(urlRequestCache, details.url, entry);
    maybeSniffMedia(details, entry);
  },
  { urls: ["<all_urls>"] },
  ["responseHeaders", "extraHeaders"]
);

function buildForwardHeaders(reqHeaders) {
  const out = {};
  if (!reqHeaders) return out;
  if (reqHeaders.referer) out["Referer"] = reqHeaders.referer;
  if (reqHeaders["user-agent"]) out["User-Agent"] = reqHeaders["user-agent"];
  if (reqHeaders.authorization) out["Authorization"] = reqHeaders.authorization;
  if (reqHeaders.origin) out["Origin"] = reqHeaders.origin;
  return out;
}

function maybeSniffMedia(details, entry) {
  const tabId = details.tabId;
  if (typeof tabId !== "number" || tabId < 0) return;
  const url = details.url;
  if (!/^https?:\/\//i.test(url)) return;
  if (entry.statusCode >= 400) return;
  if (isAdOrTrackerUrl(url)) return;

  const ext = getUrlExtension(url);
  const rawMime = (entry.responseHeaders["content-type"] || "").split(";")[0].trim().toLowerCase();
  const isMediaExt = MEDIA_EXTENSIONS.has(ext);
  const isMediaMime =
    rawMime.startsWith("video/") ||
    rawMime.startsWith("audio/") ||
    MANIFEST_MIMES.has(rawMime);

  if (!isMediaExt && !isMediaMime) return;

  // Avoid treating raw HLS/DASH transport segments as standalone videos when sniffed via XHR/fetch
  if (!isMediaExt && (rawMime === "video/mp2t" || rawMime === "video/iso.segment")) return;

  const isManifest = MANIFEST_EXTENSIONS.has(ext) || MANIFEST_MIMES.has(rawMime);
  const contentLength = parseInt(entry.responseHeaders["content-length"] || "0", 10) || 0;
  const rangeSpan = parseContentRangeSpan(entry.responseHeaders["content-range"] || "");

  if (!isManifest) {
    if (contentLength > 0 && contentLength < TINY_MEDIA_PROBE_BYTES) return;
    if (rangeSpan > 0 && rangeSpan < TINY_MEDIA_PROBE_BYTES) return;
  }

  let list = tabMedia.get(tabId);
  if (!list) {
    list = [];
    tabMedia.set(tabId, list);
  }

  const existing = list.find((m) => m.url === url);
  if (existing) {
    if (contentLength > 0 && !existing.contentLength) {
      existing.contentLength = contentLength;
      notifyTabMediaUpdated(tabId);
    }
    return;
  }

  const streamType = isManifest
    ? (ext === "mpd" || rawMime.includes("dash") ? "dash" : "hls")
    : "direct";

  const mediaItem = {
    id: hashString(url),
    url,
    tabId,
    filename: inferMediaFilename(url, entry.responseHeaders["content-disposition"], rawMime),
    mimeType: rawMime,
    ext,
    streamType,
    contentLength,
    referer: entry.requestHeaders.referer || details.initiator || "",
    userAgent: entry.requestHeaders["user-agent"] || "",
    authorization: entry.requestHeaders.authorization || "",
    origin: entry.requestHeaders.origin || "",
    pageUrl: "",
    variants: [],
    drmProtected: false,
    detectedAt: Date.now(),
  };

  if (list.length >= MAX_TAB_MEDIA) {
    list.shift();
  }
  list.push(mediaItem);
  notifyTabMediaUpdated(tabId);

  if (isManifest) {
    const inspectKey = `${tabId}:${url}`;
    if (!inspectedManifests.has(inspectKey)) {
      setBoundedMap(inspectedManifests, inspectKey, Date.now(), 200);
      inspectManifestVariants(tabId, mediaItem, entry).catch(() => {});
    }
  }
}

async function inspectManifestVariants(tabId, mediaItem, entry) {
  let pageUrl = mediaItem.referer;
  try {
    const tab = await chrome.tabs.get(tabId);
    if (tab?.url) pageUrl = tab.url;
  } catch {
    // ignore
  }
  mediaItem.pageUrl = pageUrl || mediaItem.referer;

  const cookies = (await collectCookiesForUrls([mediaItem.url, pageUrl])) || entry.requestHeaders.cookie || "";
  const headers = buildForwardHeaders(entry.requestHeaders);

  try {
    const res = await sendToFluxGet(
      "inspect_media",
      {
        url: mediaItem.url,
        headers,
        cookies,
        referer: mediaItem.referer || pageUrl || "",
        user_agent: mediaItem.userAgent || navigator.userAgent,
        page_url: pageUrl || "",
      },
      { timeoutMs: 12000 }
    );

    if (!res || typeof res !== "object") return;
    if (res.drm || res.drm_protected) {
      mediaItem.drmProtected = true;
      return;
    }

    const rawVariants = Array.isArray(res.variants) ? res.variants : [];
    const safeVariants = rawVariants
      .filter((v) => v && v.url && !v.drm && !v.drm_protected)
      .map((v) => ({
        id: v.id || hashString(v.url),
        streamType: v.stream_type || mediaItem.streamType,
        url: v.url,
        audioUrl: v.audio_url || "",
        label: v.label || v.resolution || "Stream",
        resolution: v.resolution || (v.height ? `${v.height}p` : ""),
        width: v.width || 0,
        height: v.height || 0,
        bandwidth: v.bandwidth || 0,
        codecs: v.codecs || "",
        mimeType: v.mime_type || mediaItem.mimeType,
        hasVideo: v.has_video !== false,
        hasAudio: v.has_audio !== false,
        duration: v.duration || 0,
        estimatedBytes: v.estimated_bytes || 0,
      }));

    if (safeVariants.length > 0) {
      mediaItem.variants = safeVariants;
      notifyTabMediaUpdated(tabId);
    }
  } catch (err) {
    const msg = String(err?.message || "");
    if (/drm|widevine|playready|fairplay|encrypted/i.test(msg)) {
      mediaItem.drmProtected = true;
    }
  }
}

function notifyTabMediaUpdated(tabId) {
  const media = tabMedia.get(tabId) || [];
  chrome.tabs.sendMessage(tabId, { type: "TAB_MEDIA_UPDATED", media }).catch(() => {});
}

// Clear tab-specific media when navigating top-level page or closing tab
chrome.tabs.onRemoved.addListener((tabId) => {
  tabMedia.delete(tabId);
  tabAltState.delete(tabId);
});

chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  if (changeInfo.url) {
    tabMedia.delete(tabId);
  }
});

// ---- Download Interception ----

function isAltBypassCurrentlyActive() {
  if (altBypassActive) return true;
  for (const active of tabAltState.values()) {
    if (active) return true;
  }
  return false;
}

function findCachedRequestForDownload(item) {
  if (item.finalUrl && urlRequestCache.has(item.finalUrl)) {
    return urlRequestCache.get(item.finalUrl);
  }
  if (item.url && urlRequestCache.has(item.url)) {
    return urlRequestCache.get(item.url);
  }
  return null;
}

function isLiveNewBrowserDownload(item, nowMs = Date.now(), workerStartMs = WORKER_STARTED_AT_MS) {
  if (!item) return false;
  if (item.state !== "in_progress") return false;
  if (item.endTime || item.error) return false;
  if (item.byExtensionId && item.byExtensionId !== chrome.runtime?.id) return false;
  if (item.startTime) {
    const startMs = Date.parse(item.startTime);
    if (Number.isFinite(startMs)) {
      if (nowMs - startMs > LIVE_DOWNLOAD_MAX_AGE_MS) return false;
      if (startMs < workerStartMs - 5000) return false;
    }
  }
  return true;
}

function shouldInterceptDownload(item, cachedReq) {
  if (!isLiveNewBrowserDownload(item)) return false;
  if (!settings.enabled) return false;
  if (isAltBypassCurrentlyActive()) return false;
  if (item.byExtensionId && item.byExtensionId === chrome.runtime.id) return false;

  const targetUrl = item.finalUrl || item.url || "";
  if (!isValidHttpOrFtpUrl(targetUrl)) return false;
  if (isHostDisabled(targetUrl, item.referrer)) return false;

  const cdHeader = cachedReq?.responseHeaders?.["content-disposition"] || "";
  const isAttachment = /\battachment\b/i.test(cdHeader);
  const minBytes = (Number(settings.minCaptureSizeKb ?? 256) || 0) * 1024;
  const cachedLen = parseInt(cachedReq?.responseHeaders?.["content-length"] || "-1", 10);
  const sizeHint = item.fileSize > 0 ? item.fileSize : (Number.isFinite(cachedLen) ? cachedLen : -1);
  if (!isAttachment && minBytes > 0 && sizeHint > 0 && sizeHint < minBytes) {
    return false;
  }

  if (isAttachment) {
    return true;
  }

  const monitoredSet = new Set(settings.monitoredExtensions || DEFAULT_MONITORED_EXTENSIONS);
  const candidateExts = [
    getFilenameExtension(item.filename),
    getFilenameExtension(parseContentDispositionFilename(cdHeader)),
    getUrlExtension(item.finalUrl || ""),
    getUrlExtension(item.url || ""),
  ].filter(Boolean);

  if (candidateExts.some((ext) => monitoredSet.has(ext))) {
    return true;
  }

  const mime = (item.mime || cachedReq?.responseHeaders?.["content-type"] || "")
    .split(";")[0]
    .trim()
    .toLowerCase();

  if (mime) {
    if (mime.startsWith("video/") || mime.startsWith("audio/") || MONITORED_MIMES.has(mime)) {
      return true;
    }
  }

  return false;
}

async function maybeCleanupDownloadTab(item, cachedReq) {
  const urlsToMatch = new Set(
    [item.url, item.finalUrl, cachedReq?.initialUrl].filter(Boolean)
  );
  const capturedUrl = chrome.runtime.getURL("captured.html?back=1");

  const isBlankOrDownloadTab = (tab) => {
    if (!tab || typeof tab.id !== "number") return false;
    const tUrl = tab.url || "";
    const pUrl = tab.pendingUrl || "";
    if (urlsToMatch.has(tUrl) || urlsToMatch.has(pUrl)) return true;
    if ((tUrl === "about:blank" || tUrl === "") && tab.openerTabId !== undefined) {
      return pUrl === "" || urlsToMatch.has(pUrl);
    }
    return false;
  };

  try {
    if (cachedReq && typeof cachedReq.tabId === "number" && cachedReq.tabId >= 0) {
      const tab = await chrome.tabs.get(cachedReq.tabId).catch(() => null);
      if (isBlankOrDownloadTab(tab)) {
        await chrome.tabs.update(tab.id, { url: capturedUrl }).catch(() => {});
        return;
      }
    }
    const [activeTab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
    if (isBlankOrDownloadTab(activeTab)) {
      await chrome.tabs.update(activeTab.id, { url: capturedUrl }).catch(() => {});
    }
  } catch {
    // ignore tab cleanup errors
  }
}

async function getLiveRefreshMode() {
  try {
    const res = await sendToFluxGet("get_refresh_mode", {}, { timeoutMs: 1200 });
    if (res && typeof res === "object") {
      cachedRefreshMode = {
        armed: Boolean(res.armed),
        download_id: res.download_id || "",
      };
      return cachedRefreshMode;
    }
  } catch {
    // ignore
  }
  return cachedRefreshMode;
}

async function handleInterceptedDownload(item, cachedReq) {
  const targetUrl = item.finalUrl || item.url;
  const cdHeader = cachedReq?.responseHeaders?.["content-disposition"] || "";
  const cdFilename = parseContentDispositionFilename(cdHeader);
  const explicitFilename = item.filename ? item.filename.split(/[\\/]/).pop() : cdFilename;
  const cachedMime = (cachedReq?.responseHeaders?.["content-type"] || "").split(";")[0].trim();
  const mimeType = item.mime || cachedMime || "";
  const cachedLength = parseInt(cachedReq?.responseHeaders?.["content-length"] || "-1", 10);
  const totalBytes = item.fileSize > 0 ? item.fileSize : (Number.isFinite(cachedLength) ? cachedLength : -1);

  const cookies =
    (await collectCookiesForUrls([item.finalUrl, item.url, cachedReq?.initialUrl])) ||
    cachedReq?.requestHeaders?.cookie ||
    "";

  const referer = cachedReq?.requestHeaders?.referer || item.referrer || "";
  const userAgent = cachedReq?.requestHeaders?.["user-agent"] || navigator.userAgent || "FluxGet/1.0";
  const headers = buildForwardHeaders(cachedReq?.requestHeaders);
  if (referer && !headers["Referer"]) headers["Referer"] = referer;
  if (userAgent && !headers["User-Agent"]) headers["User-Agent"] = userAgent;

  let pageUrl = referer;
  if (cachedReq && typeof cachedReq.tabId === "number" && cachedReq.tabId >= 0) {
    try {
      const tab = await chrome.tabs.get(cachedReq.tabId);
      if (tab?.url && isValidHttpOrFtpUrl(tab.url)) {
        pageUrl = tab.url;
      }
    } catch {
      // ignore
    }
  }

  // Check if FluxGet is armed to refresh an expired download URL
  const refreshMode = await getLiveRefreshMode();
  if (refreshMode?.armed && refreshMode?.download_id) {
    try {
      const refreshRes = await sendToFluxGet("refresh_url", {
        download_id: refreshMode.download_id,
        url: cachedReq?.initialUrl || item.url,
        final_url: targetUrl,
        referer,
        page_url: pageUrl || referer,
        cookies,
        user_agent: userAgent,
        headers,
        method: cachedReq?.method || "GET",
        post_body_b64: cachedReq?.postBodyB64 || "",
      });
      if (refreshRes && (refreshRes.accepted || refreshRes.ok || refreshRes.refreshed || refreshRes.id)) {
        cachedRefreshMode = { armed: false, download_id: "" };
        await chrome.downloads.cancel(item.id).catch(() => {});
        await chrome.downloads.erase({ id: item.id }).catch(() => {});
        await maybeCleanupDownloadTab(item, cachedReq);
        showNotification("FluxGet", "Updated download link for expired download.");
        return;
      }
    } catch {
      // Fall through or resume if refresh failed
    }
  }

  const payload = {
    url: cachedReq?.initialUrl || item.url,
    final_url: targetUrl,
    filename: explicitFilename || "",
    mime_type: mimeType,
    total_bytes: totalBytes,
    referer,
    page_url: pageUrl || "",
    cookies,
    user_agent: userAgent,
    headers,
    method: cachedReq?.method || "GET",
    post_body_b64: cachedReq?.postBodyB64 || "",
    source: "browser_intercept",
    confirm_dialog: true,
  };

  try {
    const res = await sendToFluxGet("intercept_download", payload, { timeoutMs: 2200 });
    if (res && res.accepted === true) {
      await chrome.downloads.cancel(item.id).catch(() => {});
      await chrome.downloads.erase({ id: item.id }).catch(() => {});
      await maybeCleanupDownloadTab(item, cachedReq);
      updateBadgeState().catch(() => {});
      const labelName = res.download?.filename || explicitFilename || "download";
      showNotification("FluxGet · Captured", `${labelName} opened in FluxGet`);
      return;
    }
  } catch {
    showNotification("FluxGet", "FluxGet isn't running. Chrome is downloading this one.");
  }

  await chrome.downloads.resume(item.id).catch(() => {});
}

chrome.downloads.onCreated.addListener(async (item) => {
  if (!item || item.state !== "in_progress") return;
  await ensureSettingsLoaded();
  if (handledDownloadIds.has(item.id)) return;
  const cachedReq = findCachedRequestForDownload(item);
  if (!shouldInterceptDownload(item, cachedReq)) return;

  handledDownloadIds.add(item.id);
  setTimeout(() => handledDownloadIds.delete(item.id), 60000);
  await chrome.downloads.pause(item.id).catch(() => {});
  await handleInterceptedDownload(item, cachedReq);
});

chrome.downloads.onDeterminingFilename.addListener((item, suggest) => {
  if (handledDownloadIds.has(item.id)) {
    suggest();
    return false;
  }

  const runAsync = async () => {
    await ensureSettingsLoaded();
    if (handledDownloadIds.has(item.id)) {
      suggest();
      return;
    }
    const cachedReq = findCachedRequestForDownload(item);
    if (!shouldInterceptDownload(item, cachedReq)) {
      suggest();
      return;
    }

    handledDownloadIds.add(item.id);
    setTimeout(() => handledDownloadIds.delete(item.id), 60000);
    await chrome.downloads.pause(item.id).catch(() => {});
    await handleInterceptedDownload(item, cachedReq);
    suggest();
  };

  runAsync().catch(() => {
    try {
      suggest();
    } catch {
      // ignore
    }
  });
  return true;
});

// ---- Context Menus ----

let allLinksSession = { pageUrl: "", pageTitle: "", links: [] };
let lastActiveCount = 0;

async function updateBadgeState(explicitTabId = null) {
  await ensureSettingsLoaded();
  try {
    let tabId = explicitTabId;
    let tabUrl = "";
    if (typeof tabId !== "number") {
      const [activeTab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
      tabId = activeTab?.id;
      tabUrl = activeTab?.url || "";
    } else {
      const t = await chrome.tabs.get(tabId).catch(() => null);
      tabUrl = t?.url || "";
    }
    const host = getHostname(tabUrl);
    if (!settings.enabled) {
      chrome.action.setBadgeText({ text: "OFF" });
      chrome.action.setBadgeBackgroundColor({ color: "#767676" });
      chrome.action.setTitle({ title: "FluxGet · Capture off" });
      return;
    }
    if (host && (settings.disabledHosts || []).includes(host)) {
      chrome.action.setBadgeText({ text: "off" });
      chrome.action.setBadgeBackgroundColor({ color: "#767676" });
      chrome.action.setTitle({ title: `FluxGet · Disabled on ${host}` });
      return;
    }
    const mediaList = typeof tabId === "number" ? (tabMedia.get(tabId) || []) : [];
    if (lastActiveCount > 0) {
      chrome.action.setBadgeText({ text: lastActiveCount > 9 ? "9+" : String(lastActiveCount) });
      chrome.action.setBadgeBackgroundColor({ color: "#C2410C" });
      chrome.action.setTitle({ title: `FluxGet · Connected · ${lastActiveCount} downloading` });
    } else if (mediaList.length > 0) {
      chrome.action.setBadgeText({ text: mediaList.length > 9 ? "9+" : String(mediaList.length) });
      chrome.action.setBadgeBackgroundColor({ color: "#C2410C" });
      chrome.action.setTitle({ title: `FluxGet · ${mediaList.length} media stream(s) on this page` });
    } else if (!nativeState.connected && !httpState.connected) {
      chrome.action.setBadgeText({ text: "!" });
      chrome.action.setBadgeBackgroundColor({ color: "#767676" });
      chrome.action.setTitle({ title: "FluxGet · App not running" });
    } else {
      chrome.action.setBadgeText({ text: "" });
      chrome.action.setTitle({ title: "FluxGet · Connected" });
    }
  } catch {
    // ignore
  }
}

function registerContextMenus() {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({
      id: "fluxget-download-link",
      title: "Download with FluxGet",
      contexts: ["link"],
    });
    chrome.contextMenus.create({
      id: "fluxget-download-video",
      title: "Download this video with FluxGet",
      contexts: ["video", "audio"],
    });
    chrome.contextMenus.create({
      id: "fluxget-download-image",
      title: "Download this image with FluxGet",
      contexts: ["image"],
    });
    chrome.contextMenus.create({
      id: "fluxget-download-selection",
      title: "Download selected links with FluxGet",
      contexts: ["selection"],
    });
    chrome.contextMenus.create({
      id: "fluxget-download-all",
      title: "Download all links with FluxGet",
      contexts: ["page", "frame"],
    });
  });
}

chrome.runtime.onInstalled.addListener(async () => {
  const existing = await chrome.storage.local.get(null);
  const toSet = {};
  for (const [k, v] of Object.entries(DEFAULT_SETTINGS)) {
    if (existing[k] === undefined) {
      toSet[k] = v;
    }
  }
  if (Object.keys(toSet).length > 0) {
    await chrome.storage.local.set(toSet);
  }
  await ensureSettingsLoaded();
  registerContextMenus();
});

chrome.runtime.onStartup.addListener(() => {
  ensureSettingsLoaded();
  registerContextMenus();
});

async function sendSingleUrlToFluxGet(url, pageUrl = "", filename = "", extra = {}) {
  if (!isValidHttpOrFtpUrl(url)) {
    throw new Error("Only HTTP/HTTPS/FTP URLs are supported");
  }
  const cookies = await collectCookiesForUrls([url, pageUrl]);
  const cachedReq = urlRequestCache.get(url);
  const headers = buildForwardHeaders(cachedReq?.requestHeaders);
  if (pageUrl && !headers["Referer"]) headers["Referer"] = pageUrl;
  const userAgent = headers["User-Agent"] || navigator.userAgent || "FluxGet/1.0";
  if (!headers["User-Agent"]) headers["User-Agent"] = userAgent;

  const payload = {
    url,
    final_url: url,
    filename: filename || "",
    referer: pageUrl || "",
    page_url: pageUrl || "",
    cookies: cookies || cachedReq?.requestHeaders?.cookie || "",
    user_agent: userAgent,
    headers,
    stream_type: extra.streamType || "direct",
    stream_meta: extra.streamMeta || {},
    mime_type: extra.mimeType || "",
    source: extra.source || "extension",
  };

  return sendToFluxGet("add_download", payload);
}

async function scrapeAndBatchTabLinks(tabId, selectionOnly = false, frameId = undefined) {
  const tab = await chrome.tabs.get(tabId);
  const pageUrl = tab?.url || "";
  const msgOpts = typeof frameId === "number" ? { frameId } : undefined;

  let scraped = null;
  try {
    scraped = await chrome.tabs.sendMessage(tabId, { type: "SCRAPE_LINKS", selectionOnly }, msgOpts);
  } catch {
    // Fallback if tab was open before extension install/reload
    await chrome.scripting.executeScript({
      target: { tabId },
      files: ["content.js"],
    });
    scraped = await chrome.tabs.sendMessage(tabId, { type: "SCRAPE_LINKS", selectionOnly }, msgOpts);
  }

  const links = Array.isArray(scraped?.links) ? scraped.links : [];
  const validLinks = links.filter((l) => l && isValidHttpOrFtpUrl(l.url));
  if (validLinks.length === 0) {
    return { sent: 0, links: [] };
  }

  const cookies = await collectCookiesForUrls([pageUrl]);
  const userAgent = navigator.userAgent || "FluxGet/1.0";
  const items = validLinks.map((l) => ({
    url: l.url,
    filename: l.filename || "",
    referer: pageUrl,
    page_url: pageUrl,
    cookies,
    user_agent: userAgent,
    headers: pageUrl ? { Referer: pageUrl, "User-Agent": userAgent } : { "User-Agent": userAgent },
    meta: { text: l.text || "", tag: l.tag || "" },
  }));

  const res = await sendToFluxGet("batch_downloads", {
    items,
    page_url: pageUrl,
    referer: pageUrl,
    cookies,
    user_agent: userAgent,
  });

  return { sent: items.length, result: res };
}

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  await ensureSettingsLoaded();
  if (
    info.menuItemId === "fluxget-download-link" ||
    info.menuItemId === "fluxget-download-video" ||
    info.menuItemId === "fluxget-download-image"
  ) {
    const targetUrl = info.linkUrl || info.srcUrl || info.pageUrl;
    const pageUrl = info.pageUrl || tab?.url || "";
    try {
      await sendSingleUrlToFluxGet(targetUrl, pageUrl, "", { source: "browser_intercept", confirmDialog: true });
    } catch (err) {
      showNotification("FluxGet", err?.message || "FluxGet isn't running.");
    }
    return;
  }

  if (
    (info.menuItemId === "fluxget-download-all" || info.menuItemId === "fluxget-download-selection") &&
    tab?.id !== undefined
  ) {
    const selectionOnly = info.menuItemId === "fluxget-download-selection";
    if (!selectionOnly) {
      await openAllLinksPopupForTab(tab.id, info.frameId).catch(() => {});
      return;
    }
    try {
      const outcome = await scrapeAndBatchTabLinks(tab.id, true, info.frameId);
      if (outcome.sent === 0) {
        showNotification("FluxGet", "No downloadable links found.");
      } else {
        showNotification("FluxGet", `Sent ${outcome.sent} link(s) to FluxGet.`);
      }
    } catch (err) {
      showNotification("FluxGet Error", err?.message || "Failed to send batch links to FluxGet.");
    }
  }
});

async function openAllLinksPopupForTab(tabId, frameId = undefined) {
  const tab = await chrome.tabs.get(tabId);
  const pageUrl = tab?.url || "";
  const pageTitle = tab?.title || pageUrl;
  const msgOpts = typeof frameId === "number" ? { frameId } : undefined;
  let scraped = null;
  try {
    scraped = await chrome.tabs.sendMessage(tabId, { type: "SCRAPE_LINKS", selectionOnly: false }, msgOpts);
  } catch {
    await chrome.scripting.executeScript({ target: { tabId }, files: ["content.js"] }).catch(() => {});
    scraped = await chrome.tabs.sendMessage(tabId, { type: "SCRAPE_LINKS", selectionOnly: false }, msgOpts).catch(() => null);
  }
  const links = Array.isArray(scraped?.links) ? scraped.links.filter((l) => l && isValidHttpOrFtpUrl(l.url)) : [];
  allLinksSession = { pageUrl, pageTitle, links };
  await chrome.windows.create({
    url: chrome.runtime.getURL("all_links.html"),
    type: "popup",
    width: 760,
    height: 560,
  });
}

// ---- Extension Message Bus (content.js, popup.js, captured.js) ----

async function probeConnections() {
  await ensureSettingsLoaded();
  let nativeOk = false;
  let httpOk = false;
  let version = "";
  let healthData = null;

  try {
    healthData = await sendViaNative("health", {}, 2000);
    nativeOk = true;
    nativeState.connected = true;
    nativeState.lastError = "";
    version = healthData?.version || "";
  } catch (err) {
    nativeOk = false;
    nativeState.connected = false;
    nativeState.lastError = err?.message || "Native host unavailable";
  }

  try {
    const h = await sendViaHttp("health", {}, 2500);
    httpOk = true;
    if (!version && h?.version) version = h.version;
    if (!healthData) healthData = h;
  } catch {
    httpOk = false;
  }

  return {
    nativeConnected: nativeOk,
    nativeError: nativeState.lastError,
    httpConnected: httpOk,
    httpError: httpState.lastError,
    authError: httpState.authError,
    version: version || httpState.version || "",
    health: healthData,
  };
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message || typeof message !== "object") return false;

  const handleAsync = async () => {
    await ensureSettingsLoaded();

    switch (message.type) {
      case "MODIFIER_STATE": {
        const alt = Boolean(message.alt);
        altBypassActive = alt;
        if (typeof sender?.tab?.id === "number") {
          if (alt) {
            tabAltState.set(sender.tab.id, true);
          } else {
            tabAltState.delete(sender.tab.id);
          }
        }
        return { ok: true };
      }

      case "GET_TAB_MEDIA": {
        const tabId = typeof message.tabId === "number" ? message.tabId : sender?.tab?.id;
        return { media: (typeof tabId === "number" ? tabMedia.get(tabId) : []) || [] };
      }

      case "DOWNLOAD_MEDIA_ITEM": {
        const item = message.item || {};
        const pageUrl = item.pageUrl || sender?.tab?.url || "";
        const streamMeta = {};
        if (item.audioUrl) streamMeta.audio_url = item.audioUrl;
        if (item.resolution) streamMeta.resolution = item.resolution;
        if (item.codecs) streamMeta.codecs = item.codecs;
        if (item.bandwidth) streamMeta.bandwidth = item.bandwidth;

        const res = await sendSingleUrlToFluxGet(
          item.url,
          pageUrl,
          item.filename || "",
          {
            streamType: item.streamType || "direct",
            streamMeta,
            mimeType: item.mimeType || "",
            source: "media_overlay",
          }
        );
        return { ok: true, result: res };
      }

      case "CLOSE_CURRENT_TAB": {
        if (typeof sender?.tab?.id === "number") {
          await chrome.tabs.remove(sender.tab.id).catch(() => {});
        }
        return { ok: true };
      }

      case "GET_STATUS": {
        const [activeTab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
        const tabId = activeTab?.id;
        const activeHost = getHostname(activeTab?.url || "");
        const conn = await probeConnections();
        let downloads = [];
        let desktopTheme = "obsidian";
        if (conn.nativeConnected || conn.httpConnected) {
          try {
            const [dlRes, cfgRes] = await Promise.all([
              sendToFluxGet("list_downloads", {}, { timeoutMs: 2500 }),
              sendToFluxGet("get_settings", {}, { timeoutMs: 2000 }).catch(() => null),
            ]);
            downloads = Array.isArray(dlRes?.downloads) ? dlRes.downloads : [];
            if (cfgRes?.settings?.theme) {
              desktopTheme = String(cfgRes.settings.theme);
              chrome.storage.local.set({ desktopTheme }).catch(() => {});
            }
            lastActiveCount = downloads.filter((d) => ["queued", "probing", "downloading", "merging", "muxing"].includes(d.status)).length;
          } catch {
            downloads = [];
          }
        } else {
          const cached = await chrome.storage.local.get({ desktopTheme: "obsidian" }).catch(() => ({ desktopTheme: "obsidian" }));
          desktopTheme = cached.desktopTheme || "obsidian";
        }
        updateBadgeState(tabId).catch(() => {});
        return {
          ...conn,
          desktopTheme,
          settings: { ...settings },
          activeTabId: tabId,
          activeTabUrl: activeTab?.url || "",
          activeHost,
          isHostDisabled: Boolean(activeHost && settings.disabledHosts.includes(activeHost)),
          media: (typeof tabId === "number" ? tabMedia.get(tabId) : []) || [],
          downloads,
        };
      }

      case "GET_ACTIVE_DOWNLOADS": {
        try {
          const dlRes = await sendToFluxGet("list_downloads", {}, { timeoutMs: 2500 });
          const downloads = Array.isArray(dlRes?.downloads) ? dlRes.downloads : [];
          lastActiveCount = downloads.filter((d) => ["queued", "probing", "downloading", "merging", "muxing"].includes(d.status)).length;
          updateBadgeState().catch(() => {});
          return { ok: true, downloads };
        } catch (err) {
          return { ok: false, downloads: [], error: err?.message || "Unreachable" };
        }
      }

      case "CONTROL_DOWNLOAD": {
        const act = String(message.control || "");
        const dlId = String(message.downloadId || "");
        if (act === "pause") return await sendToFluxGet("pause_download", { download_id: dlId });
        if (act === "resume") return await sendToFluxGet("resume_download", { download_id: dlId });
        if (act === "pause_all") return await sendToFluxGet("pause_all", {});
        if (act === "open_file") return await sendToFluxGet("open_file", { download_id: dlId });
        if (act === "show_in_folder") return await sendToFluxGet("show_in_folder", { download_id: dlId });
        if (act === "open_app") return await sendToFluxGet("show_window", {});
        return { ok: false, error: `Unknown control: ${act}` };
      }

      case "START_FLUXGET_APP": {
        return await probeConnections();
      }

      case "OPEN_ALL_LINKS_WINDOW": {
        const [activeTab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
        if (!activeTab?.id) throw new Error("No active tab");
        await openAllLinksPopupForTab(activeTab.id);
        return { ok: true };
      }

      case "GET_ALL_LINKS_SESSION": {
        return {
          ok: true,
          pageUrl: allLinksSession.pageUrl,
          pageTitle: allLinksSession.pageTitle,
          links: allLinksSession.links,
        };
      }

      case "SEND_BATCH_LINKS": {
        const items = Array.isArray(message.items) ? message.items : [];
        if (items.length === 0) return { ok: true, count: 0 };
        const res = await sendToFluxGet("batch_downloads", {
          items,
          category: message.category || "",
          queue_id: message.queue_id || "",
          auto_start: true,
        });
        return { ok: true, count: res?.count || items.length };
      }

      case "CHECK_CONNECTION": {
        return await probeConnections();
      }

      case "UPDATE_SETTINGS": {
        const patch = message.settings || {};
        const merged = normalizeSettings({ ...settings, ...patch });
        await chrome.storage.local.set(merged);
        settings = merged;
        return { ok: true, settings: { ...settings } };
      }

      case "SCRAPE_ACTIVE_TAB_LINKS": {
        const [activeTab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
        if (!activeTab?.id) {
          throw new Error("No active tab available");
        }
        return await scrapeAndBatchTabLinks(activeTab.id, Boolean(message.selectionOnly));
      }

      default:
        return { ok: false, error: `Unknown message type: ${message.type}` };
    }
  };

  handleAsync()
    .then((res) => sendResponse(res))
    .catch((err) => sendResponse({ ok: false, error: err?.message || String(err) }));

  return true;
});
