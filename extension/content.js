/* Injects a floating quick-action button on YouTube watch and playlist pages
 * to open the current video or playlist directly in the Firefox Downloader Panel.
 */

(function () {
  const BTN_ID = "yt-ff-vpn-bridge-btn";

  function isRelevantPage() {
    const p = window.location.pathname;
    return p === "/watch" || p === "/playlist" || p.startsWith("/shorts/");
  }

  function ensureButton() {
    let btn = document.getElementById(BTN_ID);
    if (!isRelevantPage()) {
      if (btn) btn.style.display = "none";
      return;
    }
    if (!btn) {
      btn = document.createElement("button");
      btn.id = BTN_ID;
      btn.textContent = "⬇ دانلود با پنل فایرفاکس";
      Object.assign(btn.style, {
        position: "fixed",
        bottom: "22px",
        left: "22px",
        zIndex: "2147483647",
        background: "linear-gradient(135deg, #ef4444, #f97316)",
        color: "#ffffff",
        border: "none",
        borderRadius: "999px",
        padding: "10px 18px",
        fontSize: "13px",
        fontWeight: "700",
        fontFamily: "Tahoma, -apple-system, sans-serif",
        direction: "rtl",
        cursor: "pointer",
        boxShadow: "0 8px 20px rgba(0, 0, 0, 0.35)",
      });
      btn.addEventListener("click", () => {
        browser.runtime.sendMessage({
          type: "OPEN_PANEL",
          youtubeUrl: window.location.href,
        });
      });
      document.body.appendChild(btn);
    }
    btn.style.display = "block";
  }

  ensureButton();
  window.addEventListener("yt-navigate-finish", ensureButton);
  setInterval(ensureButton, 2000);
})();
