/**
 * FluxGet Content Script
 * - Alt-key bypass modifier tracking
 * - Closed Shadow-DOM In-Page Video Bar (Spec §10.4): 28px pill, draggable, auto-fade
 * - Page & selection link scraper
 */
(() => {
  if (window.__fluxgetInjected) return;
  window.__fluxgetInjected = true;

  // ---- Alt-Key Bypass Tracking ----
  let lastAltState = false;
  function pushAltState(nextAlt) {
    const normalized = Boolean(nextAlt);
    if (normalized === lastAltState) return;
    lastAltState = normalized;
    try {
      chrome.runtime.sendMessage({ type: "MODIFIER_STATE", alt: normalized }).catch(() => {});
    } catch {
      // ignore
    }
  }
  window.addEventListener("keydown", (e) => { if (e.key === "Alt" || e.altKey) pushAltState(true); }, true);
  window.addEventListener("keyup", (e) => { if (e.key === "Alt" || !e.altKey) pushAltState(false); }, true);
  window.addEventListener("blur", () => pushAltState(false), true);
  document.addEventListener("visibilitychange", () => { if (document.hidden) pushAltState(false); });

  const HTTP_FTP_RE = /^(https?|ftps?):\/\//i;
  const URL_IN_TEXT_RE = /\b(?:https?|ftps?):\/\/[^\s<>"'`)\]]+/gi;
  const host = (location.hostname || "").toLowerCase();

  function resolveAbsoluteUrl(rawUrl) {
    if (!rawUrl || typeof rawUrl !== "string") return "";
    try {
      const abs = new URL(rawUrl.trim(), document.baseURI).href;
      return HTTP_FTP_RE.test(abs) ? abs : "";
    } catch {
      return "";
    }
  }

  function inferFilenameFromUrl(url) {
    try {
      const u = new URL(url);
      return decodeURIComponent(u.pathname.split("/").filter(Boolean).pop() || "") || u.hostname;
    } catch {
      return "";
    }
  }

  function formatBytes(bytes) {
    if (!bytes || bytes <= 0) return "";
    const units = ["B", "KB", "MB", "GB"];
    let v = bytes;
    let i = 0;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return `${v >= 10 || i === 0 ? v.toFixed(0) : v.toFixed(1)} ${units[i]}`;
  }

  function formatBitrate(bps) {
    if (!bps || bps <= 0) return "";
    return bps >= 1_000_000 ? `${(bps / 1_000_000).toFixed(1)} Mbps` : `${Math.round(bps / 1000)} kbps`;
  }

  // ---- Media & Spec §10.4 In-Page Video Bar ----
  let sniffedMedia = [];
  let extSettings = { showVideoBar: true, hiddenVideoHosts: [] };
  let dragOffset = { dx: 0, dy: 0 };
  let activeTargetEl = null;
  let dropdownOpen = false;
  let closeMenuOpen = false;
  let dismissedForPage = false;
  let pillVisibleByPointer = true;
  let fadeTimer = null;
  let rafPending = false;

  let overlayHost = null;
  let shadowRoot = null;
  let wrapEl = null;
  let pillButton = null;
  let pillLabel = null;
  let dropdownEl = null;
  let closeMenuEl = null;

  try {
    chrome.storage.local.get({ showVideoBar: true, hiddenVideoHosts: [], [`videoBarPos:${host}`]: null }, (res) => {
      extSettings.showVideoBar = res.showVideoBar !== false;
      extSettings.hiddenVideoHosts = Array.isArray(res.hiddenVideoHosts) ? res.hiddenVideoHosts : [];
      if (res[`videoBarPos:${host}`]) dragOffset = res[`videoBarPos:${host}`];
    });
  } catch {
    // ignore
  }

  function isElementEligible(el) {
    if (!el || !el.isConnected) return false;
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden" || parseFloat(style.opacity || "1") <= 0.05) return false;
    const rect = el.getBoundingClientRect();
    if (el.tagName === "VIDEO" && (rect.width < 120 || rect.height < 80)) return false;
    if (el.tagName === "AUDIO" && (rect.width < 80 || rect.height < 28)) return false;
    const vw = window.innerWidth || document.documentElement.clientWidth;
    const vh = window.innerHeight || document.documentElement.clientHeight;
    return !(rect.bottom <= 0 || rect.right <= 0 || rect.top >= vh || rect.left >= vw);
  }

  function collectDomMediaItems() {
    const items = [];
    const seen = new Set();
    for (const el of document.querySelectorAll("video, audio")) {
      const candidates = [];
      if (el.currentSrc) candidates.push(el.currentSrc);
      if (el.getAttribute("src")) candidates.push(el.getAttribute("src"));
      for (const s of el.querySelectorAll("source")) {
        if (s.src) candidates.push(s.src);
        else if (s.getAttribute("src")) candidates.push(s.getAttribute("src"));
      }
      for (const raw of candidates) {
        const abs = resolveAbsoluteUrl(raw);
        if (!abs || seen.has(abs)) continue;
        seen.add(abs);
        const isAudio = el.tagName === "AUDIO";
        const ext = (abs.split("?")[0].match(/\.([a-z0-9]{2,5})$/i)?.[1] || (isAudio ? "mp3" : "mp4")).toLowerCase();
        items.push({
          url: abs,
          filename: inferFilenameFromUrl(abs) || `video.${ext}`,
          streamType: ext === "m3u8" ? "hls" : (ext === "mpd" ? "dash" : "direct"),
          mimeType: isAudio ? "audio/mpeg" : "video/mp4",
          resolution: el.videoHeight ? `${el.videoHeight}p` : "",
          pageUrl: location.href,
          title: `${el.videoHeight ? `${el.videoHeight}p ` : ""}${ext.toUpperCase()}`,
          sub: inferFilenameFromUrl(abs),
        });
      }
    }
    return items;
  }

  function hasProtectedMedia() {
    return sniffedMedia.some((m) => m && m.drmProtected);
  }

  function buildMergedDownloadOptions() {
    const options = [];
    const seen = new Set();
    for (const item of sniffedMedia) {
      if (!item || item.drmProtected) continue;
      if (Array.isArray(item.variants) && item.variants.length > 0) {
        const sorted = [...item.variants].sort((a, b) => (b.height || 0) - (a.height || 0) || (b.bandwidth || 0) - (a.bandwidth || 0));
        for (const v of sorted) {
          const key = `${v.url}|${v.audioUrl || ""}`;
          if (seen.has(key)) continue;
          seen.add(key);
          const tag = (v.streamType || item.streamType || "hls").toUpperCase();
          const resPart = v.resolution || (v.height ? `${v.height}p` : (!v.hasVideo ? "Audio" : ""));
          options.push({
            url: v.url,
            audioUrl: v.audioUrl || "",
            filename: item.filename || inferFilenameFromUrl(v.url),
            streamType: v.streamType || item.streamType || "hls",
            mimeType: v.mimeType || item.mimeType || "",
            resolution: resPart,
            pageUrl: item.pageUrl || location.href,
            title: [resPart, tag].filter(Boolean).join(" · "),
            sub: formatBytes(v.estimatedBytes) || formatBitrate(v.bandwidth) || v.url,
          });
        }
      } else if (item.url && !seen.has(item.url)) {
        seen.add(item.url);
        const tag = (item.ext || item.streamType || "video").toUpperCase();
        options.push({
          url: item.url,
          audioUrl: "",
          filename: item.filename || inferFilenameFromUrl(item.url),
          streamType: item.streamType || "direct",
          mimeType: item.mimeType || "",
          pageUrl: item.pageUrl || location.href,
          title: `${tag} ${item.mimeType?.startsWith("audio/") ? "Audio" : "Video"}`,
          sub: formatBytes(item.contentLength) || item.url,
        });
      }
    }
    for (const d of collectDomMediaItems()) {
      if (!seen.has(d.url)) {
        seen.add(d.url);
        options.push(d);
      }
    }
    return options;
  }

  function scheduleFadeOut() {
    if (fadeTimer) clearTimeout(fadeTimer);
    fadeTimer = setTimeout(() => {
      if (!dropdownOpen && !closeMenuOpen && wrapEl && !wrapEl.matches(":hover")) {
        pillVisibleByPointer = false;
        if (wrapEl) wrapEl.classList.add("fg-faded");
      }
    }, 2500);
  }

  function bumpPointerActivity() {
    pillVisibleByPointer = true;
    if (wrapEl) wrapEl.classList.remove("fg-faded");
    scheduleFadeOut();
  }

  function ensureOverlayCreated() {
    if (overlayHost && shadowRoot) return;
    overlayHost = document.createElement("div");
    overlayHost.id = "fluxget-media-overlay-host";
    overlayHost.style.cssText = "position:fixed;top:0;left:0;width:0;height:0;z-index:2147483647;pointer-events:none;display:none;";
    shadowRoot = overlayHost.attachShadow({ mode: "closed" });

    const style = document.createElement("style");
    style.textContent = `
      :host { all: initial; }
      .fg-wrap {
        position: fixed;
        pointer-events: auto;
        font-family: "Segoe UI Variable Text", "Segoe UI", system-ui, sans-serif;
        font-size: 12px;
        line-height: 16px;
        color: #ffffff;
        user-select: none;
        display: flex;
        flex-direction: column;
        align-items: flex-end;
        gap: 6px;
        opacity: 1;
        transition: opacity 120ms ease-out;
      }
      .fg-wrap.fg-faded {
        opacity: 0.25;
        transition: opacity 200ms ease-out;
      }
      .fg-wrap:hover {
        opacity: 1;
      }
      .fg-pill {
        height: 30px;
        border-radius: 999px;
        background: rgba(16, 18, 26, 0.88);
        backdrop-filter: blur(12px);
        -webkit-backdrop-filter: blur(12px);
        border: 1px solid rgba(255, 255, 255, 0.14);
        box-shadow: 0 8px 24px rgba(0, 0, 0, 0.38);
        display: inline-flex;
        align-items: center;
        overflow: hidden;
      }
      .fg-btn {
        appearance: none;
        border: none;
        background: transparent;
        color: #F3F4F6;
        font-family: "Inter", "Segoe UI", system-ui, sans-serif;
        font-size: 12px;
        font-weight: 600;
        height: 30px;
        padding: 0 11px 0 12px;
        display: inline-flex;
        align-items: center;
        gap: 6px;
        cursor: grab;
        white-space: nowrap;
      }
      .fg-btn:focus-visible, .fg-close:focus-visible {
        outline: 2px solid #FF6B2C;
        outline-offset: -2px;
      }
      .fg-glyph {
        width: 14px;
        height: 14px;
        color: #FF6B2C;
        flex-shrink: 0;
      }
      .fg-close {
        appearance: none;
        border: none;
        border-left: 1px solid rgba(255, 255, 255, 0.12);
        background: transparent;
        color: rgba(255, 255, 255, 0.72);
        height: 28px;
        padding: 0 9px 0 7px;
        cursor: pointer;
        font-size: 12px;
      }
      .fg-close:hover { color: #ffffff; }
      .fg-pop {
        width: 280px;
        max-height: 240px;
        overflow-y: auto;
        background: rgba(24, 24, 24, 0.96);
        border: 1px solid rgba(255, 255, 255, 0.16);
        border-radius: 8px;
        box-shadow: 0 8px 24px rgba(0, 0, 0, 0.5);
        padding: 4px;
        display: none;
        flex-direction: column;
        gap: 2px;
      }
      .fg-pop.open { display: flex; }
      .fg-item {
        appearance: none;
        border: none;
        background: transparent;
        color: #ececec;
        padding: 7px 9px;
        border-radius: 4px;
        text-align: left;
        cursor: pointer;
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 8px;
        font-family: inherit;
        font-size: 12px;
      }
      .fg-item:hover, .fg-item:focus-visible {
        background: #3a2418;
        outline: none;
      }
      .fg-item-sub {
        color: #a8a8a8;
        font-size: 11px;
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
        max-width: 150px;
      }
      .fg-dl-accent {
        color: #FF7A3D;
        font-weight: 600;
        flex-shrink: 0;
      }
    `;

    wrapEl = document.createElement("div");
    wrapEl.className = "fg-wrap";

    const pill = document.createElement("div");
    pill.className = "fg-pill";

    pillButton = document.createElement("button");
    pillButton.type = "button";
    pillButton.className = "fg-btn";
    pillButton.setAttribute("aria-label", "Download this video with FluxGet");
    pillButton.innerHTML = `
      <svg class="fg-glyph" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
        <rect x="7" y="4" width="2" height="10"/>
        <rect x="10" y="7" width="2" height="7"/>
        <rect x="13" y="2" width="2" height="12"/>
        <rect x="16" y="5" width="2" height="9"/>
        <polygon points="6,14 19,14 12.5,21.5"/>
      </svg>
      <span class="fg-label">Download</span>
    `;
    pillLabel = pillButton.querySelector(".fg-label");

    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "fg-close";
    closeBtn.setAttribute("aria-label", "Hide video button options");
    closeBtn.textContent = "✕";

    pill.appendChild(pillButton);
    pill.appendChild(closeBtn);

    dropdownEl = document.createElement("div");
    dropdownEl.className = "fg-pop";
    closeMenuEl = document.createElement("div");
    closeMenuEl.className = "fg-pop";
    closeMenuEl.style.width = "170px";
    closeMenuEl.innerHTML = `
      <button type="button" class="fg-item" data-hide="site">Hide on this site</button>
      <button type="button" class="fg-item" data-hide="all">Hide everywhere</button>
    `;

    wrapEl.appendChild(pill);
    wrapEl.appendChild(dropdownEl);
    wrapEl.appendChild(closeMenuEl);
    shadowRoot.appendChild(style);
    shadowRoot.appendChild(wrapEl);

    // Drag-to-reposition remembered per hostname
    let dragging = false;
    let moved = false;
    let dragStart = { x: 0, y: 0, dx: 0, dy: 0 };
    pillButton.addEventListener("mousedown", (e) => {
      if (e.button !== 0) return;
      dragging = true;
      moved = false;
      dragStart = { x: e.clientX, y: e.clientY, dx: dragOffset.dx, dy: dragOffset.dy };
    });
    window.addEventListener("mousemove", (e) => {
      if (!dragging) return;
      const rx = e.clientX - dragStart.x;
      const ry = e.clientY - dragStart.y;
      if (Math.hypot(rx, ry) > 4) moved = true;
      if (moved) {
        dragOffset = { dx: dragStart.dx + rx, dy: dragStart.dy + ry };
        scheduleOverlayUpdate();
      }
    });
    window.addEventListener("mouseup", () => {
      if (!dragging) return;
      dragging = false;
      if (moved) {
        try { chrome.storage.local.set({ [`videoBarPos:${host}`]: dragOffset }); } catch {}
      }
    });

    pillButton.addEventListener("click", (e) => {
      e.stopPropagation();
      if (moved) { moved = false; return; }
      if (hasProtectedMedia() && buildMergedDownloadOptions().length === 0) return;
      closeMenuOpen = false;
      dropdownOpen = !dropdownOpen;
      renderDropdown();
    });

    closeBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      dropdownOpen = false;
      closeMenuOpen = !closeMenuOpen;
      dropdownEl.classList.remove("open");
      closeMenuEl.classList.toggle("open", closeMenuOpen);
    });

    closeMenuEl.querySelectorAll("[data-hide]").forEach((btn) => {
      btn.addEventListener("click", () => {
        closeMenuOpen = false;
        closeMenuEl.classList.remove("open");
        if (btn.dataset.hide === "site") {
          const next = Array.from(new Set([...(extSettings.hiddenVideoHosts || []), host]));
          extSettings.hiddenVideoHosts = next;
          chrome.runtime.sendMessage({ type: "UPDATE_SETTINGS", settings: { hiddenVideoHosts: next } }).catch(() => {});
        } else {
          extSettings.showVideoBar = false;
          chrome.runtime.sendMessage({ type: "UPDATE_SETTINGS", settings: { showVideoBar: false } }).catch(() => {});
        }
        dismissedForPage = true;
        hideOverlay();
      });
    });

    document.addEventListener("click", (e) => {
      if (e.target !== overlayHost) {
        dropdownOpen = false;
        closeMenuOpen = false;
        dropdownEl.classList.remove("open");
        closeMenuEl.classList.remove("open");
      }
    }, true);

    wrapEl.addEventListener("mouseenter", bumpPointerActivity);
    (document.fullscreenElement || document.documentElement)?.appendChild(overlayHost);
  }

  function renderDropdown() {
    if (!dropdownEl) return;
    if (!dropdownOpen) {
      dropdownEl.classList.remove("open");
      return;
    }
    const opts = buildMergedDownloadOptions();
    dropdownEl.innerHTML = "";
    opts.forEach((opt, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "fg-item";
      btn.title = opt.url;
      btn.innerHTML = `<span><strong>${opt.title}</strong></span><span class="fg-item-sub">${opt.sub || ""}</span><span class="fg-dl-accent">Download</span>`;
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        dropdownOpen = false;
        dropdownEl.classList.remove("open");
        chrome.runtime.sendMessage({ type: "DOWNLOAD_MEDIA_ITEM", item: opt }).then((res) => {
          if (res && res.ok && pillLabel) {
            const orig = pillLabel.textContent;
            pillLabel.textContent = "Sent ✓";
            setTimeout(() => { if (pillLabel) pillLabel.textContent = orig; }, 1500);
          }
        }).catch(() => {});
      });
      dropdownEl.appendChild(btn);
      if (idx === 0) setTimeout(() => btn.focus(), 10);
    });
    dropdownEl.classList.add("open");
  }

  function hideOverlay() {
    if (overlayHost) overlayHost.style.display = "none";
  }

  function selectBestMediaElement() {
    const candidates = [];
    for (const el of document.querySelectorAll("video, audio")) {
      if (!isElementEligible(el)) continue;
      const r = el.getBoundingClientRect();
      candidates.push({ el, area: r.width * r.height, playing: !el.paused && !el.ended, isVideo: el.tagName === "VIDEO" });
    }
    if (candidates.length === 0) return null;
    candidates.sort((a, b) => (a.isVideo !== b.isVideo ? (a.isVideo ? -1 : 1) : a.playing !== b.playing ? (a.playing ? -1 : 1) : b.area - a.area));
    return candidates[0].el;
  }

  function updateOverlay() {
    rafPending = false;
    if (dismissedForPage || !extSettings.showVideoBar || (extSettings.hiddenVideoHosts || []).includes(host)) {
      hideOverlay();
      return;
    }
    const bestEl = selectBestMediaElement();
    const opts = buildMergedDownloadOptions();
    const protectedOnly = hasProtectedMedia() && opts.length === 0;
    if (!bestEl || (opts.length === 0 && !protectedOnly)) {
      activeTargetEl = null;
      hideOverlay();
      return;
    }

    activeTargetEl = bestEl;
    ensureOverlayCreated();
    const desiredParent = document.fullscreenElement || document.documentElement;
    if (desiredParent && overlayHost.parentNode !== desiredParent) desiredParent.appendChild(overlayHost);

    const rect = bestEl.getBoundingClientRect();
    const vw = window.innerWidth || document.documentElement.clientWidth;
    const vh = window.innerHeight || document.documentElement.clientHeight;
    const topPos = Math.max(8, Math.min(vh - 38, rect.top + 12 + dragOffset.dy));
    const rightPos = Math.max(8, Math.min(vw - 140, vw - Math.min(vw - 12, rect.right - 12) - dragOffset.dx));
    wrapEl.style.top = `${Math.round(topPos)}px`;
    wrapEl.style.right = `${Math.round(rightPos)}px`;
    if (pillLabel) pillLabel.textContent = protectedOnly ? "🔒 Protected" : "Download";
    overlayHost.style.display = "block";
    scheduleFadeOut();
  }

  function scheduleOverlayUpdate() {
    if (rafPending) return;
    rafPending = true;
    requestAnimationFrame(updateOverlay);
  }

  const tracked = new Set();
  function scanMedia() {
    for (const el of document.querySelectorAll("video, audio")) {
      if (!tracked.has(el)) {
        tracked.add(el);
        el.addEventListener("loadedmetadata", scheduleOverlayUpdate);
        el.addEventListener("play", () => { bumpPointerActivity(); scheduleOverlayUpdate(); });
        el.addEventListener("mousemove", bumpPointerActivity);
      }
    }
    scheduleOverlayUpdate();
  }

  if (document.documentElement) {
    new MutationObserver(() => scanMedia()).observe(document.documentElement, { childList: true, subtree: true });
  }
  window.addEventListener("scroll", scheduleOverlayUpdate, true);
  window.addEventListener("resize", scheduleOverlayUpdate, true);
  document.addEventListener("fullscreenchange", scheduleOverlayUpdate, true);
  scanMedia();

  chrome.runtime.sendMessage({ type: "GET_TAB_MEDIA" }).then((res) => {
    if (res && Array.isArray(res.media)) { sniffedMedia = res.media; scheduleOverlayUpdate(); }
  }).catch(() => {});

  // ---- Link Scraper ----
  function scrapeLinks(selectionOnly) {
    const results = [];
    const seen = new Set();
    const addLink = (rawUrl, text = "", tag = "") => {
      const url = resolveAbsoluteUrl(rawUrl);
      if (!url || seen.has(url)) return;
      seen.add(url);
      results.push({ url, text: String(text || "").trim().slice(0, 140), filename: inferFilenameFromUrl(url), tag: String(tag || "").toLowerCase() });
    };
    const inspect = (el) => {
      if (!el || el.nodeType !== Node.ELEMENT_NODE) return;
      const t = el.tagName.toLowerCase();
      if (t === "a" || t === "area") addLink(el.getAttribute("href") || el.href, el.textContent || "", t);
      else if (t === "video" || t === "audio" || t === "source") addLink(el.currentSrc || el.getAttribute("src") || el.src, "", t);
      else if (t === "img") addLink(el.currentSrc || el.getAttribute("src") || el.src, el.getAttribute("alt") || "", t);
    };
    if (selectionOnly) {
      const sel = window.getSelection();
      if (sel && sel.rangeCount > 0) {
        for (let i = 0; i < sel.rangeCount; i++) {
          const r = sel.getRangeAt(i);
          const c = r.commonAncestorContainer.nodeType === Node.ELEMENT_NODE ? r.commonAncestorContainer : r.commonAncestorContainer.parentElement;
          if (c) {
            if (sel.containsNode(c, true)) inspect(c);
            c.querySelectorAll("a[href], area[href], video, audio, source, img[src]").forEach((el) => { if (sel.containsNode(el, true)) inspect(el); });
          }
        }
        (sel.toString().match(URL_IN_TEXT_RE) || []).forEach((m) => addLink(m.replace(/[.,;!?]+$/, ""), "", "text"));
      }
      return results;
    }
    document.querySelectorAll("a[href], area[href], video, audio, source, img[src]").forEach(inspect);
    return results;
  }

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (!message || typeof message !== "object") return false;
    if (message.type === "TAB_MEDIA_UPDATED") {
      if (Array.isArray(message.media)) { sniffedMedia = message.media; scheduleOverlayUpdate(); }
      sendResponse({ ok: true });
      return false;
    }
    if (message.type === "SCRAPE_LINKS") {
      sendResponse({ ok: true, links: scrapeLinks(Boolean(message.selectionOnly)) });
      return false;
    }
    return false;
  });
})();
