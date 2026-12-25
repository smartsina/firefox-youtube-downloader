/* Content-script bridge inside https://www.youtube.com/robots.txt?yt_vpn_relay=1
 * Injects page_runner.js into the page JS realm and bridges messages/ArrayBuffers
 * over a persistent runtime Port to background.js.
 */

(function () {
  if (!window.location.search.includes("yt_vpn_relay=1")) return;
  if (window.__YT_VPN_RELAY_CS__) return;
  window.__YT_VPN_RELAY_CS__ = true;

  let port = null;
  let pageReady = false;
  const queuedForPage = [];

  function connectPort() {
    port = browser.runtime.connect({ name: "yt-vpn-relay" });
    port.onMessage.addListener((msg) => {
      if (!msg) return;
      if (!pageReady) {
        queuedForPage.push(msg);
        return;
      }
      window.postMessage(Object.assign({ __ytBridgeDir: "EXT_TO_PAGE" }, msg), "*");
    });
    port.onDisconnect.addListener(() => {
      port = null;
      setTimeout(connectPort, 1000);
    });
  }

  window.addEventListener("message", (ev) => {
    if (ev.source !== window || !ev.data || ev.data.__ytBridgeDir !== "PAGE_TO_EXT") return;
    const data = ev.data;
    if (data.kind === "PAGE_READY") {
      pageReady = true;
      if (port) port.postMessage({ kind: "RELAY_READY" });
      while (queuedForPage.length > 0) {
        const m = queuedForPage.shift();
        window.postMessage(Object.assign({ __ytBridgeDir: "EXT_TO_PAGE" }, m), "*");
      }
      return;
    }
    if (port) {
      port.postMessage({
        kind: data.kind,
        id: data.id,
        status: data.status,
        url: data.url,
        headers: data.headers,
        error: data.error,
        eof: data.eof,
        buffer: data.buffer,
      });
    }
  });

  connectPort();

  const scriptEl = document.createElement("script");
  scriptEl.src = browser.runtime.getURL("page_runner.js");
  (document.head || document.documentElement).appendChild(scriptEl);
})();
