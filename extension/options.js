(() => {
  const $ = (id) => document.getElementById(id);

  async function load() {
    const res = await chrome.runtime.sendMessage({ type: "GET_STATUS" });
    if (res?.desktopTheme) document.documentElement.setAttribute("data-theme", res.desktopTheme);
    const s = res?.settings || {};
    $("optEnabled").checked = s.enabled !== false;
    $("optMinKb").value = String(s.minCaptureSizeKb ?? 256);
    $("optExts").value = (s.monitoredExtensions || []).join(", ");
    $("optDisabled").value = (s.disabledHosts || []).join("\n");
    $("optBypass").value = s.bypassModifier || "alt";
    $("optVideoBar").checked = s.showVideoBar !== false;
    $("optQuality").value = s.defaultVideoQuality || "highest";
    $("optApiUrl").value = s.apiUrl || "http://127.0.0.1:17890";
    $("optApiToken").value = s.apiToken || "";
    $("statusMsg").textContent = (res?.nativeConnected || res?.httpConnected)
      ? `Connected (${res.nativeConnected ? "Native Messaging" : "HTTP"})`
      : "FluxGet desktop app not detected";
  }

  async function save() {
    const exts = $("optExts").value.split(/[\s,;]+/).map((x) => x.trim().toLowerCase().replace(/^\./, "")).filter(Boolean);
    const hosts = $("optDisabled").value.split(/\r?\n/).map((x) => x.trim().toLowerCase()).filter(Boolean);
    await chrome.runtime.sendMessage({
      type: "UPDATE_SETTINGS",
      settings: {
        enabled: $("optEnabled").checked,
        minCaptureSizeKb: Math.max(0, Number($("optMinKb").value || 256)),
        monitoredExtensions: exts,
        disabledHosts: hosts,
        bypassModifier: $("optBypass").value,
        showVideoBar: $("optVideoBar").checked,
        defaultVideoQuality: $("optQuality").value,
        apiUrl: $("optApiUrl").value.trim() || "http://127.0.0.1:17890",
        apiToken: $("optApiToken").value.trim(),
      },
    });
    $("statusMsg").textContent = "Settings saved.";
  }

  document.addEventListener("DOMContentLoaded", () => {
    load().catch(() => {});
    $("saveBtn").addEventListener("click", () => save().catch((e) => { $("statusMsg").textContent = e.message; }));
    $("testBtn").addEventListener("click", async () => {
      await save();
      const res = await chrome.runtime.sendMessage({ type: "CHECK_CONNECTION" });
      $("statusMsg").textContent = (res?.nativeConnected || res?.httpConnected)
        ? `Connected v${res.version || "1.0"}`
        : (res?.nativeError || res?.httpError || "Connection failed");
    });
  });
})();
