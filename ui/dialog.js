(() => {
  const params = new URLSearchParams(window.location.search);
  const mode = (params.get("mode") || "progress").toLowerCase();
  const targetId = params.get("id") || "";

  let apiToken = "";
  let ws = null;
  let currentDl = null;
  let allDownloads = new Map();
  let queues = [];
  let settings = {};
  let detailsVisible = true;
  let userEditedDir = false;
  let emaSpeed = 0;
  let startedAtMs = Date.now();
  let zeroSpeedSinceMs = 0;
  let whenDoneTriggered = false;
  let powerTimer = null;
  let completeAutoTimer = null;
  let completeHovered = false;

  const $ = (id) => document.getElementById(id);

  function applyTheme(themeName) {
    const t = String(themeName || "obsidian").toLowerCase();
    const isLight = t === "light" || t === "daylight" || t === "studio";
    document.documentElement.setAttribute("data-theme", isLight ? "light" : "dark");
    if (["obsidian", "fluent", "daylight", "aurora", "nordic", "studio"].includes(t)) {
      document.documentElement.setAttribute("data-palette", t);
    }
  }

  function middleEllipsis(text, maxLen = 62) {
    const s = String(text || "");
    if (s.length <= maxLen) return s;
    const head = Math.ceil((maxLen - 3) * 0.56);
    const tail = Math.floor((maxLen - 3) * 0.44);
    return `${s.slice(0, head)}...${s.slice(s.length - tail)}`;
  }

  function formatBytes(bytes) {
    const n = Number(bytes);
    if (!Number.isFinite(n) || n < 0) return "Size unknown";
    if (n === 0) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let val = n;
    let idx = 0;
    while (val >= 1024 && idx < units.length - 1) {
      val /= 1024;
      idx++;
    }
    const dec = idx === 0 ? 0 : val >= 10 ? 1 : 2;
    const str = Number(val.toFixed(dec)).toString();
    return `${str} ${units[idx]}`;
  }

  function formatSpeed(bps) {
    const n = Number(bps || 0);
    if (!Number.isFinite(n) || n <= 0) return "—";
    const kbps = n / 1024;
    if (kbps < 1024) return `${kbps.toFixed(kbps >= 10 ? 0 : 1)} KB/s`;
    return `${(kbps / 1024).toFixed(1)} MB/s`;
  }

  function formatEta(seconds, pct) {
    if (!Number.isFinite(seconds) || seconds < 0) return "—";
    if (Date.now() - startedAtMs < 5000 || pct < 1) return "—";
    if (seconds < 1) return "Finishing…";
    if (seconds < 90) return `${Math.ceil(seconds)} s`;
    const mins = Math.round(seconds / 60);
    if (mins < 90) return `${mins} m`;
    const hrs = Math.floor(mins / 60);
    const remM = mins % 60;
    return `${hrs} h ${remM} m`;
  }

  async function apiFetch(path, opts = {}) {
    const headers = { ...(opts.headers || {}) };
    if (apiToken) headers["X-FluxGet-Token"] = apiToken;
    const res = await fetch(path, { ...opts, headers });
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try {
        const body = await res.json();
        detail = body.detail || detail;
      } catch {
        // ignore
      }
      throw new Error(detail);
    }
    return res.json();
  }

  function closePopup() {
    if (window.pywebview?.api?.close_self) {
      window.pywebview.api.close_self();
    } else {
      window.close();
    }
  }

  function setNativeTitle(title) {
    document.title = title;
    if (window.pywebview?.api?.set_title) {
      window.pywebview.api.set_title(title);
    }
  }

  // ---- Mode: Download File Info (§5.2) ----
  function fileTagFromName(name) {
    const ext = String(name || "").split(".").pop()?.toLowerCase() || "";
    if (["zip", "rar", "7z", "tar", "gz", "xz"].includes(ext)) return "Z";
    if (["mp4", "mkv", "webm", "mov", "avi"].includes(ext)) return "▶";
    if (["mp3", "flac", "wav", "m4a", "ogg"].includes(ext)) return "♪";
    if (["pdf", "doc", "docx", "txt", "xlsx"].includes(ext)) return "D";
    if (["exe", "msi", "iso", "apk"].includes(ext)) return "⚙";
    return "F";
  }

  async function checkDiskSpaceForInfo(saveDir, totalBytes) {
    try {
      const info = await apiFetch(`/api/system/disk-space?path=${encodeURIComponent(saveDir || "")}`);
      const warn = $("info-disk-warn");
      const startBtn = $("info-start");
      if (totalBytes > 0 && info.free_bytes < totalBytes) {
        warn.textContent = `Needs ${formatBytes(totalBytes)}, only ${formatBytes(info.free_bytes)} free on ${info.drive}.`;
        warn.classList.remove("hidden");
        startBtn.textContent = "Start anyway";
      } else {
        warn.classList.add("hidden");
        startBtn.innerHTML = "Start &#9654;";
      }
    } catch {
      // ignore
    }
  }

  function renderInfoView(dl) {
    if (!dl) return;
    currentDl = dl;
    $("info-file-icon").textContent = fileTagFromName(dl.filename);
    $("info-title").textContent = dl.filename || "Download";

    let host = "";
    try {
      host = new URL(dl.final_url || dl.url).hostname;
    } catch {
      host = "";
    }
    const sizeText = dl.total_bytes > 0 ? formatBytes(dl.total_bytes) : "Size unknown";
    const resumeText = dl.supports_range ? "Resumable" : (dl.total_bytes > 0 ? "No resume" : "Probing...");
    $("info-sub").textContent = [sizeText, resumeText, host].filter(Boolean).join(" · ");
    $("info-sub").classList.toggle("skeleton-line", dl.total_bytes <= 0);
    const urlEl = $("info-url");
    if (urlEl) {
      urlEl.textContent = dl.final_url || dl.url || "";
      urlEl.title = dl.final_url || dl.url || "";
    }

    if (!$("info-filename").value || $("info-filename").dataset.hydrated !== "1") {
      $("info-filename").value = dl.filename || "";
      $("info-filename").dataset.hydrated = "1";
    }
    if (!$("info-savedir").value) {
      $("info-savedir").value = dl.save_dir || "";
    }
    if ($("info-category").value !== (dl.category || "General") && !$("info-category").dataset.dirty) {
      $("info-category").value = dl.category || "General";
    }
    $("info-dont-ask-text").textContent = `Don't ask me again for ${$("info-category").value || "General"}`;
    checkDiskSpaceForInfo($("info-savedir").value, dl.total_bytes || -1);
  }

  async function initInfoMode() {
    $("view-info").classList.remove("hidden");
    setNativeTitle("Download file — FluxGet");

    const catSel = $("info-category");
    const cats = Object.keys(settings.categories || {
      Compressed: {},
      Documents: {},
      Music: {},
      Programs: {},
      Video: {},
      General: {},
    });
    catSel.innerHTML = cats.map((c) => `<option value="${c}">${c}</option>`).join("");

    const qSel = $("info-queue");
    qSel.innerHTML = `<option value="main">None (start now)</option>` +
      queues.map((q) => `<option value="${q.id}">${q.name}</option>`).join("");

    catSel.addEventListener("change", () => {
      catSel.dataset.dirty = "1";
      const chosen = catSel.value;
      $("info-dont-ask-text").textContent = `Don't ask me again for ${chosen}`;
      if (!userEditedDir && settings.download_dir) {
        const sub = settings.categories?.[chosen]?.subdir || chosen;
        const sep = settings.download_dir.includes("\\") ? "\\" : "/";
        $("info-savedir").value = settings.auto_categorize ? `${settings.download_dir}${sep}${sub}` : settings.download_dir;
        checkDiskSpaceForInfo($("info-savedir").value, currentDl?.total_bytes || -1);
      }
    });

    $("info-savedir").addEventListener("input", () => {
      userEditedDir = true;
      checkDiskSpaceForInfo($("info-savedir").value, currentDl?.total_bytes || -1);
    });

    $("info-browse").addEventListener("click", async () => {
      const initial = $("info-savedir").value.trim();
      let chosen = "";
      if (window.pywebview?.api?.pick_folder) {
        chosen = await window.pywebview.api.pick_folder(initial);
      } else {
        const res = await apiFetch("/api/native/pick-folder", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ initial_dir: initial }),
        });
        chosen = res.path || "";
      }
      if (chosen) {
        userEditedDir = true;
        $("info-savedir").value = chosen;
        checkDiskSpaceForInfo(chosen, currentDl?.total_bytes || -1);
      }
    });

    async function submitConfirm(startNow) {
      $("info-start").disabled = true;
      $("info-later").disabled = true;
      await apiFetch(`/api/downloads/${encodeURIComponent(targetId)}/confirm`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          filename: $("info-filename").value.trim(),
          save_dir: $("info-savedir").value.trim(),
          category: $("info-category").value,
          queue_id: $("info-queue").value || "main",
          description: $("info-desc").value.trim(),
          start_now: startNow,
          skip_category_future: $("info-dont-ask").checked,
        }),
      });
      closePopup();
    }

    $("form-info").addEventListener("submit", (e) => {
      e.preventDefault();
      submitConfirm(true).catch(() => closePopup());
    });
    $("info-later").addEventListener("click", () => {
      submitConfirm(false).catch(() => closePopup());
    });
    $("info-cancel").addEventListener("click", async () => {
      await apiFetch(`/api/downloads/${encodeURIComponent(targetId)}`, { method: "DELETE" }).catch(() => {});
      closePopup();
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        e.preventDefault();
        $("info-cancel").click();
      } else if (e.key === "Enter" && !e.shiftKey && !e.ctrlKey && !e.altKey) {
        const tag = (document.activeElement?.tagName || "").toLowerCase();
        const id = document.activeElement?.id || "";
        if (tag !== "button" || id === "info-start") {
          e.preventDefault();
          submitConfirm(true).catch(() => closePopup());
        }
      } else if (e.key === "Tab") {
        const focusable = Array.from(
          $("view-info").querySelectorAll('input:not([disabled]), select:not([disabled]), button:not([disabled])')
        ).filter((el) => el.offsetParent !== null);
        if (focusable.length) {
          const first = focusable[0];
          const last = focusable[focusable.length - 1];
          if (e.shiftKey && document.activeElement === first) {
            e.preventDefault();
            last.focus();
          } else if (!e.shiftKey && document.activeElement === last) {
            e.preventDefault();
            first.focus();
          }
        }
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "l") {
        e.preventDefault();
        $("info-later").click();
      } else if (e.altKey && e.key.toLowerCase() === "n") {
        e.preventDefault();
        $("info-filename").focus();
        $("info-filename").select();
      }
    });

    if (targetId) {
      const data = await apiFetch(`/api/downloads/${encodeURIComponent(targetId)}`);
      renderInfoView(data.download);
    }
    setTimeout(() => $("info-start")?.focus(), 40);
  }

  // ---- Mode: Download Progress (§5.3) ----
  function renderSegmentMap(dl) {
    const map = $("prog-seg-map");
    const cellsCount = 100;
    const total = Number(dl.total_bytes || 0);
    const segs = Array.isArray(dl.segments) ? [...dl.segments].sort((a, b) => a.start_byte - b.start_byte) : [];

    if (map.childElementCount !== cellsCount) {
      map.innerHTML = "";
      for (let i = 0; i < cellsCount; i++) {
        const d = document.createElement("div");
        d.className = "seg-cell";
        map.appendChild(d);
      }
    }

    const cells = map.children;
    if (total <= 0 || segs.length === 0) {
      const doneCells = dl.status === "completed" ? cellsCount : 0;
      for (let i = 0; i < cellsCount; i++) {
        cells[i].className = i < doneCells ? "seg-cell done" : "seg-cell";
      }
      $("prog-conn-body").innerHTML = "";
      return;
    }

    for (let i = 0; i < cellsCount; i++) {
      const cellStart = (i / cellsCount) * total;
      const cellEnd = ((i + 1) / cellsCount) * total;
      let cls = "seg-cell";
      let tip = `${i}%–${i + 1}%`;
      for (const s of segs) {
        if (s.end_byte < cellStart || s.start_byte > cellEnd) continue;
        if (cellEnd <= s.current_byte || s.status === "completed") {
          cls = "seg-cell done";
        } else if (s.status === "active" && cellStart <= s.current_byte + Math.max(total / cellsCount, 65536)) {
          cls = "seg-cell active";
        }
        tip = `Connection ${s.seg_index + 1} · ${formatBytes(s.start_byte)}–${formatBytes(s.end_byte)}`;
        break;
      }
      cells[i].className = cls;
      cells[i].title = tip;
    }

    $("prog-conn-body").innerHTML = segs
      .map((s) => {
        const stTotal = Math.max(1, s.total || (s.end_byte - s.start_byte + 1));
        const pct = Math.min(100, Math.round(((s.downloaded || 0) / stTotal) * 100));
        return `<tr><td>#${s.seg_index + 1}</td><td>${formatBytes(s.start_byte)}–${formatBytes(s.end_byte)}</td><td>${pct}%</td><td>${s.status}</td></tr>`;
      })
      .join("");
  }

  function triggerWhenDoneActions(dl) {
    if (whenDoneTriggered || dl.status !== "completed") return;
    whenDoneTriggered = true;

    if ($("done-open-file").checked && dl.final_path) {
      if (window.pywebview?.api?.open_file) {
        window.pywebview.api.open_file(dl.final_path);
      } else {
        apiFetch("/api/native/open-file", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ download_id: dl.id }),
        }).catch(() => {});
      }
    }

    const power = $("done-power-action").value;
    if (power && power !== "none") {
      let rem = 60;
      const box = $("done-countdown-box");
      const txt = $("done-countdown-text");
      box.classList.remove("hidden");
      const verb = power === "shutdown" ? "shut down" : power === "sleep" ? "sleep" : "exit";
      txt.textContent = `FluxGet will ${verb} in ${rem} seconds.`;
      powerTimer = setInterval(() => {
        rem -= 1;
        txt.textContent = `FluxGet will ${verb} in ${rem} seconds.`;
        if (rem <= 0) {
          clearInterval(powerTimer);
          window.pywebview?.api?.run_when_done?.(power);
        }
      }, 1000);
    }
  }

  function renderProgressView(dl) {
    if (!dl) return;
    currentDl = dl;
    const total = Number(dl.total_bytes || -1);
    const done = Number(dl.downloaded_bytes || 0);
    const pct = dl.status === "completed" ? 100 : (total > 0 ? Math.min(100, (done / total) * 100) : 0);

    const rawSpeed = Number(dl.speed_bps || 0);
    if (dl.status === "downloading") {
      emaSpeed = emaSpeed === 0 ? rawSpeed : (emaSpeed * 0.6 + rawSpeed * 0.4);
      if (rawSpeed <= 0) {
        if (!zeroSpeedSinceMs) zeroSpeedSinceMs = Date.now();
      } else {
        zeroSpeedSinceMs = 0;
      }
    } else {
      emaSpeed = 0;
      zeroSpeedSinceMs = 0;
    }

    const pctLabel = dl.status === "completed" ? "100%" : `${pct.toFixed(1)}%`;
    setNativeTitle(`${pctLabel}  ${dl.filename || "Download"}`);
    $("prog-url").textContent = middleEllipsis(dl.final_url || dl.url, 68);
    $("prog-url").title = dl.final_url || dl.url;

    const fill = $("prog-bar-fill");
    const bar = $("prog-bar");
    bar.setAttribute("aria-valuenow", String(Math.round(pct)));
    fill.className = "progress-fill";
    if (dl.status === "probing") {
      fill.classList.add("indeterminate");
    } else {
      fill.style.width = `${pct.toFixed(1)}%`;
      if (dl.status === "paused") fill.classList.add("paused");
      else if (dl.status === "error" || dl.status === "expired") fill.classList.add("failed");
      else if (dl.status === "completed") fill.classList.add("complete");
    }

    let statusText = "Queued";
    if (dl.status === "probing") statusText = "Connecting…";
    else if (dl.status === "merging") statusText = "Merging segments…";
    else if (dl.status === "muxing") statusText = "Muxing stream…";
    else if (dl.status === "downloading") {
      statusText = (zeroSpeedSinceMs && Date.now() - zeroSpeedSinceMs > 5000) ? "Waiting for data…" : "Receiving data…";
    } else if (dl.status === "paused") statusText = `Paused · ${Math.round(pct)}%`;
    else if (dl.status === "completed") statusText = "Complete";
    else if (dl.status === "expired") statusText = "Failed · link expired";
    else if (dl.status === "error") statusText = `Failed · ${dl.error_message || "error"}`;

    $("prog-status").textContent = statusText;
    $("prog-size").textContent = total > 0 ? formatBytes(total) : "Size unknown";
    $("prog-downloaded").textContent = total > 0 ? `${formatBytes(done)} (${pct.toFixed(1)}%)` : formatBytes(done);
    $("prog-speed").textContent = dl.status === "downloading" ? formatSpeed(emaSpeed) : "—";
    const etaSec = (dl.status === "downloading" && total > done && emaSpeed > 0) ? (total - done) / emaSpeed : -1;
    $("prog-eta").textContent = dl.status === "downloading" ? formatEta(etaSec, pct) : "—";
    $("prog-resume").textContent = dl.supports_range ? "Yes" : "No";

    const pauseBtn = $("prog-pause");
    const refreshBtn = $("prog-refresh-link");
    refreshBtn.classList.toggle("hidden", dl.status !== "expired");
    if (dl.status === "paused" || dl.status === "error") {
      pauseBtn.textContent = "Resume";
      pauseBtn.disabled = false;
    } else if (dl.status === "completed") {
      pauseBtn.textContent = "Open file";
      pauseBtn.disabled = false;
    } else {
      pauseBtn.textContent = dl.supports_range ? "Pause" : "Stop";
      pauseBtn.disabled = dl.status === "expired";
    }

    renderSegmentMap(dl);
    triggerWhenDoneActions(dl);
  }

  async function initProgressMode() {
    $("view-progress").classList.remove("hidden");

    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".tab-btn").forEach((b) => {
          const active = b === btn;
          b.classList.toggle("active", active);
          b.setAttribute("aria-selected", String(active));
        });
        const targetTab = btn.dataset.tab;
        ["status", "limit", "done"].forEach((t) => {
          $(`tab-${t}`).classList.toggle("hidden", t !== targetTab);
        });
      });
    });

    $("prog-toggle-details").addEventListener("click", () => {
      detailsVisible = !detailsVisible;
      $("prog-details-box").classList.toggle("hidden", !detailsVisible);
      $("prog-toggle-details").innerHTML = detailsVisible ? "&#9662; Hide details" : "&#9656; Show details";
      window.pywebview?.api?.resize_self?.(510, detailsVisible ? 385 : 225);
    });

    $("prog-pause").addEventListener("click", async () => {
      if (!currentDl) return;
      if (currentDl.status === "completed") {
        window.pywebview?.api?.open_file?.(currentDl.final_path);
        return;
      }
      const action = (currentDl.status === "paused" || currentDl.status === "error") ? "resume" : "pause";
      const res = await apiFetch(`/api/downloads/${encodeURIComponent(targetId)}/${action}`, { method: "POST" });
      renderProgressView(res.download);
    });

    $("prog-refresh-link").addEventListener("click", () => {
      window.pywebview?.api?.focus_main?.();
    });

    $("prog-hide").addEventListener("click", closePopup);

    $("prog-cancel").addEventListener("click", async () => {
      const doneBytes = Number(currentDl?.downloaded_bytes || 0);
      if (doneBytes > 10 * 1024 * 1024) {
        $("cancel-confirm-bar").classList.remove("hidden");
        return;
      }
      await apiFetch(`/api/downloads/${encodeURIComponent(targetId)}?delete_file=true`, { method: "DELETE" }).catch(() => {});
      closePopup();
    });

    $("cancel-keep").addEventListener("click", async () => {
      await apiFetch(`/api/downloads/${encodeURIComponent(targetId)}/pause`, { method: "POST" }).catch(() => {});
      closePopup();
    });
    $("cancel-delete").addEventListener("click", async () => {
      await apiFetch(`/api/downloads/${encodeURIComponent(targetId)}?delete_file=true`, { method: "DELETE" }).catch(() => {});
      closePopup();
    });
    $("cancel-back").addEventListener("click", () => {
      $("cancel-confirm-bar").classList.add("hidden");
    });

    // Log-scale slider 50 KB/s to 100 MB/s
    function sliderToKbps(val) {
      const minLog = Math.log10(50);
      const maxLog = Math.log10(102400);
      return Math.round(Math.pow(10, minLog + ((Number(val) / 100) * (maxLog - minLog))));
    }
    $("limit-slider").addEventListener("input", () => {
      $("limit-enabled").checked = true;
      const kbps = sliderToKbps($("limit-slider").value);
      $("limit-kbps").value = String(kbps);
      $("limit-human").textContent = `${kbps >= 1024 ? (kbps / 1024).toFixed(1) + " MB/s" : kbps + " KB/s"}`;
    });
    $("limit-kbps").addEventListener("input", () => {
      const kbps = Number($("limit-kbps").value || 0);
      $("limit-human").textContent = $("limit-enabled").checked && kbps > 0 ? `${kbps} KB/s` : "Unlimited";
    });
    $("limit-apply").addEventListener("click", async () => {
      const kbps = $("limit-enabled").checked ? Math.max(0, Number($("limit-kbps").value || 0)) : 0;
      const res = await apiFetch(`/api/downloads/${encodeURIComponent(targetId)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ speed_limit_bps: kbps * 1024 }),
      });
      renderProgressView(res.download);
    });

    $("done-show-complete").checked = settings.show_complete_dialog !== false;
    $("done-show-complete").addEventListener("change", () => {
      apiFetch("/api/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ show_complete_dialog: $("done-show-complete").checked }),
      }).catch(() => {});
    });
    $("done-cancel-power").addEventListener("click", () => {
      if (powerTimer) clearInterval(powerTimer);
      $("done-power-action").value = "none";
      $("done-countdown-box").classList.add("hidden");
    });

    if (targetId) {
      const data = await apiFetch(`/api/downloads/${encodeURIComponent(targetId)}`);
      renderProgressView(data.download);
    }
  }

  // ---- Mode: Batch Active Downloads (§Δ4) ----
  function renderBatchView() {
    const activeStates = new Set(["queued", "probing", "downloading", "merging", "muxing", "paused"]);
    const rows = Array.from(allDownloads.values()).filter((d) => activeStates.has(d.status));
    $("batch-summary").textContent = `${rows.length} transfer${rows.length === 1 ? "" : "s"}`;
    const list = $("batch-list");
    list.innerHTML = rows
      .map((dl) => {
        const total = Number(dl.total_bytes || -1);
        const done = Number(dl.downloaded_bytes || 0);
        const pct = total > 0 ? Math.min(100, (done / total) * 100) : 0;
        const speed = dl.status === "downloading" ? formatSpeed(dl.speed_bps) : dl.status;
        return `
          <div class="batch-row" data-id="${dl.id}">
            <div class="batch-row-top">
              <span class="batch-row-name">${dl.filename || dl.url}</span>
              <button type="button" class="btn btn-secondary btn-xs batch-toggle" data-id="${dl.id}">
                ${dl.status === "paused" ? "Resume" : "Pause"}
              </button>
            </div>
            <div class="progress-track"><div class="progress-fill ${dl.status === "paused" ? "paused" : ""}" style="width:${pct.toFixed(1)}%"></div></div>
            <div class="batch-row-meta tabular">
              <span>${total > 0 ? `${formatBytes(done)} / ${formatBytes(total)} (${pct.toFixed(1)}%)` : formatBytes(done)}</span>
              <span>${speed}</span>
            </div>
          </div>`;
      })
      .join("");

    list.querySelectorAll(".batch-toggle").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const dl = allDownloads.get(btn.dataset.id);
        if (!dl) return;
        const act = dl.status === "paused" ? "resume" : "pause";
        await apiFetch(`/api/downloads/${encodeURIComponent(dl.id)}/${act}`, { method: "POST" }).catch(() => {});
      });
    });
  }

  async function initBatchMode() {
    $("view-batch").classList.remove("hidden");
    setNativeTitle("Active downloads — FluxGet");
    $("batch-open-main").addEventListener("click", () => window.pywebview?.api?.focus_main?.());
    $("batch-pause-all").addEventListener("click", () => apiFetch("/api/downloads/pause-all", { method: "POST" }).catch(() => {}));
    $("batch-close").addEventListener("click", closePopup);
    renderBatchView();
  }

  // ---- Mode: Download Complete (§5.4) ----
  function scheduleCompleteDismiss() {
    if (completeAutoTimer) clearTimeout(completeAutoTimer);
    completeAutoTimer = setTimeout(() => {
      if (!completeHovered) closePopup();
    }, 12000);
  }

  async function initCompleteMode() {
    $("view-complete").classList.remove("hidden");
    setNativeTitle("Download complete — FluxGet");
    const root = $("view-complete");
    root.addEventListener("mouseenter", () => {
      completeHovered = true;
      if (completeAutoTimer) clearTimeout(completeAutoTimer);
    });
    root.addEventListener("mouseleave", () => {
      completeHovered = false;
      scheduleCompleteDismiss();
    });

    let dl = currentDl;
    if (!dl && targetId) {
      const data = await apiFetch(`/api/downloads/${encodeURIComponent(targetId)}`);
      dl = data.download;
    }
    if (dl) {
      $("comp-name").textContent = dl.filename || "Download";
      $("comp-size").textContent = dl.total_bytes > 0 ? formatBytes(dl.total_bytes) : formatBytes(dl.downloaded_bytes);
      $("comp-path").textContent = middleEllipsis(dl.final_path || dl.save_dir || "", 60);
      $("comp-path").title = dl.final_path || dl.save_dir || "";

      $("comp-open").addEventListener("click", async () => {
        if (window.pywebview?.api?.open_file && dl.final_path) {
          window.pywebview.api.open_file(dl.final_path);
        } else {
          await apiFetch("/api/native/open-file", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ download_id: dl.id }),
          }).catch(() => {});
        }
        closePopup();
      });

      $("comp-folder").addEventListener("click", async () => {
        if (window.pywebview?.api?.show_in_folder && dl.final_path) {
          window.pywebview.api.show_in_folder(dl.final_path);
        } else {
          await apiFetch("/api/native/show-in-folder", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ download_id: dl.id }),
          }).catch(() => {});
        }
        closePopup();
      });
    }

    $("comp-close").addEventListener("click", closePopup);
    $("comp-dont-show").addEventListener("change", () => {
      apiFetch("/api/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ show_complete_dialog: !$("comp-dont-show").checked }),
      }).catch(() => {});
    });

    scheduleCompleteDismiss();
  }

  // ---- WebSocket Live Stream ----
  function connectWs() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(`${proto}//${location.host}/ws?token=${encodeURIComponent(apiToken)}`);
    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "snapshot" && Array.isArray(msg.downloads)) {
          allDownloads.clear();
          msg.downloads.forEach((d) => allDownloads.set(d.id, d));
          if (targetId && allDownloads.has(targetId)) {
            const d = allDownloads.get(targetId);
            if (mode === "info") renderInfoView(d);
            if (mode === "progress") renderProgressView(d);
          }
          if (mode === "batch") renderBatchView();
        } else if ((msg.type === "added" || msg.type === "updated" || msg.type === "progress") && msg.download) {
          const d = msg.download;
          allDownloads.set(d.id, d);
          if (d.id === targetId) {
            if (mode === "info") renderInfoView(d);
            if (mode === "progress") renderProgressView(d);
          }
          if (mode === "batch") renderBatchView();
        } else if (msg.type === "settings" && msg.settings) {
          settings = msg.settings;
          applyTheme(settings.theme);
        }
      } catch {
        // ignore
      }
    };
    ws.onclose = () => {
      setTimeout(connectWs, 1500);
    };
  }

  async function boot() {
    const bootRes = await fetch("/api/bootstrap");
    const bootData = await bootRes.json();
    apiToken = bootData.api_token || "";

    const [setRes, qRes] = await Promise.all([
      apiFetch("/api/settings"),
      apiFetch("/api/queues"),
    ]);
    settings = setRes.settings || {};
    queues = qRes.queues || [];
    applyTheme(settings.theme || "system");

    if (mode === "info") await initInfoMode();
    else if (mode === "batch") await initBatchMode();
    else if (mode === "complete") await initCompleteMode();
    else await initProgressMode();

    connectWs();
  }

  document.addEventListener("DOMContentLoaded", () => {
    boot().catch(() => {});
  });
})();
