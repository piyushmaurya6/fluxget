(() => {
  "use strict";

  const THEMES = [
    { id: "obsidian", name: "Obsidian Precision", tag: "Dark · Default", desc: "True carbon canvas with vibrant burnt-orange telemetry.", swatches: ["#090A0F", "#161922", "#FF6B2C"] },
    { id: "fluent", name: "Fluent Mica", tag: "Dark · Windows 11", desc: "Translucent slate glass with electric sky-cyan accents.", swatches: ["#141B26", "#1D283A", "#38BDF8"] },
    { id: "daylight", name: "Calm Daylight", tag: "Light · Linear", desc: "Soft cool-grey canvas, crisp white cards, indigo highlights.", swatches: ["#F6F8FB", "#FFFFFF", "#4F46E5"] },
    { id: "aurora", name: "Aurora Glass", tag: "Dark · Translucent", desc: "Deep violet-navy gradient mesh with neon lavender glow.", swatches: ["#0C0A1D", "#1E1942", "#A78BFA"] },
    { id: "nordic", name: "Nordic Slate", tag: "Dark · Low Glare", desc: "Muted polar blues engineered for late-night marathons.", swatches: ["#242B37", "#2B3342", "#88C0D0"] },
    { id: "studio", name: "Warm Studio", tag: "Light · Editorial", desc: "Cream paper tone paired with warm terracotta Ink.", swatches: ["#FAF8F5", "#F2EEE7", "#C2410C"] },
  ];

  const CAT_META = {
    Video: { icon: "film", bg: "rgba(139, 92, 246, 0.16)", color: "#A78BFA", label: "Video" },
    Compressed: { icon: "archive", bg: "rgba(245, 158, 11, 0.16)", color: "#FBBF24", label: "Archives" },
    Programs: { icon: "package", bg: "rgba(59, 130, 246, 0.16)", color: "#60A5FA", label: "Apps & ISOs" },
    Documents: { icon: "file-text", bg: "rgba(244, 63, 94, 0.16)", color: "#FB7185", label: "Documents" },
    Music: { icon: "music", bg: "rgba(16, 185, 129, 0.16)", color: "#34D399", label: "Audio" },
    General: { icon: "file", bg: "rgba(148, 163, 184, 0.16)", color: "#94A3B8", label: "General" },
  };

  const ACTIVE_SET = new Set(["downloading", "probing", "merging", "pending_confirm"]);
  const TERMINAL_SET = new Set(["completed", "error", "expired"]);

  const state = {
    token: "",
    baseUrl: window.location.origin,
    ws: null,
    wsConnected: false,
    downloads: new Map(), // id -> DownloadRecord
    queues: [],
    stats: {
      total_speed_bps: 0,
      active_count: 0,
      queued_count: 0,
      global_speed_limit_bps: 0,
      speed_history: [],
    },
    settings: {
      theme: "obsidian",
      layout_mode: "list",
      github_repo: "piyushmaurya6/fluxget",
      auto_check_updates: true,
      bring_to_front_on_capture: true,
      max_connections_per_download: 8,
      global_speed_limit_bps: 0,
      default_collision_policy: "rename",
      auto_categorize: true,
      close_to_tray: true,
      show_file_info_dialog: false,
      download_dir: "",
    },
    updateInfo: null,
    appVersion: "1.0.0",
    activeFilter: "all",
    search: "",
    selectedId: null,
    sparkHistory: Array(16).fill(0),
    diskSpace: null,
    cmdIndex: 0,
    confirmDownloadId: null,
    refreshTargetId: null,
    propsTargetId: null,
    deleteTargetId: null,
  };

  const $ = (id) => document.getElementById(id);

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function hydrateIcons(root) {
    if (window.FluxIcons && typeof window.FluxIcons.hydrate === "function") {
      window.FluxIcons.hydrate(root);
    }
  }

  function formatBytes(bytes) {
    const n = Number(bytes);
    if (!Number.isFinite(n) || n < 0) return "Unknown";
    if (n === 0) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let val = n;
    let idx = 0;
    while (val >= 1024 && idx < units.length - 1) {
      val /= 1024;
      idx += 1;
    }
    return `${val >= 10 || idx === 0 ? val.toFixed(0) : val.toFixed(1)} ${units[idx]}`;
  }

  function formatSpeed(bps) {
    const n = Number(bps || 0);
    if (!Number.isFinite(n) || n <= 0) return "0.0 MB/s";
    const mb = n / (1024 * 1024);
    if (mb >= 0.1) return `${mb.toFixed(1)} MB/s`;
    return `${Math.round(n / 1024)} KB/s`;
  }

  function formatEta(seconds) {
    const sec = Number(seconds);
    if (!Number.isFinite(sec) || sec <= 0) return "—";
    if (sec < 60) return `${Math.ceil(sec)}s`;
    const mins = Math.floor(sec / 60);
    const remS = Math.ceil(sec % 60);
    if (mins < 60) return `${mins}m ${remS}s`;
    const hrs = Math.floor(mins / 60);
    return `${hrs}h ${mins % 60}m`;
  }

  function formatTimeAgo(ts) {
    const t = Number(ts);
    if (!Number.isFinite(t) || t <= 0) return "—";
    const diff = Math.max(0, Math.floor(Date.now() / 1000 - t));
    if (diff < 10) return "Just now";
    if (diff < 60) return `${diff}s ago`;
    if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
    return new Date(t * 1000).toLocaleDateString();
  }

  function parseHost(url) {
    try {
      return new URL(url).hostname || "direct";
    } catch (_) {
      return "direct";
    }
  }

  function showToast(msg, tone = "info") {
    const stack = $("toast-stack");
    if (!stack) return;
    const item = document.createElement("div");
    item.className = "toast-item elevated-surface";
    const dotColor = tone === "success" ? "var(--success)" : tone === "danger" ? "var(--danger)" : tone === "warning" ? "var(--warning)" : "var(--accent)";
    item.innerHTML = `<span style="width:8px;height:8px;border-radius:999px;background:${dotColor};flex-shrink:0;"></span><span style="flex:1;">${esc(msg)}</span>`;
    stack.appendChild(item);
    setTimeout(() => {
      item.style.opacity = "0";
      item.style.transition = "opacity 220ms ease";
      setTimeout(() => item.remove(), 240);
    }, 3200);
  }

  async function api(path, opts = {}) {
    const headers = new Headers(opts.headers || {});
    if (state.token) headers.set("X-FluxGet-Token", state.token);
    if (opts.body && !headers.has("Content-Type") && typeof opts.body === "string") {
      headers.set("Content-Type", "application/json");
    }
    const resp = await fetch(`${state.baseUrl}${path}`, { ...opts, headers });
    if (!resp.ok) {
      let detail = `HTTP ${resp.status}`;
      try {
        const j = await resp.json();
        detail = j.detail || detail;
      } catch (_) {}
      throw new Error(detail);
    }
    const ctype = resp.headers.get("content-type") || "";
    if (ctype.includes("application/json")) return resp.json();
    return resp.text();
  }

  // ---------- Merge & State Guard ----------

  function upsertDownload(dl, { onlyIfAbsent = false } = {}) {
    if (!dl || !dl.id) return;
    const existing = state.downloads.get(dl.id);
    if (onlyIfAbsent && existing) {
      if (TERMINAL_SET.has(existing.status) && !TERMINAL_SET.has(dl.status)) return;
      return;
    }
    if (existing && TERMINAL_SET.has(existing.status) && dl.status === "queued" && (dl.downloaded_bytes || 0) === 0) {
      return;
    }
    state.downloads.set(dl.id, dl);
  }

  function sortedDownloads() {
    return Array.from(state.downloads.values()).sort((a, b) => Number(b.created_at || 0) - Number(a.created_at || 0));
  }

  function getFilteredDownloads() {
    const q = state.search.trim().toLowerCase();
    const list = sortedDownloads();
    return list.filter((d) => {
      if (state.activeFilter === "active" && !["downloading", "probing", "merging", "paused", "queued", "pending_confirm"].includes(d.status)) return false;
      if (state.activeFilter === "complete" && d.status !== "completed") return false;
      if (state.activeFilter.startsWith("cat-")) {
        const targetCat = state.activeFilter.slice(4);
        if ((d.category || "General").toLowerCase() !== targetCat.toLowerCase()) return false;
      }
      if (state.activeFilter.startsWith("q-")) {
        const qid = state.activeFilter.slice(2);
        if ((d.queue_id || "main") !== qid) return false;
      }
      if (q) {
        const hay = `${d.filename || ""} ${d.url || ""} ${d.category || ""} ${d.description || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }

  // ---------- Theme & Layout Engine ----------

  function applyThemeLocal(themeId) {
    const valid = THEMES.find((t) => t.id === themeId) ? themeId : "obsidian";
    state.settings.theme = valid;
    document.documentElement.setAttribute("data-theme", valid);
    const meta = THEMES.find((t) => t.id === valid);
    if (meta && $("header-theme-label")) $("header-theme-label").textContent = meta.name;
    try { localStorage.setItem("fluxget_theme", valid); } catch (_) {}
  }

  async function setTheme(themeId, persist = true) {
    applyThemeLocal(themeId);
    renderThemeGrid();
    if (persist) {
      try {
        const res = await api("/api/settings", {
          method: "PUT",
          body: JSON.stringify({ theme: state.settings.theme }),
        });
        if (res.settings) Object.assign(state.settings, res.settings);
      } catch (err) {
        showToast(err.message, "danger");
      }
    }
  }

  function applyLayoutLocal(mode) {
    const valid = mode === "cards" ? "cards" : "list";
    state.settings.layout_mode = valid;
    const iconEl = $("view-mode-icon");
    if (iconEl) {
      const nextIcon = valid === "cards" ? "list" : "layout-grid";
      iconEl.outerHTML = window.FluxIcons.svg(nextIcon, "");
      const replaced = document.querySelector("#btn-toggle-view svg");
      if (replaced) {
        replaced.id = "view-mode-icon";
        replaced.style.width = "16px";
        replaced.style.height = "16px";
      }
    }
    try { localStorage.setItem("fluxget_layout", valid); } catch (_) {}
  }

  async function setLayoutMode(mode, persist = true) {
    applyLayoutLocal(mode);
    renderDownloads();
    renderThemeGrid();
    if (persist) {
      try {
        await api("/api/settings", {
          method: "PUT",
          body: JSON.stringify({ layout_mode: state.settings.layout_mode }),
        });
      } catch (_) {}
    }
  }

  // ---------- Rendering: Sidebar ----------

  function renderSidebar() {
    const all = sortedDownloads();
    const counts = {
      all: all.length,
      active: all.filter((d) => ["downloading", "probing", "merging", "paused", "queued", "pending_confirm"].includes(d.status)).length,
      complete: all.filter((d) => d.status === "completed").length,
    };

    const primaryItems = [
      { id: "all", label: "All Downloads", icon: "inbox", count: counts.all },
      { id: "active", label: "Active & Paused", icon: "arrow-down-circle", count: counts.active },
      { id: "complete", label: "Completed", icon: "check-circle-2", count: counts.complete },
    ];

    const catItems = [
      { id: "cat-Video", label: "Video", icon: "film", count: all.filter((d) => d.category === "Video").length },
      { id: "cat-Compressed", label: "Archives", icon: "archive", count: all.filter((d) => d.category === "Compressed").length },
      { id: "cat-Programs", label: "Apps & ISOs", icon: "package", count: all.filter((d) => d.category === "Programs").length },
      { id: "cat-Documents", label: "Documents", icon: "file-text", count: all.filter((d) => d.category === "Documents").length },
      { id: "cat-Music", label: "Audio", icon: "music", count: all.filter((d) => d.category === "Music").length },
    ];

    const queues = state.queues.length > 0 ? state.queues : [{ id: "main", name: "Main Queue" }];
    const queueItems = queues.map((q) => ({
      id: `q-${q.id}`,
      label: q.name,
      icon: q.schedule && q.schedule.enabled ? "clock" : "list-ordered",
      count: all.filter((d) => (d.queue_id || "main") === q.id).length,
    }));

    const renderNavList = (items) => items.map((item) => `
      <button type="button" class="nav-item ${state.activeFilter === item.id ? "active" : ""}" data-filter="${esc(item.id)}">
        <span class="nav-item-left">
          ${window.FluxIcons.svg(item.icon, "shrink-0")}
          <span class="truncate">${esc(item.label)}</span>
        </span>
        <span class="nav-count font-mono-num">${item.count}</span>
      </button>
    `).join("");

    $("nav-primary").innerHTML = renderNavList(primaryItems);
    $("nav-categories").innerHTML = renderNavList(catItems);
    $("nav-queues").innerHTML = renderNavList(queueItems);

    document.querySelectorAll("#sidebar svg").forEach((s) => {
      if (!s.id) { s.style.width = "16px"; s.style.height = "16px"; }
    });

    const labelMap = new Map([...primaryItems, ...catItems, ...queueItems].map((x) => [x.id, x.label]));
    document.querySelectorAll("[data-filter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.activeFilter = btn.dataset.filter;
        $("view-title").textContent = labelMap.get(state.activeFilter) || "All Downloads";
        $("sidebar").classList.remove("mobile-open");
        renderSidebar();
        renderDownloads();
      });
    });
  }

  // ---------- Rendering: List / Cards ----------

  function renderStatusBadge(d) {
    const pct = d.total_bytes > 0 ? Math.min(100, (d.downloaded_bytes / d.total_bytes) * 100) : 0;
    const streamCount = Array.isArray(d.segments) && d.segments.length ? d.segments.length : (d.max_connections || 1);
    if (d.status === "downloading") {
      return `<span class="inline-flex" style="align-items:center;gap:6px;font-size:11.5px;font-weight:500;color:var(--accent);">
        <span class="animate-pulse-soft" style="width:6px;height:6px;border-radius:999px;background:var(--accent);"></span>
        Downloading · ${streamCount} stream${streamCount === 1 ? "" : "s"}
      </span>`;
    }
    if (d.status === "probing") {
      return `<span style="font-size:11.5px;font-weight:500;color:var(--accent);">Connecting · inspecting file</span>`;
    }
    if (d.status === "merging") {
      return `<span style="font-size:11.5px;font-weight:500;color:var(--accent);">Finalizing · assembling segments</span>`;
    }
    if (d.status === "pending_confirm") {
      return `<span style="font-size:11.5px;font-weight:500;color:var(--warning);">Waiting confirmation</span>`;
    }
    if (d.status === "paused") {
      return `<span style="font-size:11.5px;font-weight:500;color:var(--warning);">Paused · ${pct.toFixed(0)}%</span>`;
    }
    if (d.status === "completed") {
      return `<span class="inline-flex" style="align-items:center;gap:4px;font-size:11.5px;font-weight:500;color:var(--success);">
        ${window.FluxIcons.svg("check", "inline-icon")} Completed
      </span>`;
    }
    if (d.status === "expired" || (d.status === "error" && /403|expired|401|410/i.test(d.error_message || ""))) {
      return `<span class="inline-flex" style="align-items:center;gap:4px;font-size:11.5px;font-weight:500;color:var(--danger);">
        ${window.FluxIcons.svg("alert-circle", "inline-icon")} Link expired (403)
      </span>`;
    }
    if (d.status === "error") {
      return `<span class="inline-flex" style="align-items:center;gap:4px;font-size:11.5px;font-weight:500;color:var(--danger);">
        ${window.FluxIcons.svg("alert-circle", "inline-icon")} ${esc((d.error_message || "Failed").slice(0, 46))}
      </span>`;
    }
    return `<span style="font-size:11.5px;color:var(--text-3);">Queued · ${esc(d.queue_id || "main")}</span>`;
  }

  function renderDownloads() {
    const list = getFilteredDownloads();
    $("view-count-pill").textContent = String(list.length);
    const container = $("downloads-container");

    if (list.length === 0) {
      container.innerHTML = `
        <div class="card-surface empty-card">
          <div class="file-badge-44" style="width:48px;height:48px;background:var(--accent-soft);color:var(--accent);margin-bottom:12px;">
            ${window.FluxIcons.svg("inbox", "empty-ic")}
          </div>
          <h3 style="margin:0;font-size:15px;font-weight:600;">Ready when you are.</h3>
          <p style="margin:6px 0 0;font-size:13px;color:var(--text-2);max-width:320px;line-height:1.45;">
            No downloads match this view. Add a link or capture from Chrome to see multi-stream acceleration.
          </p>
          <button id="btn-empty-add" type="button" class="btn-primary btn-h9-cta" style="margin-top:16px;">New Download</button>
        </div>
      `;
      container.querySelectorAll("svg").forEach((s) => { s.style.width = "22px"; s.style.height = "22px"; });
      $("btn-empty-add")?.addEventListener("click", () => openAddModal());
      return;
    }

    if (state.settings.layout_mode === "cards") {
      container.innerHTML = `<div class="dl-cards-grid">${list.map((d) => {
        const meta = CAT_META[d.category] || CAT_META.General;
        const pct = d.total_bytes > 0 ? Math.min(100, (d.downloaded_bytes / d.total_bytes) * 100) : (d.status === "completed" ? 100 : 0);
        const isSel = state.selectedId === d.id;
        const barColor = d.status === "completed" ? "var(--success)" : d.status === "error" || d.status === "expired" ? "var(--danger)" : d.status === "paused" ? "" : "var(--accent)";
        return `
          <div class="dl-card ${isSel ? "selected" : ""}" data-select="${esc(d.id)}">
            <div class="flex" style="align-items:flex-start;justify-content:space-between;gap:10px;">
              <div class="flex min-w-0" style="align-items:center;gap:12px;">
                <div class="file-badge-40" style="background:${meta.bg};color:${meta.color};">
                  ${window.FluxIcons.svg(meta.icon, "cat-ic")}
                </div>
                <div class="min-w-0">
                  <div class="truncate" style="font-size:13.5px;font-weight:600;" title="${esc(d.filename)}">${esc(d.filename)}</div>
                  <div class="truncate" style="font-size:11.5px;color:var(--text-3);margin-top:2px;">${esc(parseHost(d.url))} • ${esc(formatBytes(d.total_bytes))}</div>
                </div>
              </div>
              <div class="flex shrink-0" style="gap:4px;">
                ${ACTIVE_SET.has(d.status) || d.status === "paused" || d.status === "queued" ? `
                  <button type="button" class="btn-ghost row-toggle-btn" style="width:28px;height:28px;border-radius:7px;" data-id="${esc(d.id)}" title="${d.status === "downloading" ? "Pause" : "Resume"}">
                    ${window.FluxIcons.svg(d.status === "downloading" || d.status === "probing" ? "pause" : "play", "act-ic")}
                  </button>
                ` : ""}
                ${d.status === "error" || d.status === "expired" ? `
                  <button type="button" class="btn-ghost row-retry-btn" style="height:28px;padding:0 9px;font-size:11px;border-radius:7px;" data-id="${esc(d.id)}">Retry</button>
                ` : ""}
              </div>
            </div>
            <div style="margin-top:14px;">
              <div class="flex" style="align-items:center;justify-content:space-between;font-size:11.5px;margin-bottom:6px;">
                ${renderStatusBadge(d)}
                <span class="font-mono-num" style="font-weight:500;color:var(--text-2);">${d.status === "downloading" ? formatSpeed(d.speed_bps) : `${pct.toFixed(0)}%`}</span>
              </div>
              <div class="progress-track">
                <div class="progress-fill ${d.status === "paused" ? "progress-striped" : ""}" style="width:${pct.toFixed(1)}%;background:${barColor};"></div>
              </div>
            </div>
          </div>
        `;
      }).join("")}</div>`;
    } else {
      container.innerHTML = `<div class="card-surface dl-list-shell">${list.map((d) => {
        const meta = CAT_META[d.category] || CAT_META.General;
        const pct = d.total_bytes > 0 ? Math.min(100, (d.downloaded_bytes / d.total_bytes) * 100) : (d.status === "completed" ? 100 : 0);
        const isSel = state.selectedId === d.id;
        const barColor = d.status === "error" || d.status === "expired" ? "var(--danger)" : d.status === "paused" ? "" : "var(--accent)";
        return `
          <div class="dl-row ${isSel ? "selected" : ""}" data-select="${esc(d.id)}">
            <div class="file-badge-40" style="background:${meta.bg};color:${meta.color};">
              ${window.FluxIcons.svg(meta.icon, "cat-ic")}
            </div>

            <div class="row-main">
              <div class="row-title-line">
                <span class="row-title truncate" title="${esc(d.filename)}">${esc(d.filename)}</span>
              </div>
              <div class="row-sub-line">
                ${renderStatusBadge(d)}
                <span class="hide-sm" style="font-size:11.5px;color:var(--text-3);">• ${esc(parseHost(d.url))}</span>
              </div>
              ${d.status !== "completed" ? `
                <div class="progress-track" style="max-width:440px;margin-top:8px;">
                  <div class="progress-fill ${d.status === "paused" ? "progress-striped" : ""}" style="width:${pct.toFixed(1)}%;background:${barColor};"></div>
                </div>
              ` : ""}
            </div>

            <div class="row-metrics hide-sm font-mono-num">
              <div style="font-size:12.5px;font-weight:500;color:var(--text-1);">${d.status === "downloading" ? formatSpeed(d.speed_bps) : formatBytes(d.total_bytes)}</div>
              <div style="font-size:11px;color:var(--text-3);margin-top:2px;">
                ${d.status === "downloading" ? `${pct.toFixed(0)}% • ${formatEta(d.eta_seconds)} left` : d.status === "completed" ? esc(meta.label) : `${formatBytes(d.downloaded_bytes)} / ${formatBytes(d.total_bytes)}`}
              </div>
            </div>

            <div class="row-actions">
              ${d.status === "completed" ? `
                <button type="button" class="btn-ghost row-open-btn" style="width:30px;height:30px;border-radius:8px;" data-id="${esc(d.id)}" title="Open File">
                  ${window.FluxIcons.svg("external-link", "act-ic")}
                </button>
                <button type="button" class="btn-ghost row-folder-btn" style="width:30px;height:30px;border-radius:8px;" data-id="${esc(d.id)}" title="Show Folder">
                  ${window.FluxIcons.svg("folder-open", "act-ic")}
                </button>
              ` : d.status === "error" || d.status === "expired" ? `
                <button type="button" class="btn-ghost row-refresh-btn" style="width:30px;height:30px;border-radius:8px;" data-id="${esc(d.id)}" title="Refresh Expired Link">
                  ${window.FluxIcons.svg("link", "act-ic")}
                </button>
                <button type="button" class="btn-ghost row-retry-btn" style="width:30px;height:30px;border-radius:8px;" data-id="${esc(d.id)}" title="Retry">
                  ${window.FluxIcons.svg("rotate-cw", "act-ic")}
                </button>
              ` : `
                <button type="button" class="btn-ghost row-toggle-btn" style="width:30px;height:30px;border-radius:8px;" data-id="${esc(d.id)}" title="${d.status === "downloading" ? "Pause" : "Resume"}">
                  ${window.FluxIcons.svg(d.status === "downloading" || d.status === "probing" ? "pause" : "play", "act-ic")}
                </button>
              `}
              <button type="button" class="btn-ghost row-delete-btn" style="width:30px;height:30px;border-radius:8px;" data-id="${esc(d.id)}" title="Remove">
                ${window.FluxIcons.svg("trash-2", "act-ic")}
              </button>
            </div>
          </div>
        `;
      }).join("")}</div>`;
    }

    container.querySelectorAll("svg.cat-ic").forEach((s) => { s.style.width = "19px"; s.style.height = "19px"; });
    container.querySelectorAll("svg.act-ic").forEach((s) => { s.style.width = "14px"; s.style.height = "14px"; });
    container.querySelectorAll("svg.inline-icon").forEach((s) => { s.style.width = "12px"; s.style.height = "12px"; });

    container.querySelectorAll("[data-select]").forEach((row) => {
      row.addEventListener("click", (e) => {
        if (e.target.closest("button")) return;
        state.selectedId = row.dataset.select;
        if (window.innerWidth <= 1180) $("inspector-drawer").classList.add("mobile-open");
        renderDownloads();
        renderInspector();
      });
    });

    container.querySelectorAll(".row-toggle-btn").forEach((b) => {
      b.addEventListener("click", () => toggleDownload(b.dataset.id));
    });
    container.querySelectorAll(".row-retry-btn").forEach((b) => {
      b.addEventListener("click", () => retryDownload(b.dataset.id));
    });
    container.querySelectorAll(".row-refresh-btn").forEach((b) => {
      b.addEventListener("click", () => openRefreshModal(b.dataset.id));
    });
    container.querySelectorAll(".row-open-btn").forEach((b) => {
      b.addEventListener("click", () => openDownloadedFile(b.dataset.id));
    });
    container.querySelectorAll(".row-folder-btn").forEach((b) => {
      b.addEventListener("click", () => showDownloadFolder(b.dataset.id));
    });
    container.querySelectorAll(".row-delete-btn").forEach((b) => {
      b.addEventListener("click", () => openDeleteModal(b.dataset.id));
    });
  }

  // ---------- Rendering: Inspector Drawer ----------

  function computeSegmentPcts(d) {
    const segs = Array.isArray(d.segments) && d.segments.length ? d.segments : null;
    if (segs) {
      return segs.map((s, idx) => {
        const start = Number(s.start_byte || 0);
        const end = Number(s.end_byte ?? -1);
        const done = Number(s.downloaded_bytes || 0);
        const length = end >= start ? (end - start + 1) : 0;
        const pct = d.status === "completed" || s.state === "completed"
          ? 100
          : (length > 0 ? Math.min(100, (done / length) * 100) : 0);
        return { index: idx, pct, state: s.state || (pct >= 100 ? "completed" : "active"), done, length };
      });
    }
    const n = Math.max(1, Number(d.max_connections || 1));
    const overall = d.status === "completed" ? 100 : (d.total_bytes > 0 ? Math.min(100, (d.downloaded_bytes / d.total_bytes) * 100) : 0);
    return Array.from({ length: n }, (_, idx) => ({
      index: idx,
      pct: overall,
      state: d.status === "completed" ? "completed" : "pending",
      done: 0,
      length: 0,
    }));
  }

  function renderInspector() {
    const el = $("inspector-content");
    const list = sortedDownloads();
    const d = state.downloads.get(state.selectedId) || list[0];
    if (!d) {
      el.innerHTML = `<div style="margin:auto;text-align:center;font-size:13px;color:var(--text-3);line-height:1.5;">Select a download to inspect live telemetry and dynamic segments.</div>`;
      return;
    }
    state.selectedId = d.id;

    const meta = CAT_META[d.category] || CAT_META.General;
    const pct = d.total_bytes > 0 ? Math.min(100, (d.downloaded_bytes / d.total_bytes) * 100) : (d.status === "completed" ? 100 : 0);
    const barColor = d.status === "completed" ? "var(--success)" : d.status === "error" || d.status === "expired" ? "var(--danger)" : d.status === "paused" ? "" : "var(--accent)";
    const segs = computeSegmentPcts(d);
    const saveLoc = d.final_path || (d.save_dir ? `${d.save_dir}\\${d.filename}` : d.filename);

    el.innerHTML = `
      <div class="flex" style="align-items:center;justify-content:space-between;margin-bottom:16px;">
        <span style="font-size:11px;font-weight:600;text-transform:uppercase;letter-spacing:0.06em;color:var(--text-3);">Inspector</span>
        <div class="flex" style="align-items:center;gap:6px;">
          <span style="font-size:11px;padding:2px 8px;border-radius:999px;font-weight:600;background:${d.supports_range ? "var(--success-soft)" : "var(--warning-soft)"};color:${d.supports_range ? "var(--success)" : "var(--warning)"};">
            ${d.supports_range ? "Resumable" : "Single Stream"}
          </span>
          <button id="insp-close-mobile" type="button" class="btn-ghost mobile-only" style="width:26px;height:26px;border-radius:7px;" aria-label="Close inspector">
            ${window.FluxIcons.svg("x", "act-ic")}
          </button>
        </div>
      </div>

      <div class="flex" style="align-items:flex-start;gap:12px;margin-bottom:16px;">
        <div class="file-badge-44" style="background:${meta.bg};color:${meta.color};">
          ${window.FluxIcons.svg(meta.icon, "cat-ic")}
        </div>
        <div class="min-w-0" style="flex:1;">
          <h2 class="break-all" style="margin:0;font-size:14px;font-weight:600;line-height:1.35;">${esc(d.filename)}</h2>
          <div style="font-size:12px;color:var(--text-3);margin-top:2px;">${esc(parseHost(d.url))}</div>
        </div>
      </div>

      <!-- Progress Telemetry Card -->
      <div class="card-surface" style="padding:14px;border-radius:14px;margin-bottom:14px;">
        <div class="flex" style="align-items:baseline;justify-content:space-between;margin-bottom:8px;">
          <span class="font-mono-num" style="font-size:22px;font-weight:600;letter-spacing:-0.02em;">${pct.toFixed(1)}%</span>
          <span class="font-mono-num" style="font-size:12.5px;font-weight:600;color:var(--accent);">${d.status === "downloading" ? formatSpeed(d.speed_bps) : esc(d.status.toUpperCase())}</span>
        </div>
        <div class="progress-track progress-track-lg" style="margin-bottom:12px;">
          <div class="progress-fill ${d.status === "paused" ? "progress-striped" : ""}" style="width:${pct.toFixed(1)}%;background:${barColor};"></div>
        </div>
        <div class="grid font-mono-num" style="grid-template-columns:1fr 1fr;gap:8px;font-size:11.5px;">
          <div>
            <div style="color:var(--text-3);font-family:var(--font-sans);">Transferred</div>
            <div style="font-weight:500;margin-top:2px;">${esc(formatBytes(d.downloaded_bytes))} / ${esc(formatBytes(d.total_bytes))}</div>
          </div>
          <div style="text-align:right;">
            <div style="color:var(--text-3);font-family:var(--font-sans);">Time Left</div>
            <div style="font-weight:500;margin-top:2px;">${d.status === "downloading" ? esc(formatEta(d.eta_seconds)) : "—"}</div>
          </div>
        </div>
      </div>

      <!-- Dynamic Segments Map -->
      <div class="card-surface" style="padding:14px;border-radius:14px;margin-bottom:16px;">
        <div class="flex" style="align-items:center;justify-content:space-between;margin-bottom:8px;">
          <span style="font-size:12px;font-weight:600;">Dynamic Segments</span>
          <span class="font-mono-num" style="font-size:11px;color:var(--text-3);">${segs.length} stream${segs.length === 1 ? "" : "s"}</span>
        </div>
        <div class="seg-grid" style="grid-template-columns:repeat(${Math.min(12, segs.length)}, minmax(0, 1fr));">
          ${segs.map((s) => `
            <div class="seg-cell" title="Stream #${s.index + 1}: ${Math.round(s.pct)}%">
              <div class="seg-fill" style="width:${s.pct.toFixed(1)}%;background:${s.pct >= 100 ? "var(--success)" : "var(--accent)"};opacity:${s.pct >= 100 ? 0.92 : 0.85};"></div>
            </div>
          `).join("")}
        </div>
        <p style="margin:8px 0 0;font-size:11px;color:var(--text-3);line-height:1.4;">Active connections dynamically split remaining ranges as streams finish.</p>
      </div>

      <!-- Metadata -->
      <div style="display:flex;flex-direction:column;gap:10px;font-size:12px;margin-bottom:16px;">
        <div>
          <div class="flex" style="align-items:center;justify-content:space-between;">
            <span style="font-size:11px;color:var(--text-3);">Save Location</span>
            <button id="insp-edit-props" type="button" class="sidebar-link-btn">Edit Properties</button>
          </div>
          <div class="font-mono-num break-all" style="font-size:11.5px;color:var(--text-2);margin-top:3px;">${esc(saveLoc)}</div>
        </div>
        <div class="flex" style="justify-content:space-between;">
          <span style="color:var(--text-3);">Category</span>
          <span style="font-weight:500;">${esc(meta.label)}</span>
        </div>
        <div class="flex" style="justify-content:space-between;">
          <span style="color:var(--text-3);">Queue</span>
          <span class="font-mono-num">${esc(d.queue_id || "main")}</span>
        </div>
        <div class="flex" style="justify-content:space-between;">
          <span style="color:var(--text-3);">Added</span>
          <span class="font-mono-num">${esc(formatTimeAgo(d.created_at))}</span>
        </div>
        ${d.error_message ? `
          <div style="padding:8px 10px;border-radius:9px;background:var(--danger-soft);color:var(--danger);font-size:11.5px;word-break:break-word;">
            ${esc(d.error_message)}
          </div>
        ` : ""}
      </div>

      <!-- Contextual Action Bar -->
      <div class="grid" style="margin-top:auto;grid-template-columns:1fr 1fr;gap:8px;">
        ${d.status === "completed" ? `
          <button id="insp-open" type="button" class="btn-primary btn-h9">Open File</button>
          <button id="insp-folder" type="button" class="btn-ghost btn-h9">Show Folder</button>
        ` : d.status === "error" || d.status === "expired" ? `
          <button id="insp-refresh" type="button" class="btn-primary btn-h9" style="grid-column:span 2;">Refresh Link &amp; Retry</button>
          <button id="insp-retry" type="button" class="btn-ghost btn-h9">Retry Now</button>
          <button id="insp-delete" type="button" class="btn-ghost btn-h9">Remove</button>
        ` : `
          <button id="insp-toggle" type="button" class="btn-primary btn-h9">${d.status === "downloading" || d.status === "probing" ? "Pause" : "Resume"}</button>
          <button id="insp-delete" type="button" class="btn-ghost btn-h9">Remove</button>
        `}
      </div>
    `;

    el.querySelectorAll("svg.cat-ic").forEach((s) => { s.style.width = "20px"; s.style.height = "20px"; });
    el.querySelectorAll("svg.act-ic").forEach((s) => { s.style.width = "14px"; s.style.height = "14px"; });

    $("insp-close-mobile")?.addEventListener("click", () => $("inspector-drawer").classList.remove("mobile-open"));
    $("insp-edit-props")?.addEventListener("click", () => openPropsModal(d.id));
    $("insp-toggle")?.addEventListener("click", () => toggleDownload(d.id));
    $("insp-retry")?.addEventListener("click", () => retryDownload(d.id));
    $("insp-refresh")?.addEventListener("click", () => openRefreshModal(d.id));
    $("insp-delete")?.addEventListener("click", () => openDeleteModal(d.id));
    $("insp-open")?.addEventListener("click", () => openDownloadedFile(d.id));
    $("insp-folder")?.addEventListener("click", () => showDownloadFolder(d.id));
  }

  // ---------- Sparkline & Status Bar ----------

  function renderSparkline() {
    const ptsRaw = state.sparkHistory;
    const maxVal = Math.max(1024 * 1024, ...ptsRaw); // min 1 MB/s scale
    const w = 180;
    const h = 32;
    const pts = ptsRaw.map((v, i) => {
      const x = (i / Math.max(1, ptsRaw.length - 1)) * w;
      const y = h - (v / maxVal) * (h - 5) - 2;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    });
    const lineD = pts.map((p, i) => (i === 0 ? "M" : "L") + p).join(" ");
    const areaD = `${lineD} L${w},${h} L0,${h} Z`;
    $("spark-line")?.setAttribute("d", lineD);
    $("spark-area")?.setAttribute("d", areaD);
  }

  function renderStatusTotals() {
    const all = sortedDownloads();
    const active = all.filter((d) => ACTIVE_SET.has(d.status));
    const queued = all.filter((d) => d.status === "queued");
    const totalBps = active.reduce((acc, d) => acc + Number(d.speed_bps || 0), 0);

    $("sidebar-speed").textContent = formatSpeed(totalBps);
    $("status-total-speed").textContent = `↓ ${formatSpeed(totalBps)}`;
    $("status-active-text").textContent = `${active.length} active`;
    $("status-queued-text").textContent = `${queued.length} queued`;

    const limitBps = Number(state.settings.global_speed_limit_bps || 0);
    $("speed-limit-label").textContent = limitBps > 0 ? `${(limitBps / (1024 * 1024)).toFixed(limitBps % (1024 * 1024) === 0 ? 0 : 1)} MB/s cap` : "Unlimited";

    const wsDot = $("ws-dot");
    if (wsDot) wsDot.style.background = state.wsConnected ? "var(--success)" : "var(--warning)";

    if (state.diskSpace) {
      $("sidebar-drive-path").textContent = state.diskSpace.drive || "Disk";
      $("sidebar-disk-free").textContent = `${formatBytes(state.diskSpace.free_bytes)} free`;
    }
  }

  function renderUpdateIndicators() {
    const u = state.updateInfo;
    const pill = $("btn-update-pill");
    const verBtn = $("status-version-btn");
    if (verBtn) {
      verBtn.textContent = u && u.update_available ? `v${state.appVersion} -> v${u.latest_version}` : `v${state.appVersion}`;
      verBtn.style.color = u && u.update_available ? "var(--accent)" : "var(--text-3)";
    }
    if (pill) {
      if (u && u.update_available) {
        $("update-pill-label").textContent = `v${u.latest_version}`;
        pill.classList.remove("hidden");
      } else {
        pill.classList.add("hidden");
      }
    }
    renderUpdateResultCard();
  }

  function renderUpdateResultCard() {
    const card = $("upd-result-card");
    if (!card) return;
    const u = state.updateInfo;
    if (!u) {
      card.innerHTML = `<div style="font-size:13px;color:var(--text-2);">Click <strong>Check Now</strong> to query <code class="font-mono-num">api.github.com</code> for the latest FluxGet release.</div>`;
      return;
    }
    if (u.status === "error" || u.status === "no_releases") {
      card.innerHTML = `
        <div class="flex" style="align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
          <div>
            <div style="font-size:13.5px;font-weight:600;color:${u.status === "no_releases" ? "var(--text-1)" : "var(--danger)"};">${u.status === "no_releases" ? "No published releases yet" : "Update check notice"}</div>
            <div style="font-size:12px;color:var(--text-2);margin-top:3px;">${esc(u.error || "Unable to fetch release info.")}</div>
          </div>
          ${u.release_url ? `<button id="upd-open-rel-btn" type="button" class="btn-ghost btn-h8">Open Releases</button>` : ""}
        </div>
      `;
    } else if (u.update_available) {
      card.innerHTML = `
        <div style="display:flex;flex-direction:column;gap:10px;">
          <div class="flex" style="align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
            <div>
              <span style="font-size:11px;padding:2px 8px;border-radius:999px;background:var(--accent-soft);color:var(--accent);font-weight:600;">New Release Available</span>
              <div style="font-size:15px;font-weight:600;margin-top:4px;">${esc(u.release_name || `v${u.latest_version}`)}</div>
              <div class="font-mono-num" style="font-size:11.5px;color:var(--text-3);">${esc(u.repo)} • ${esc(u.tag_name || u.latest_version)}</div>
            </div>
            <div class="flex" style="gap:8px;">
              ${u.installer_url ? `<button id="upd-dl-installer-btn" type="button" class="btn-primary btn-h9">Download Update (${esc(formatBytes(u.installer_size))})</button>` : ""}
              <button id="upd-open-rel-btn" type="button" class="btn-ghost btn-h9">View on GitHub</button>
            </div>
          </div>
          ${u.notes ? `<pre style="margin:0;white-space:pre-wrap;font-family:inherit;font-size:12px;color:var(--text-2);background:var(--bg-canvas);padding:10px;border-radius:8px;border:1px solid var(--border);max-height:140px;overflow-y:auto;">${esc(u.notes)}</pre>` : ""}
        </div>
      `;
    } else {
      card.innerHTML = `
        <div class="flex" style="align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
          <div>
            <div class="flex" style="align-items:center;gap:6px;font-size:13.5px;font-weight:600;color:var(--success);">
              FluxGet v${esc(u.current_version)} is up to date
            </div>
            <div style="font-size:12px;color:var(--text-2);margin-top:3px;">Latest GitHub tag on <span class="font-mono-num">${esc(u.repo)}</span> is <span class="font-mono-num">${esc(u.tag_name || u.latest_version)}</span>.</div>
          </div>
          ${u.release_url ? `<button id="upd-open-rel-btn" type="button" class="btn-ghost btn-h8">Open Releases</button>` : ""}
        </div>
      `;
    }

    $("upd-open-rel-btn")?.addEventListener("click", async () => {
      try {
        await api("/api/updates/open-release", { method: "POST", body: JSON.stringify({ url: u.release_url || "" }) });
      } catch (err) {
        showToast(err.message, "danger");
      }
    });
    $("upd-dl-installer-btn")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/updates/download", { method: "POST", body: JSON.stringify({ repo: u.repo }) });
        if (res.download) {
          upsertDownload(res.download, { onlyIfAbsent: true });
          state.selectedId = res.download.id;
          closeSettingsModal();
          renderAll();
          showToast(`Downloading ${res.download.filename}`, "success");
        }
      } catch (err) {
        showToast(err.message, "danger");
      }
    });
  }

  function renderAll() {
    renderSidebar();
    renderDownloads();
    renderInspector();
    renderStatusTotals();
    renderSparkline();
    renderUpdateIndicators();
  }

  // ---------- Actions ----------

  async function toggleDownload(id) {
    const d = state.downloads.get(id);
    if (!d) return;
    try {
      const endpoint = ACTIVE_SET.has(d.status) ? `/api/downloads/${id}/pause` : `/api/downloads/${id}/resume`;
      const res = await api(endpoint, { method: "POST" });
      if (res.download) upsertDownload(res.download);
      renderAll();
    } catch (err) {
      showToast(err.message, "danger");
    }
  }

  async function retryDownload(id) {
    try {
      const res = await api(`/api/downloads/${id}/retry`, { method: "POST" });
      if (res.download) upsertDownload(res.download);
      showToast("Retrying download...", "info");
      renderAll();
    } catch (err) {
      showToast(err.message, "danger");
    }
  }

  async function openDownloadedFile(id) {
    try {
      if (window.pywebview?.api?.open_file && state.downloads.get(id)?.final_path) {
        const ok = await window.pywebview.api.open_file(state.downloads.get(id).final_path);
        if (ok) return;
      }
      await api("/api/native/open-file", { method: "POST", body: JSON.stringify({ download_id: id }) });
    } catch (err) {
      showToast(err.message, "danger");
    }
  }

  async function showDownloadFolder(id) {
    try {
      const dl = state.downloads.get(id);
      if (window.pywebview?.api?.show_in_folder && dl?.final_path) {
        const ok = await window.pywebview.api.show_in_folder(dl.final_path);
        if (ok) return;
      }
      await api("/api/native/show-in-folder", { method: "POST", body: JSON.stringify({ download_id: id }) });
    } catch (err) {
      showToast(err.message, "danger");
    }
  }

  async function runCheckUpdates(force = true) {
    const repoInput = $("upd-repo-input")?.value.trim();
    if (repoInput && repoInput !== state.settings.github_repo) {
      try {
        await api("/api/settings", { method: "PUT", body: JSON.stringify({ github_repo: repoInput }) });
        state.settings.github_repo = repoInput;
      } catch (_) {}
    }
    const card = $("upd-result-card");
    if (card) card.innerHTML = `<div style="font-size:12.5px;color:var(--text-2);">Checking GitHub Releases...</div>`;
    try {
      const qs = new URLSearchParams({ force: force ? "1" : "0" });
      if (repoInput) qs.set("repo", repoInput);
      const res = await api(`/api/updates/check?${qs.toString()}`);
      state.updateInfo = res.update;
      renderUpdateIndicators();
      if (res.update?.update_available) {
        showToast(`FluxGet v${res.update.latest_version} available on GitHub`, "success");
      } else if (res.update?.status === "up_to_date") {
        showToast(`FluxGet v${res.update.current_version} is up to date`, "info");
      }
    } catch (err) {
      showToast(err.message, "danger");
    }
  }

  // ---------- Modals ----------

  function openThemeModal() {
    renderThemeGrid();
    $("modal-themes").classList.remove("hidden");
  }
  function closeThemeModal() { $("modal-themes").classList.add("hidden"); }

  function renderThemeGrid() {
    const grid = $("theme-grid");
    if (!grid) return;
    grid.innerHTML = THEMES.map((t) => {
      const active = state.settings.theme === t.id;
      return `
        <button type="button" class="theme-option" data-theme-id="${t.id}" style="border:1.5px solid ${active ? "var(--accent)" : "var(--border)"};">
          <div class="flex" style="align-items:center;justify-content:space-between;margin-bottom:8px;">
            <div class="flex" style="align-items:center;gap:6px;">
              ${t.swatches.map((c) => `<span style="width:15px;height:15px;border-radius:999px;border:1px solid rgba(255,255,255,0.18);background:${c};"></span>`).join("")}
            </div>
            <span style="font-size:10.5px;font-weight:500;padding:2px 7px;border-radius:6px;background:var(--bg-hover);color:var(--text-2);">${esc(t.tag)}</span>
          </div>
          <div class="flex" style="align-items:center;justify-content:space-between;font-size:13.5px;font-weight:600;">
            <span>${esc(t.name)}</span>
            ${active ? window.FluxIcons.svg("check-circle-2", "act-ic") : ""}
          </div>
          <p style="margin:4px 0 0;font-size:11.5px;color:var(--text-3);line-height:1.4;">${esc(t.desc)}</p>
        </button>
      `;
    }).join("");
    grid.querySelectorAll("svg.act-ic").forEach((s) => { s.style.width = "16px"; s.style.height = "16px"; s.style.color = "var(--accent)"; });
    grid.querySelectorAll(".theme-option").forEach((btn) => {
      btn.addEventListener("click", () => {
        setTheme(btn.dataset.themeId, true);
        const found = THEMES.find((x) => x.id === btn.dataset.themeId);
        showToast(`Switched to ${found ? found.name : btn.dataset.themeId}`);
      });
    });

    const listBtn = $("modal-layout-list");
    const cardsBtn = $("modal-layout-cards");
    if (listBtn && cardsBtn) {
      listBtn.style.borderColor = state.settings.layout_mode === "list" ? "var(--accent)" : "var(--border)";
      listBtn.style.color = state.settings.layout_mode === "list" ? "var(--accent)" : "var(--text-2)";
      cardsBtn.style.borderColor = state.settings.layout_mode === "cards" ? "var(--accent)" : "var(--border)";
      cardsBtn.style.color = state.settings.layout_mode === "cards" ? "var(--accent)" : "var(--text-2)";
    }
  }

  function populateQueueSelect(selEl, selectedVal = "main") {
    if (!selEl) return;
    const queues = state.queues.length ? state.queues : [{ id: "main", name: "Main Queue" }];
    selEl.innerHTML = queues.map((q) => `<option value="${esc(q.id)}">${esc(q.name)}</option>`).join("");
    selEl.value = selectedVal && queues.some((q) => q.id === selectedVal) ? selectedVal : queues[0].id;
  }

  function openAddModal(prefillUrl = "", pendingDl = null) {
    state.confirmDownloadId = pendingDl ? pendingDl.id : null;
    $("add-modal-title").textContent = pendingDl ? "Confirm Browser Capture" : "New Download";
    $("url-error").classList.add("hidden");
    $("media-variants-box").classList.add("hidden");
    $("select-media-variant").innerHTML = "";
    populateQueueSelect($("input-queue"), pendingDl?.queue_id || "main");
    $("input-url").value = pendingDl ? pendingDl.url : prefillUrl;
    $("input-filename").value = pendingDl ? (pendingDl.filename || "") : "";
    $("input-save-dir").value = pendingDl ? (pendingDl.save_dir || "") : "";
    $("input-category").value = pendingDl ? (pendingDl.category || "") : "";
    $("input-connections").value = String(pendingDl?.max_connections || state.settings.max_connections_per_download || 8);
    $("modal-add").classList.remove("hidden");
    $("input-url").focus();

    if (!prefillUrl && !pendingDl && navigator.permissions && navigator.clipboard?.readText) {
      navigator.permissions.query({ name: "clipboard-read" }).then((st) => {
        if (st.state === "granted") {
          navigator.clipboard.readText().then((clip) => {
            if (clip && /^(https?|ftps?):\/\//i.test(clip.trim()) && !$("input-url").value) {
              $("input-url").value = clip.trim();
            }
          }).catch(() => {});
        }
      }).catch(() => {});
    }
  }
  function closeAddModal() {
    state.confirmDownloadId = null;
    $("modal-add").classList.add("hidden");
  }

  function openSettingsModal(tabName = "general") {
    $("set-download-dir").value = state.settings.download_dir || "";
    $("set-max-conns").value = String(state.settings.max_connections_per_download || 8);
    $("set-speed-cap").value = String(Math.round((state.settings.global_speed_limit_bps || 0) / 1024));
    $("set-collision").value = state.settings.default_collision_policy || "rename";
    $("set-auto-cat").checked = Boolean(state.settings.auto_categorize);
    $("set-close-tray").checked = Boolean(state.settings.close_to_tray);
    $("set-bring-front").checked = Boolean(state.settings.bring_to_front_on_capture);
    $("set-confirm-sheet").checked = Boolean(state.settings.show_file_info_dialog);
    $("set-start-windows").checked = state.settings.start_with_windows !== false;
    $("set-mini-popup").checked = state.settings.show_mini_download_popup !== false;
    $("upd-current-version").textContent = `v${state.appVersion}`;
    $("upd-repo-input").value = state.settings.github_repo || "piyushmaurya6/fluxget";
    $("upd-auto-check").checked = Boolean(state.settings.auto_check_updates);

    renderQueuesEditor();
    renderUpdateResultCard();
    switchSettingsTab(tabName);
    $("modal-settings").classList.remove("hidden");
  }
  function closeSettingsModal() { $("modal-settings").classList.add("hidden"); }

  function switchSettingsTab(tabName) {
    document.querySelectorAll("#modal-settings .tab-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tabName);
    });
    document.querySelectorAll("#modal-settings .tab-panel").forEach((p) => {
      p.classList.toggle("hidden", p.id !== `tab-${tabName}`);
    });
  }

  function renderQueuesEditor() {
    const box = $("queues-editor-list");
    if (!box) return;
    box.innerHTML = state.queues.map((q) => `
      <div class="card-surface flex" style="padding:10px 12px;border-radius:11px;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
        <div>
          <div style="font-size:13px;font-weight:600;">${esc(q.name)}</div>
          <div class="font-mono-num" style="font-size:11px;color:var(--text-3);">ID: ${esc(q.id)} • Max ${q.max_concurrent} concurrent • ${q.is_running ? "Running" : "Stopped"}</div>
        </div>
        <div class="flex" style="gap:6px;">
          <button type="button" class="btn-ghost btn-h8 q-toggle-btn" data-id="${esc(q.id)}" data-run="${q.is_running ? "1" : "0"}">${q.is_running ? "Stop" : "Start"}</button>
          ${!["main", "media", "overnight"].includes(q.id) ? `<button type="button" class="btn-danger-ghost btn-h8 q-del-btn" data-id="${esc(q.id)}">Delete</button>` : ""}
        </div>
      </div>
    `).join("");

    box.querySelectorAll(".q-toggle-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const running = btn.dataset.run === "1";
        try {
          await api(`/api/queues/${btn.dataset.id}/${running ? "stop" : "start"}`, { method: "POST" });
          await refreshQueues();
          renderQueuesEditor();
          renderSidebar();
        } catch (err) {
          showToast(err.message, "danger");
        }
      });
    });
    box.querySelectorAll(".q-del-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await api(`/api/queues/${btn.dataset.id}`, { method: "DELETE" });
          await refreshQueues();
          renderQueuesEditor();
          renderSidebar();
        } catch (err) {
          showToast(err.message, "danger");
        }
      });
    });
  }

  function openRefreshModal(id) {
    const dl = state.downloads.get(id);
    if (!dl) return;
    state.refreshTargetId = id;
    $("refresh-target-name").textContent = `Target: ${dl.filename}`;
    $("refresh-new-url").value = dl.url || "";
    $("modal-refresh").classList.remove("hidden");
  }
  function closeRefreshModal() { $("modal-refresh").classList.add("hidden"); }

  function openPropsModal(id) {
    const dl = state.downloads.get(id);
    if (!dl) return;
    state.propsTargetId = id;
    $("props-filename").value = dl.filename || "";
    $("props-url").value = dl.url || "";
    $("props-category").value = dl.category || "General";
    populateQueueSelect($("props-queue"), dl.queue_id || "main");
    $("modal-props").classList.remove("hidden");
  }
  function closePropsModal() { $("modal-props").classList.add("hidden"); }

  function openDeleteModal(id) {
    const dl = state.downloads.get(id);
    if (!dl) return;
    state.deleteTargetId = id;
    $("delete-target-label").textContent = dl.filename;
    $("delete-from-disk").checked = false;
    $("modal-delete").classList.remove("hidden");
  }
  function closeDeleteModal() { $("modal-delete").classList.add("hidden"); }

  // ---------- Command Palette (Ctrl+K) ----------

  function getCommands() {
    return [
      { label: "New Download...", kbd: "Ctrl+N", run: () => openAddModal() },
      { label: "Pause All Active Downloads", run: () => api("/api/downloads/pause-all", { method: "POST" }).then(syncSnapshot) },
      { label: "Resume All Paused Downloads", run: () => api("/api/downloads/resume-all", { method: "POST" }).then(syncSnapshot) },
      { label: "Check GitHub Releases for Updates", run: () => { openSettingsModal("updates"); runCheckUpdates(true); } },
      { label: "Toggle Spacious List / Airy Cards View", run: () => setLayoutMode(state.settings.layout_mode === "list" ? "cards" : "list") },
      { label: "Open Appearance & Themes Studio", run: () => openThemeModal() },
      { label: "Open Queues & Scheduler", run: () => openSettingsModal("queues") },
      { label: "Open Engine Settings", run: () => openSettingsModal("general") },
      { label: "Import / Export Links", run: () => openSettingsModal("transfer") },
      { label: "Open Chrome MV3 Extension Pairing", run: () => $("ext-popover").classList.remove("hidden") },
      { label: "Clear Completed Downloads", run: () => api("/api/downloads/clear-completed", { method: "POST" }).then(syncSnapshot) },
      ...THEMES.map((t) => ({ label: `Theme: ${t.name}`, run: () => { setTheme(t.id, true); showToast(`Switched to ${t.name}`); } })),
    ];
  }

  function openCmd() {
    $("modal-cmd").classList.remove("hidden");
    $("cmd-input").value = "";
    state.cmdIndex = 0;
    renderCmdList("");
    $("cmd-input").focus();
  }
  function closeCmd() { $("modal-cmd").classList.add("hidden"); }

  function renderCmdList(query) {
    const q = (query || "").toLowerCase();
    const filtered = getCommands().filter((c) => c.label.toLowerCase().includes(q));
    if (state.cmdIndex >= filtered.length) state.cmdIndex = 0;
    const list = $("cmd-list");
    list.innerHTML = filtered.length ? filtered.map((c, idx) => `
      <button type="button" class="nav-item ${idx === state.cmdIndex ? "active" : ""}" data-cmd-idx="${idx}" style="padding:9px 12px;">
        <span class="nav-item-left">${window.FluxIcons.svg("corner-down-left", "act-ic")}<span>${esc(c.label)}</span></span>
        ${c.kbd ? `<span class="kbd-cap">${esc(c.kbd)}</span>` : ""}
      </button>
    `).join("") : `<div style="padding:18px;text-align:center;font-size:12.5px;color:var(--text-3);">No matching command</div>`;

    list.querySelectorAll("svg.act-ic").forEach((s) => { s.style.width = "14px"; s.style.height = "14px"; });
    list.querySelectorAll("[data-cmd-idx]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const item = filtered[Number(btn.dataset.cmdIdx)];
        closeCmd();
        if (item) item.run();
      });
    });
  }

  // ---------- Network & Sync ----------

  async function refreshQueues() {
    const qRes = await api("/api/queues");
    state.queues = qRes.queues || [];
  }

  async function refreshDiskSpace() {
    try {
      state.diskSpace = await api("/api/system/disk-space");
      renderStatusTotals();
    } catch (_) {}
  }

  async function syncSnapshot() {
    const [dlRes, qRes, stRes] = await Promise.all([
      api("/api/downloads"),
      api("/api/queues"),
      api("/api/stats"),
    ]);
    state.downloads.clear();
    (dlRes.downloads || []).forEach((d) => state.downloads.set(d.id, d));
    state.queues = qRes.queues || [];
    state.stats = stRes;
    if (Array.isArray(stRes.speed_history) && stRes.speed_history.length) {
      const hist = stRes.speed_history.slice(-16).map((x) => Number(x.speed_bps || 0));
      while (hist.length < 16) hist.unshift(0);
      state.sparkHistory = hist;
    }
    if (!state.selectedId && state.downloads.size) {
      state.selectedId = sortedDownloads()[0].id;
    }
    renderAll();
  }

  function connectWebSocket() {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${window.location.host}/ws?token=${encodeURIComponent(state.token)}`);
    state.ws = ws;

    ws.onopen = () => {
      state.wsConnected = true;
      renderStatusTotals();
    };
    ws.onclose = () => {
      state.wsConnected = false;
      renderStatusTotals();
      setTimeout(connectWebSocket, 1800);
    };
    ws.onmessage = (evt) => {
      let msg;
      try { msg = JSON.parse(evt.data); } catch (_) { return; }

      if (msg.type === "snapshot") {
        state.downloads.clear();
        (msg.downloads || []).forEach((d) => state.downloads.set(d.id, d));
        if (msg.queues) state.queues = msg.queues;
        if (msg.stats) state.stats = msg.stats;
        if (!state.selectedId && state.downloads.size) state.selectedId = sortedDownloads()[0].id;
        renderAll();
      } else if (msg.type === "added" || msg.type === "updated" || msg.type === "progress") {
        if (msg.download) {
          upsertDownload(msg.download);
          if (msg.type === "added" && !state.selectedId) state.selectedId = msg.download.id;
          if (msg.type === "updated" && msg.download.status === "completed") {
            showToast(`Completed ${msg.download.filename}`, "success");
          }
          renderAll();
        }
      } else if (msg.type === "captured") {
        if (msg.download) {
          upsertDownload(msg.download);
          state.selectedId = msg.download.id;
          state.activeFilter = "all";
          $("view-title").textContent = "All Downloads";
          renderAll();
          showToast(`Captured ${msg.download.filename}`, "success");
          if (msg.needs_confirm) openAddModal("", msg.download);
        }
      } else if (msg.type === "deleted") {
        state.downloads.delete(msg.id);
        if (state.selectedId === msg.id) state.selectedId = sortedDownloads()[0]?.id || null;
        renderAll();
      } else if (msg.type === "stats" && msg.stats) {
        state.stats = msg.stats;
        const speed = Number(msg.stats.total_speed_bps || 0);
        state.sparkHistory.push(speed);
        if (state.sparkHistory.length > 16) state.sparkHistory.shift();
        renderStatusTotals();
        renderSparkline();
      } else if (msg.type === "queue_updated" || msg.type === "queue_deleted") {
        refreshQueues().then(() => { renderSidebar(); renderQueuesEditor(); }).catch(() => {});
      } else if (msg.type === "settings" && msg.settings) {
        Object.assign(state.settings, msg.settings);
        applyThemeLocal(state.settings.theme);
        applyLayoutLocal(state.settings.layout_mode);
        renderAll();
      } else if (msg.type === "update_status" && msg.update) {
        state.updateInfo = msg.update;
        renderUpdateIndicators();
        if (msg.update.update_available) {
          showToast(`Update v${msg.update.latest_version} ready on GitHub`, "success");
        }
      }
    };
  }

  // ---------- Event Wiring ----------

  function bindEvents() {
    $("btn-mobile-nav").addEventListener("click", () => $("sidebar").classList.toggle("mobile-open"));
    $("btn-theme-studio").addEventListener("click", openThemeModal);
    $("btn-close-themes").addEventListener("click", closeThemeModal);
    $("btn-done-themes").addEventListener("click", closeThemeModal);
    $("modal-layout-list").addEventListener("click", () => setLayoutMode("list", true));
    $("modal-layout-cards").addEventListener("click", () => setLayoutMode("cards", true));
    $("btn-toggle-view").addEventListener("click", () => setLayoutMode(state.settings.layout_mode === "list" ? "cards" : "list", true));

    $("btn-ext-preview").addEventListener("click", () => $("ext-popover").classList.toggle("hidden"));
    $("btn-close-ext").addEventListener("click", () => $("ext-popover").classList.add("hidden"));
    $("btn-open-ext-folder").addEventListener("click", async () => {
      try {
        if (window.pywebview?.api?.open_extension_folder) {
          await window.pywebview.api.open_extension_folder();
          return;
        }
        await api("/api/native/open-extension-folder", { method: "POST" });
      } catch (err) {
        showToast(err.message, "danger");
      }
    });
    $("btn-register-ext").addEventListener("click", async () => {
      const extId = $("ext-id-input").value.trim().toLowerCase();
      try {
        await api("/api/native/register-extension", { method: "POST", body: JSON.stringify({ extension_id: extId }) });
        showToast("Extension paired with Windows Native Messaging", "success");
        $("ext-popover").classList.add("hidden");
      } catch (err) {
        showToast(err.message, "danger");
      }
    });

    $("btn-settings").addEventListener("click", () => openSettingsModal("general"));
    $("btn-update-pill").addEventListener("click", () => openSettingsModal("updates"));
    $("status-version-btn").addEventListener("click", () => openSettingsModal("updates"));
    $("btn-close-settings").addEventListener("click", closeSettingsModal);
    document.querySelectorAll("#modal-settings .tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchSettingsTab(btn.dataset.tab));
    });

    $("btn-add-download").addEventListener("click", () => openAddModal());
    $("btn-close-add").addEventListener("click", closeAddModal);
    $("btn-cancel-add").addEventListener("click", closeAddModal);
    $("btn-open-cmd").addEventListener("click", openCmd);

    $("search-input").addEventListener("input", (e) => {
      state.search = e.target.value;
      renderDownloads();
    });
    $("search-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && /^(https?|ftps?):\/\//i.test(e.target.value.trim())) {
        const url = e.target.value.trim();
        e.target.value = "";
        state.search = "";
        renderDownloads();
        openAddModal(url);
      }
    });

    $("btn-start-queue").addEventListener("click", async () => {
      try {
        for (const q of state.queues) {
          if (!q.is_running) await api(`/api/queues/${q.id}/start`, { method: "POST" });
        }
        await api("/api/downloads/resume-all", { method: "POST" });
        await syncSnapshot();
        showToast("All queues started", "success");
      } catch (err) {
        showToast(err.message, "danger");
      }
    });

    $("btn-pause-all").addEventListener("click", async () => {
      try {
        await api("/api/downloads/pause-all", { method: "POST" });
        await syncSnapshot();
        showToast("Paused all active downloads");
      } catch (err) {
        showToast(err.message, "danger");
      }
    });

    $("btn-resume-all").addEventListener("click", async () => {
      try {
        await api("/api/downloads/resume-all", { method: "POST" });
        await syncSnapshot();
        showToast("Resumed paused downloads", "success");
      } catch (err) {
        showToast(err.message, "danger");
      }
    });

    $("btn-speed-limit").addEventListener("click", async () => {
      const steps = [0, 10 * 1024 * 1024, 5 * 1024 * 1024, 2 * 1024 * 1024];
      const cur = Number(state.settings.global_speed_limit_bps || 0);
      const next = steps[(steps.indexOf(cur) + 1) % steps.length];
      try {
        const res = await api("/api/settings", { method: "PUT", body: JSON.stringify({ global_speed_limit_bps: next }) });
        if (res.settings) Object.assign(state.settings, res.settings);
        renderStatusTotals();
        showToast(next ? `Speed cap set to ${(next / (1024 * 1024)).toFixed(0)} MB/s` : "Speed limit removed");
      } catch (err) {
        showToast(err.message, "danger");
      }
    });

    $("btn-clear-done").addEventListener("click", async () => {
      try {
        const res = await api("/api/downloads/clear-completed", { method: "POST" });
        await syncSnapshot();
        showToast(`Cleared ${res.removed || 0} completed item(s)`);
      } catch (err) {
        showToast(err.message, "danger");
      }
    });

    // Add / Confirm Download form
    async function submitAddForm(startNow) {
      const lines = $("input-url").value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
      const valid = lines.filter((u) => /^(https?|ftps?):\/\//i.test(u));
      if (!valid.length) {
        $("url-error").classList.remove("hidden");
        return;
      }
      $("url-error").classList.add("hidden");

      const filename = $("input-filename").value.trim();
      const saveDir = $("input-save-dir").value.trim();
      const category = $("input-category").value;
      const queueId = $("input-queue").value || "main";
      const maxConns = Math.max(1, Math.min(32, parseInt($("input-connections").value || "8", 10) || 8));
      const variantUrl = $("select-media-variant").value;

      try {
        if (state.confirmDownloadId) {
          const res = await api(`/api/downloads/${state.confirmDownloadId}/confirm`, {
            method: "POST",
            body: JSON.stringify({ filename, save_dir: saveDir, category, queue_id: queueId, start_now: startNow }),
          });
          if (res.download) {
            upsertDownload(res.download);
            state.selectedId = res.download.id;
          }
          closeAddModal();
          renderAll();
          return;
        }

        if (valid.length > 1) {
          const res = await api("/api/downloads/batch", {
            method: "POST",
            body: JSON.stringify({
              items: valid.map((url) => ({ url, max_connections: maxConns })),
              queue_id: queueId,
              save_dir: saveDir,
              category,
              auto_start: startNow,
            }),
          });
          (res.downloads || []).forEach((d) => upsertDownload(d, { onlyIfAbsent: true }));
          if (res.downloads?.[0]) state.selectedId = res.downloads[0].id;
          showToast(`Added ${res.count || valid.length} downloads`, "success");
        } else {
          const chosenUrl = variantUrl || valid[0];
          const res = await api("/api/downloads", {
            method: "POST",
            body: JSON.stringify({
              url: chosenUrl,
              filename,
              save_dir: saveDir,
              category,
              queue_id: queueId,
              max_connections: maxConns,
              auto_start: startNow,
            }),
          });
          if (res.download) {
            upsertDownload(res.download, { onlyIfAbsent: true });
            state.selectedId = res.download.id;
            showToast(startNow ? `Started ${res.download.filename}` : `Queued ${res.download.filename}`, "success");
          }
        }
        closeAddModal();
        renderAll();
      } catch (err) {
        showToast(err.message, "danger");
      }
    }

    $("form-add-download").addEventListener("submit", (e) => {
      e.preventDefault();
      submitAddForm(true);
    });
    $("btn-queue-later").addEventListener("click", () => submitAddForm(false));

    $("btn-inspect-media").addEventListener("click", async () => {
      const firstUrl = $("input-url").value.split(/\r?\n/).map((s) => s.trim()).find((u) => /^https?:\/\//i.test(u));
      if (!firstUrl) {
        $("url-error").classList.remove("hidden");
        return;
      }
      try {
        const res = await api("/api/media/inspect", { method: "POST", body: JSON.stringify({ url: firstUrl }) });
        const vars = res.variants || [];
        if (!vars.length) {
          showToast("No adaptive HLS/DASH variants found; direct download ready");
          return;
        }
        $("select-media-variant").innerHTML = vars.map((v) => `<option value="${esc(v.url)}">${esc(v.label || v.resolution || v.url)}</option>`).join("");
        $("media-variants-box").classList.remove("hidden");
        showToast(`Detected ${vars.length} stream quality variant(s)`, "success");
      } catch (err) {
        showToast(err.message, "danger");
      }
    });

    $("btn-browse-add-dir").addEventListener("click", async () => {
      try {
        const folder = window.pywebview?.api?.pick_folder
          ? await window.pywebview.api.pick_folder($("input-save-dir").value)
          : (await api("/api/native/pick-folder", { method: "POST", body: JSON.stringify({ initial_dir: $("input-save-dir").value }) })).path;
        if (folder) $("input-save-dir").value = folder;
      } catch (_) {}
    });

    $("btn-browse-settings-dir").addEventListener("click", async () => {
      try {
        const folder = window.pywebview?.api?.pick_folder
          ? await window.pywebview.api.pick_folder($("set-download-dir").value)
          : (await api("/api/native/pick-folder", { method: "POST", body: JSON.stringify({ initial_dir: $("set-download-dir").value }) })).path;
        if (folder) $("set-download-dir").value = folder;
      } catch (_) {}
    });

    $("tab-general").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await api("/api/settings", {
          method: "PUT",
          body: JSON.stringify({
            download_dir: $("set-download-dir").value.trim(),
            max_connections_per_download: parseInt($("set-max-conns").value || "8", 10),
            global_speed_limit_bps: Math.max(0, parseInt($("set-speed-cap").value || "0", 10)) * 1024,
            default_collision_policy: $("set-collision").value,
            auto_categorize: $("set-auto-cat").checked,
            close_to_tray: $("set-close-tray").checked,
            bring_to_front_on_capture: $("set-bring-front").checked,
            show_file_info_dialog: $("set-confirm-sheet").checked,
            start_with_windows: $("set-start-windows").checked,
            show_mini_download_popup: $("set-mini-popup").checked,
          }),
        });
        if (res.settings) Object.assign(state.settings, res.settings);
        renderStatusTotals();
        refreshDiskSpace();
        showToast("Settings saved", "success");
      } catch (err) {
        showToast(err.message, "danger");
      }
    });

    $("form-new-queue").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await api("/api/queues", {
          method: "POST",
          body: JSON.stringify({
            name: $("new-queue-name").value.trim(),
            max_concurrent: parseInt($("new-queue-conc").value || "3", 10),
          }),
        });
        $("new-queue-name").value = "";
        await refreshQueues();
        renderQueuesEditor();
        renderSidebar();
        showToast("Queue created", "success");
      } catch (err) {
        showToast(err.message, "danger");
      }
    });

    $("btn-check-updates").addEventListener("click", () => runCheckUpdates(true));
    $("upd-auto-check").addEventListener("change", async (e) => {
      try {
        await api("/api/settings", { method: "PUT", body: JSON.stringify({ auto_check_updates: e.target.checked }) });
        state.settings.auto_check_updates = e.target.checked;
      } catch (_) {}
    });

    $("btn-run-import").addEventListener("click", async () => {
      const content = $("import-text").value.trim();
      if (!content) return;
      try {
        const res = await api("/api/import", { method: "POST", body: JSON.stringify({ content, auto_start: true }) });
        $("import-text").value = "";
        (res.downloads || []).forEach((d) => upsertDownload(d, { onlyIfAbsent: true }));
        closeSettingsModal();
        renderAll();
        showToast(`Imported ${res.count || 0} download(s)`, "success");
      } catch (err) {
        showToast(err.message, "danger");
      }
    });

    $("btn-export-txt").addEventListener("click", () => {
      window.open(`${state.baseUrl}/api/export?format=txt&token=${encodeURIComponent(state.token)}`, "_blank");
    });
    $("btn-export-json").addEventListener("click", () => {
      window.open(`${state.baseUrl}/api/export?format=json&token=${encodeURIComponent(state.token)}`, "_blank");
    });

    $("btn-close-refresh").addEventListener("click", closeRefreshModal);
    $("form-refresh-link").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await api(`/api/downloads/${state.refreshTargetId}/refresh-url`, {
          method: "POST",
          body: JSON.stringify({ new_url: $("refresh-new-url").value.trim() }),
        });
        if (res.download) upsertDownload(res.download);
        closeRefreshModal();
        renderAll();
        showToast("Link refreshed — resuming", "success");
      } catch (err) {
        showToast(err.message, "danger");
      }
    });
    $("btn-arm-browser-refresh").addEventListener("click", async () => {
      try {
        await api(`/api/refresh-mode/${state.refreshTargetId}`, { method: "POST" });
        closeRefreshModal();
        showToast("Armed Refresh Mode — re-trigger download in Chrome", "info");
      } catch (err) {
        showToast(err.message, "danger");
      }
    });

    $("btn-close-props").addEventListener("click", closePropsModal);
    $("btn-cancel-props").addEventListener("click", closePropsModal);
    $("form-props").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await api(`/api/downloads/${state.propsTargetId}`, {
          method: "PATCH",
          body: JSON.stringify({
            filename: $("props-filename").value.trim(),
            url: $("props-url").value.trim(),
            category: $("props-category").value,
            queue_id: $("props-queue").value,
          }),
        });
        if (res.download) upsertDownload(res.download);
        closePropsModal();
        renderAll();
        showToast("Download properties updated", "success");
      } catch (err) {
        showToast(err.message, "danger");
      }
    });

    $("btn-cancel-delete").addEventListener("click", closeDeleteModal);
    $("btn-confirm-delete").addEventListener("click", async () => {
      const id = state.deleteTargetId;
      const delDisk = $("delete-from-disk").checked;
      try {
        await api(`/api/downloads/${id}?delete_file=${delDisk ? "true" : "false"}`, { method: "DELETE" });
        state.downloads.delete(id);
        if (state.selectedId === id) state.selectedId = sortedDownloads()[0]?.id || null;
        closeDeleteModal();
        renderAll();
        showToast("Download removed");
      } catch (err) {
        showToast(err.message, "danger");
      }
    });

    $("cmd-input").addEventListener("input", (e) => {
      state.cmdIndex = 0;
      renderCmdList(e.target.value);
    });
    $("cmd-input").addEventListener("keydown", (e) => {
      const btns = Array.from(document.querySelectorAll("#cmd-list [data-cmd-idx]"));
      if (e.key === "ArrowDown") {
        e.preventDefault();
        state.cmdIndex = Math.min(btns.length - 1, state.cmdIndex + 1);
        renderCmdList($("cmd-input").value);
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        state.cmdIndex = Math.max(0, state.cmdIndex - 1);
        renderCmdList($("cmd-input").value);
      } else if (e.key === "Enter" && btns[state.cmdIndex]) {
        e.preventDefault();
        btns[state.cmdIndex].click();
      }
    });

    // Global keyboard shortcuts
    window.addEventListener("keydown", (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        openCmd();
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "n") {
        e.preventDefault();
        openAddModal();
      } else if (e.key === "Escape") {
        closeCmd();
        closeAddModal();
        closeThemeModal();
        closeSettingsModal();
        closeRefreshModal();
        closePropsModal();
        closeDeleteModal();
        $("ext-popover").classList.add("hidden");
      }
    });

    // Click backdrop to close modals
    document.querySelectorAll(".modal-backdrop").forEach((bd) => {
      bd.addEventListener("click", (e) => {
        if (e.target === bd) bd.classList.add("hidden");
      });
    });
  }

  // ---------- Bootstrap ----------

  async function init() {
    hydrateIcons(document);
    try {
      const savedTheme = localStorage.getItem("fluxget_theme");
      if (savedTheme) applyThemeLocal(savedTheme);
      const savedLayout = localStorage.getItem("fluxget_layout");
      if (savedLayout) applyLayoutLocal(savedLayout);
    } catch (_) {}

    bindEvents();

    try {
      const boot = await fetch(`${state.baseUrl}/api/bootstrap`).then((r) => r.json());
      state.token = boot.api_token || "";

      const [healthRes, setRes] = await Promise.all([
        fetch(`${state.baseUrl}/api/health`).then((r) => r.json()),
        api("/api/settings"),
      ]);
      if (healthRes?.version) state.appVersion = healthRes.version;
      if (setRes?.settings) {
        Object.assign(state.settings, setRes.settings);
        applyThemeLocal(state.settings.theme);
        applyLayoutLocal(state.settings.layout_mode);
      }

      await syncSnapshot();
      refreshDiskSpace();
      setInterval(refreshDiskSpace, 30000);
      connectWebSocket();

      // Check cached startup update result cleanly without forcing external request if disabled
      api("/api/updates/check?force=0").then((u) => {
        if (u?.update) {
          state.updateInfo = u.update;
          renderUpdateIndicators();
        }
      }).catch(() => {});
    } catch (err) {
      showToast(`Daemon connection failed: ${err.message}`, "danger");
      renderAll();
    }
  }

  document.addEventListener("DOMContentLoaded", init);
})();
