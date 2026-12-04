(() => {
  const $ = (id) => document.getElementById(id);

  let pageHost = "";
  let allLinks = [];
  let selectedUrls = new Set();
  let activeChip = "all";
  let lastClickedIdx = -1;

  function classifyLink(link) {
    const ext = (link.filename || "").split(".").pop()?.toLowerCase() || "";
    if (["pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "epub"].includes(ext)) return "documents";
    if (["jpg", "jpeg", "png", "gif", "webp", "svg", "bmp"].includes(ext) || link.tag === "img") return "images";
    if (["mp4", "mkv", "webm", "avi", "mov", "m3u8", "mpd"].includes(ext) || link.tag === "video") return "video";
    if (["zip", "rar", "7z", "tar", "gz", "bz2", "xz", "iso"].includes(ext)) return "archives";
    return "other";
  }

  function formatBytes(b) {
    if (!Number.isFinite(b) || b <= 0) return "—";
    const u = ["B", "KB", "MB", "GB"];
    let v = b, i = 0;
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return `${v >= 10 || i === 0 ? Math.round(v) : v.toFixed(1)} ${u[i]}`;
  }

  function visibleLinks() {
    const q = $("filterInput").value.trim().toLowerCase();
    const sameDom = $("sameDomainChk").checked;
    return allLinks.filter((l) => {
      if (activeChip !== "all" && l.group !== activeChip) return false;
      if (sameDom && pageHost) {
        try {
          if (new URL(l.url).hostname.toLowerCase() !== pageHost) return false;
        } catch { return false; }
      }
      if (q && !`${l.filename} ${l.url}`.toLowerCase().includes(q)) return false;
      return true;
    });
  }

  function renderChips() {
    const counts = { all: allLinks.length, documents: 0, images: 0, video: 0, archives: 0, other: 0 };
    for (const l of allLinks) counts[l.group] = (counts[l.group] || 0) + 1;
    const labels = [
      ["all", "All"],
      ["documents", "Documents"],
      ["images", "Images"],
      ["video", "Video"],
      ["archives", "Archives"],
      ["other", "Other"],
    ];
    $("chips").innerHTML = labels
      .map(([k, name]) => `<button type="button" class="chip ${activeChip === k ? "active" : ""}" data-chip="${k}">${name} ${counts[k] || 0}</button>`)
      .join("");
    $("chips").querySelectorAll(".chip").forEach((c) => {
      c.addEventListener("click", () => {
        activeChip = c.dataset.chip;
        renderChips();
        renderTable();
      });
    });
  }

  function updateSummary(vis) {
    let totalBytes = 0;
    let hasUnknown = false;
    for (const l of allLinks) {
      if (!selectedUrls.has(l.url)) continue;
      if (l.sizeBytes > 0) totalBytes += l.sizeBytes;
      else hasUnknown = true;
    }
    const cnt = selectedUrls.size;
    const sizeText = totalBytes > 0 ? `${hasUnknown ? "≈ " : ""}${formatBytes(totalBytes)}` : "Size unknown";
    $("summaryText").textContent = `${cnt} file${cnt === 1 ? "" : "s"} selected · ${sizeText}`;
    $("downloadBtn").textContent = `Download ${cnt}`;
    $("downloadBtn").disabled = cnt === 0;
    $("selectVisibleBtn").textContent = `Select ${vis.length} visible`;
  }

  function renderTable() {
    const vis = visibleLinks();
    const tbody = $("linksBody");
    tbody.innerHTML = vis
      .map((l, idx) => {
        const checked = selectedUrls.has(l.url);
        const ext = (l.filename.split(".").pop() || "LINK").toUpperCase().slice(0, 5);
        return `
          <tr class="${checked ? "checked" : ""}" data-idx="${idx}">
            <td style="width:34px;"><input type="checkbox" ${checked ? "checked" : ""} aria-label="Select ${l.filename}" /></td>
            <td>${l.filename || l.url}</td>
            <td style="width:64px;">${ext}</td>
            <td class="tabular" style="width:84px;text-align:right;">${formatBytes(l.sizeBytes)}</td>
            <td class="mono" style="width:200px;">${l.url}</td>
          </tr>`;
      })
      .join("");

    tbody.querySelectorAll("tr").forEach((tr) => {
      const idx = Number(tr.dataset.idx);
      const link = vis[idx];
      tr.addEventListener("click", (e) => {
        const nextChecked = e.target.type === "checkbox" ? e.target.checked : !selectedUrls.has(link.url);
        if (e.shiftKey && lastClickedIdx >= 0) {
          for (let i = Math.min(lastClickedIdx, idx); i <= Math.max(lastClickedIdx, idx); i++) {
            if (nextChecked) selectedUrls.add(vis[i].url);
            else selectedUrls.delete(vis[i].url);
          }
        } else {
          if (nextChecked) selectedUrls.add(link.url);
          else selectedUrls.delete(link.url);
        }
        lastClickedIdx = idx;
        renderTable();
      });
    });

    updateSummary(vis);
  }

  async function probeVisibleSizes(links) {
    const queue = links.slice(0, 24);
    const workers = Array.from({ length: 6 }, async () => {
      while (queue.length > 0) {
        const l = queue.shift();
        if (!l || l.probed) continue;
        l.probed = true;
        try {
          const ctrl = new AbortController();
          const t = setTimeout(() => ctrl.abort(), 3000);
          const res = await fetch(l.url, { method: "HEAD", signal: ctrl.signal });
          clearTimeout(t);
          const cl = parseInt(res.headers.get("content-length") || "-1", 10);
          if (Number.isFinite(cl) && cl > 0) l.sizeBytes = cl;
        } catch {
          // ignore CORS/HEAD blocks
        }
      }
    });
    await Promise.all(workers);
    renderTable();
  }

  document.addEventListener("DOMContentLoaded", async () => {
    chrome.storage.local.get({ desktopTheme: "obsidian" }, (r) => {
      if (r?.desktopTheme) document.documentElement.setAttribute("data-theme", r.desktopTheme);
    });
    const sess = await chrome.runtime.sendMessage({ type: "GET_ALL_LINKS_SESSION" }).catch(() => ({}));
    if (sess?.pageTitle) document.title = `Download all links — ${sess.pageTitle}`;
    try { pageHost = new URL(sess?.pageUrl || "").hostname.toLowerCase(); } catch { pageHost = ""; }
    allLinks = (sess?.links || []).map((l) => ({ ...l, group: classifyLink(l), sizeBytes: -1, probed: false }));
    allLinks.filter((l) => l.group !== "images" && l.group !== "other").forEach((l) => selectedUrls.add(l.url));

    renderChips();
    renderTable();
    probeVisibleSizes(allLinks).catch(() => {});

    $("filterInput").addEventListener("input", renderTable);
    $("sameDomainChk").addEventListener("change", renderTable);
    $("selectVisibleBtn").addEventListener("click", () => {
      const vis = visibleLinks();
      const allSel = vis.length > 0 && vis.every((l) => selectedUrls.has(l.url));
      vis.forEach((l) => (allSel ? selectedUrls.delete(l.url) : selectedUrls.add(l.url)));
      renderTable();
    });
    $("cancelBtn").addEventListener("click", () => window.close());
    $("downloadBtn").addEventListener("click", async () => {
      const chosen = allLinks.filter((l) => selectedUrls.has(l.url)).map((l) => ({ url: l.url, filename: l.filename }));
      if (chosen.length > 50 && !confirm(`Add ${chosen.length} downloads to FluxGet?`)) return;
      await chrome.runtime.sendMessage({
        type: "SEND_BATCH_LINKS",
        items: chosen,
        category: $("catSelect").value,
        queue_id: $("queueSelect").value,
      });
      window.close();
    });
  });
})();
