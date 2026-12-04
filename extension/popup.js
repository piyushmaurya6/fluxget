(() => {
  const $ = (id) => document.getElementById(id);

  const VALID_THEMES = new Set(["obsidian", "fluent", "daylight", "aurora", "nordic", "studio"]);

  let state = {
    connected: false,
    theme: "obsidian",
    settings: { enabled: true, disabledHosts: [] },
    activeHost: "",
    activeTabUrl: "",
    media: [],
    downloads: [],
    activeTab: "page",
    userPickedTab: false,
  };
  let pollTimer = null;

  function applyTheme(theme) {
    const t = VALID_THEMES.has(theme) ? theme : "obsidian";
    state.theme = t;
    document.documentElement.setAttribute("data-theme", t);
  }

  function formatBytes(bytes) {
    const n = Number(bytes);
    if (!Number.isFinite(n) || n <= 0) return "";
    const units = ["B", "KB", "MB", "GB"];
    let v = n;
    let i = 0;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return `${v >= 10 || i === 0 ? Math.round(v) : v.toFixed(1)} ${units[i]}`;
  }

  function formatSpeed(bps) {
    const n = Number(bps || 0);
    if (!n || n <= 0) return "";
    const mb = n / (1024 * 1024);
    return mb >= 1 ? `${mb.toFixed(1)} MB/s` : `${Math.round(n / 1024)} KB/s`;
  }

  function formatEta(sec) {
    if (!Number.isFinite(sec) || sec <= 0) return "";
    if (sec < 90) return `${Math.ceil(sec)}s`;
    const m = Math.round(sec / 60);
    return m < 90 ? `${m}m` : `${Math.floor(m / 60)}h ${m % 60}m`;
  }

  function badgeStyle(item) {
    if (item.drmProtected) return { bg: "rgba(239, 68, 68, 0.16)", color: "#F87171", glyph: "🔒" };
    if ((item.ext || "") === "pdf") return { bg: "rgba(244, 63, 94, 0.16)", color: "#FB7185", glyph: "PDF" };
    if (item.mimeType?.startsWith("audio/")) return { bg: "rgba(16, 185, 129, 0.16)", color: "#34D399", glyph: "♪" };
    return { bg: "rgba(139, 92, 246, 0.16)", color: "#A78BFA", glyph: "▶" };
  }

  function renderHeaderAndBanners(res) {
    const ok = Boolean(res.nativeConnected || res.httpConnected);
    state.connected = ok;
    $("connPill").className = `conn-pill ${ok ? "ok" : "err"}`;
    $("connText").textContent = ok ? "Connected" : "Offline";
    $("globalToggle").disabled = !ok && !state.settings.enabled;
    $("globalToggle").checked = Boolean(state.settings.enabled);

    const disabledHosts = state.settings.disabledHosts || [];
    if (state.activeHost) {
      $("siteLabel").innerHTML = `Auto-capture on <strong></strong>`;
      $("siteLabel").querySelector("strong").textContent = state.activeHost;
      $("siteCaptureToggle").disabled = !state.settings.enabled;
      $("siteCaptureToggle").checked = !disabledHosts.includes(state.activeHost);
    } else {
      $("siteLabel").textContent = "Auto-capture on this site";
      $("siteCaptureToggle").disabled = true;
      $("siteCaptureToggle").checked = false;
    }

    const bannerArea = $("bannerArea");
    bannerArea.innerHTML = "";
    if (!state.settings.enabled) {
      bannerArea.innerHTML = `<div class="state-banner"><span>Capture paused — Chrome handles links.</span><button type="button" class="text-link" id="bTurnOnGlobal">Enable</button></div>`;
      $("bTurnOnGlobal")?.addEventListener("click", () => updateSettings({ enabled: true }));
    } else if (state.activeHost && disabledHosts.includes(state.activeHost)) {
      bannerArea.innerHTML = `<div class="state-banner"><span>Skipped on ${state.activeHost}</span><button type="button" class="text-link" id="bTurnOnSite">Enable</button></div>`;
      $("bTurnOnSite")?.addEventListener("click", () => {
        const next = disabledHosts.filter((h) => h !== state.activeHost);
        updateSettings({ disabledHosts: next });
      });
    }

    $("offlineBox").classList.toggle("hidden", ok);
    $("mainContent").classList.toggle("hidden", !ok);
  }

  function renderPageMedia() {
    const items = state.media || [];
    $("tabPageBtn").textContent = `Detected (${items.length})`;
    const box = $("panelPage");
    box.innerHTML = "";

    if (items.length === 0) {
      box.innerHTML = `<div class="empty-msg"><strong>No media detected on this tab.</strong><span>Play a video or open a downloadable link to grab it in FluxGet.</span></div>`;
      return;
    }

    for (const item of items) {
      const row = document.createElement("div");
      row.className = "media-row";

      const st = badgeStyle(item);
      const thumb = document.createElement("div");
      thumb.className = "media-thumb";
      thumb.style.background = st.bg;
      thumb.style.color = st.color;
      thumb.textContent = st.glyph;

      const info = document.createElement("div");
      info.className = "media-info";
      const title = document.createElement("div");
      title.className = "media-title";
      title.title = `${item.filename || item.url}\n${item.url}`;
      title.textContent = item.filename || item.url || "Media";

      const meta = document.createElement("div");
      meta.className = "media-meta";
      if (item.drmProtected) {
        meta.textContent = "DRM protected · unsupported";
      } else {
        const tag = (item.ext || item.streamType || "MEDIA").toUpperCase();
        const topVar = Array.isArray(item.variants) && item.variants.length > 0 ? item.variants[0] : null;
        const qual = topVar?.resolution || topVar?.label || "";
        const sizeStr = formatBytes(topVar?.estimatedBytes || item.contentLength);
        meta.textContent = [tag, qual, sizeStr ? (topVar?.estimatedBytes ? `~${sizeStr}` : sizeStr) : ""].filter(Boolean).join(" • ");
      }
      info.appendChild(title);
      info.appendChild(meta);

      row.appendChild(thumb);
      row.appendChild(info);

      if (!item.drmProtected) {
        const hasVars = Array.isArray(item.variants) && item.variants.length > 0;
        const wrap = document.createElement("div");
        wrap.className = "split-btn";
        const mainBtn = document.createElement("button");
        mainBtn.type = "button";
        mainBtn.className = hasVars ? "btn btn-primary split-main" : "btn btn-primary";
        mainBtn.textContent = "Grab";

        const sendItem = async (chosenVar = null) => {
          mainBtn.disabled = true;
          const payload = chosenVar
            ? {
                url: chosenVar.url,
                audioUrl: chosenVar.audioUrl || "",
                filename: item.filename || "",
                streamType: chosenVar.streamType || item.streamType || "hls",
                resolution: chosenVar.resolution || "",
                pageUrl: item.pageUrl || state.activeTabUrl,
              }
            : {
                url: item.url,
                filename: item.filename || "",
                streamType: item.streamType || "direct",
                mimeType: item.mimeType || "",
                pageUrl: item.pageUrl || state.activeTabUrl,
              };
          const res = await chrome.runtime.sendMessage({ type: "DOWNLOAD_MEDIA_ITEM", item: payload });
          if (res && res.ok) {
            mainBtn.textContent = "Sent ✓";
            setTimeout(() => { mainBtn.textContent = "Queued"; mainBtn.disabled = false; }, 1600);
          } else {
            mainBtn.disabled = false;
          }
        };

        mainBtn.addEventListener("click", () => sendItem(hasVars ? item.variants[0] : null));
        wrap.appendChild(mainBtn);

        if (hasVars) {
          const caret = document.createElement("button");
          caret.type = "button";
          caret.className = "btn btn-primary split-caret";
          caret.textContent = "▾";
          caret.addEventListener("click", (e) => {
            e.stopPropagation();
            const pop = $("variantPopover");
            const rect = caret.getBoundingClientRect();
            pop.style.top = `${Math.min(rect.bottom + 4, 360)}px`;
            pop.innerHTML = "";
            for (const v of item.variants) {
              const vb = document.createElement("button");
              vb.type = "button";
              const sz = formatBytes(v.estimatedBytes);
              vb.innerHTML = `<span>${v.resolution || v.label} · ${(v.streamType || "HLS").toUpperCase()}</span><span>${sz ? `~${sz}` : ""}</span>`;
              vb.addEventListener("click", () => {
                pop.classList.add("hidden");
                sendItem(v);
              });
              pop.appendChild(vb);
            }
            pop.classList.remove("hidden");
          });
          wrap.appendChild(caret);
        }
        row.appendChild(wrap);
      }

      box.appendChild(row);
    }
  }

  function renderDownloadingList() {
    const activeSet = new Set(["queued", "probing", "downloading", "merging", "muxing", "paused"]);
    const activeDls = (state.downloads || []).filter((d) => activeSet.has(d.status));
    const recentDone = (state.downloads || []).filter((d) => d.status === "completed").slice(0, 2);
    const list = [...activeDls, ...recentDone].slice(0, 6);
    $("tabDlBtn").textContent = `Downloading (${activeDls.length})`;

    const box = $("panelDl");
    box.innerHTML = "";
    if (list.length === 0) {
      box.innerHTML = `<div class="empty-msg"><strong>Ready when you are.</strong><span>Active downloads and completed items appear here live.</span></div>`;
      return;
    }

    for (const dl of list) {
      const row = document.createElement("div");
      row.className = "dl-row";
      const total = Number(dl.total_bytes || -1);
      const done = Number(dl.downloaded_bytes || 0);
      const pct = dl.status === "completed" ? 100 : (total > 0 ? Math.min(100, (done / total) * 100) : 0);

      const top = document.createElement("div");
      top.className = "dl-row-top";
      const name = document.createElement("span");
      name.className = "dl-name";
      name.textContent = dl.filename || dl.url;
      top.appendChild(name);

      if (dl.status === "completed") {
        const actions = document.createElement("div");
        actions.style.display = "flex";
        actions.style.gap = "8px";
        const bOpen = document.createElement("button");
        bOpen.type = "button";
        bOpen.className = "text-link";
        bOpen.textContent = "Open";
        bOpen.addEventListener("click", () => chrome.runtime.sendMessage({ type: "CONTROL_DOWNLOAD", control: "open_file", downloadId: dl.id }));
        const bDir = document.createElement("button");
        bDir.type = "button";
        bDir.className = "text-link";
        bDir.textContent = "Folder";
        bDir.addEventListener("click", () => chrome.runtime.sendMessage({ type: "CONTROL_DOWNLOAD", control: "show_in_folder", downloadId: dl.id }));
        actions.appendChild(bOpen);
        actions.appendChild(bDir);
        top.appendChild(actions);
      } else {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn btn-secondary";
        btn.style.height = "24px";
        btn.style.padding = "0 9px";
        btn.style.fontSize = "11px";
        btn.textContent = dl.status === "paused" ? "Resume" : "Pause";
        btn.addEventListener("click", () =>
          chrome.runtime.sendMessage({
            type: "CONTROL_DOWNLOAD",
            control: dl.status === "paused" ? "resume" : "pause",
            downloadId: dl.id,
          })
        );
        top.appendChild(btn);
      }
      row.appendChild(top);

      const track = document.createElement("div");
      track.className = "dl-bar-track";
      const fill = document.createElement("div");
      fill.className = `dl-bar-fill ${dl.status === "paused" ? "paused" : ""}`;
      fill.style.width = `${pct.toFixed(1)}%`;
      if (dl.status === "completed") fill.style.background = "var(--success)";
      track.appendChild(fill);
      row.appendChild(track);

      const meta = document.createElement("div");
      meta.className = "dl-meta";
      if (dl.status === "completed") {
        meta.innerHTML = `<span style="color:var(--success)">Completed</span><span>${formatBytes(dl.total_bytes || dl.downloaded_bytes)}</span>`;
      } else {
        const left = [
          `${Math.round(pct)}%`,
          dl.status === "downloading" ? formatSpeed(dl.speed_bps) : dl.status,
          dl.status === "downloading" ? formatEta(dl.eta_seconds) : "",
        ].filter(Boolean).join(" • ");
        meta.innerHTML = `<span>${left}</span><span>${total > 0 ? formatBytes(total) : ""}</span>`;
      }
      row.appendChild(meta);
      box.appendChild(row);
    }
  }

  function switchTab(tab) {
    state.activeTab = tab;
    $("tabPageBtn").classList.toggle("active", tab === "page");
    $("tabDlBtn").classList.toggle("active", tab === "downloading");
    $("panelPage").classList.toggle("hidden", tab !== "page");
    $("panelDl").classList.toggle("hidden", tab !== "downloading");
  }

  async function updateSettings(patch) {
    const res = await chrome.runtime.sendMessage({ type: "UPDATE_SETTINGS", settings: patch });
    if (res && res.settings) {
      state.settings = res.settings;
      await refreshAll();
    }
  }

  async function refreshAll() {
    if (!chrome?.runtime?.sendMessage) {
      applyTheme("obsidian");
      return;
    }
    const res = await chrome.runtime.sendMessage({ type: "GET_STATUS" });
    if (!res) return;
    if (res.desktopTheme) applyTheme(res.desktopTheme);
    state.settings = res.settings || state.settings;
    state.activeHost = res.activeHost || "";
    state.activeTabUrl = res.activeTabUrl || "";
    state.media = res.media || [];
    state.downloads = res.downloads || [];

    renderHeaderAndBanners(res);
    renderPageMedia();
    renderDownloadingList();

    if (!state.userPickedTab) {
      const hasAct = state.downloads.some((d) => ["queued", "probing", "downloading"].includes(d.status));
      switchTab(state.media.length > 0 ? "page" : (hasAct ? "downloading" : "page"));
    }
  }

  document.addEventListener("DOMContentLoaded", async () => {
    window.addEventListener("click", () => {
      $("overflowMenu").classList.add("hidden");
      $("variantPopover").classList.add("hidden");
    });
    $("overflowBtn").addEventListener("click", (e) => {
      e.stopPropagation();
      $("overflowMenu").classList.toggle("hidden");
    });
    $("menuSettings").addEventListener("click", () => chrome.runtime.openOptionsPage());
    $("btnGear").addEventListener("click", () => chrome.runtime.openOptionsPage());
    $("menuPauseAll").addEventListener("click", () => chrome.runtime.sendMessage({ type: "CONTROL_DOWNLOAD", control: "pause_all" }));
    $("menuOpenApp").addEventListener("click", () => chrome.runtime.sendMessage({ type: "CONTROL_DOWNLOAD", control: "open_app" }));
    $("btnOpenApp").addEventListener("click", () => chrome.runtime.sendMessage({ type: "CONTROL_DOWNLOAD", control: "open_app" }));
    $("startAppBtn").addEventListener("click", async () => {
      await chrome.runtime.sendMessage({ type: "START_FLUXGET_APP" });
      await refreshAll();
    });
    $("connPill").addEventListener("click", refreshAll);

    $("globalToggle").addEventListener("change", () => updateSettings({ enabled: $("globalToggle").checked }));
    $("siteCaptureToggle").addEventListener("change", () => {
      if (!state.activeHost) return;
      const set = new Set(state.settings.disabledHosts || []);
      if ($("siteCaptureToggle").checked) set.delete(state.activeHost);
      else set.add(state.activeHost);
      updateSettings({ disabledHosts: Array.from(set) });
    });

    $("tabPageBtn").addEventListener("click", () => { state.userPickedTab = true; switchTab("page"); });
    $("tabDlBtn").addEventListener("click", () => { state.userPickedTab = true; switchTab("downloading"); });
    $("btnAllLinks").addEventListener("click", () => chrome.runtime.sendMessage({ type: "OPEN_ALL_LINKS_WINDOW" }));

    await refreshAll();
    pollTimer = setInterval(async () => {
      if (!state.connected) return;
      const res = await chrome.runtime.sendMessage({ type: "GET_ACTIVE_DOWNLOADS" }).catch(() => null);
      if (res && res.ok) {
        state.downloads = res.downloads || [];
        renderDownloadingList();
      }
    }, 1000);
    window.addEventListener("unload", () => {
      if (pollTimer) clearInterval(pollTimer);
    });
  });
})();
