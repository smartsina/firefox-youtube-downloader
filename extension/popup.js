let activeYtUrl = "";

async function detectActiveYoutubeTab() {
  try {
    const tabs = await browser.tabs.query({ active: true, currentWindow: true });
    if (tabs && tabs[0] && tabs[0].url && tabs[0].url.includes("youtube.com/")) {
      activeYtUrl = tabs[0].url;
      document.getElementById("openPanelBtn").textContent = "ارسال همین صفحه یوتیوب به پنل دانلود";
    }
  } catch (_) {}
}

async function refreshPopupState() {
  const st = await browser.runtime.sendMessage({ type: "GET_STATE" });
  const connBox = document.getElementById("connBox");
  const cookieBox = document.getElementById("cookieBox");

  if (st && st.connected) {
    connBox.textContent = "🟢 متصل به برنامه پایتون (۱۲۷.۰.۰.۱:۸۷۸۷)\nترافیک از طریق نت/VPN فایرفاکس عبور می‌کند.";
    connBox.className = "status ok";
  } else {
    connBox.textContent = "🟠 برنامه پایتون روی سیستم اجرا نشده است. ابتدا run_mac.command یا run_windows.bat را اجرا کنید.";
    connBox.className = "status warn";
  }

  if (st && st.hasLogin) {
    cookieBox.textContent = "✅ اکانت یوتیوب در فایرفاکس شناسایی و همگام شد.";
    cookieBox.className = "status ok";
  } else {
    cookieBox.textContent = "⚠️ در فایرفاکس وارد youtube.com نشده‌اید (در صورت نیاز وارد شوید).";
    cookieBox.className = "status warn";
  }
}

document.getElementById("openPanelBtn").addEventListener("click", async () => {
  await browser.runtime.sendMessage({ type: "OPEN_PANEL", youtubeUrl: activeYtUrl });
  window.close();
});

document.getElementById("syncBtn").addEventListener("click", async () => {
  const btn = document.getElementById("syncBtn");
  btn.textContent = "در حال همگام‌سازی...";
  await browser.runtime.sendMessage({ type: "SYNC_COOKIES" });
  await refreshPopupState();
  btn.textContent = "همگام‌سازی مجدد کوکی یوتیوب";
});

detectActiveYoutubeTab();
refreshPopupState();
