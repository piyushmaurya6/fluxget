/**
 * FluxGet Captured Download Tab Cleaner
 */
(() => {
  function navigateBackOrClose() {
    if (window.history.length > 1) {
      window.history.back();
    } else {
      chrome.runtime.sendMessage({ type: "CLOSE_CURRENT_TAB" }).catch(() => {
        window.close();
      });
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    try {
      chrome.storage?.local?.get({ desktopTheme: "obsidian" }, (r) => {
        if (r?.desktopTheme) document.documentElement.setAttribute("data-theme", r.desktopTheme);
      });
    } catch (_) {}
    const dismissBtn = document.getElementById("dismissBtn");
    const statusText = document.getElementById("statusText");

    if (window.history.length <= 1 && statusText) {
      statusText.textContent = "Closing temporary download tab...";
    }
    if (dismissBtn) {
      dismissBtn.textContent = window.history.length > 1 ? "Go Back" : "Close Tab";
      dismissBtn.addEventListener("click", navigateBackOrClose);
    }

    setTimeout(navigateBackOrClose, 180);
  });
})();
