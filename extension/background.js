/* Firefox Background Bridge Worker
 * Executes yt-dlp HTTP/HTTPS requests inside Firefox so all YouTube & googlevideo.com
 * traffic automatically traverses Firefox's active VPN/proxy extension, while syncing
 * Firefox's live logged-in YouTube cookies to the local Python engine on 127.0.0.1:8787.
 */

const EXT_VERSION = "1.0.0";
const DEFAULT_SERVER = "http://127.0.0.1:8787";
const WORKER_COUNT = 4;
const STREAM_FLUSH_BYTES = 256 * 1024;

let serverBase = DEFAULT_SERVER;
let isBackendConnected = false;
let lastCookieSyncOk = false;
let lastHasYtLogin = false;

// Maps for webRequest header injection & Content-Encoding tracking
const pendingTasks = new Map();   // taskId -> { headers: Object, origHost: string }
const reqIdToTask = new Map();    // webRequest.requestId -> taskId
const encodedTasks = new Set();   // taskIds where wire response carried Content-Encoding

async function loadServerUrl() {
  try {
    const saved = await browser.storage.local.get("serverBase");
    if (saved && saved.serverBase) {
      serverBase = saved.serverBase.replace(/\/+$/, "");
    }
  } catch (_) {}
}

function isSameCookieSite(hostA, hostB) {
  if (!hostA || !hostB) return false;
  const a = hostA.toLowerCase();
  const b = hostB.toLowerCase();
  if (a === b) return true;
  if ((a === "youtube.com" || a.endsWith(".youtube.com")) &&
      (b === "youtube.com" || b.endsWith(".youtube.com"))) {
    return true;
  }
  return false;
}

// Inject exact yt-dlp headers (Origin, Referer, User-Agent, Cookie, Range, Authorization, etc.)
browser.webRequest.onBeforeSendHeaders.addListener(
  (details) => {
    const reqHeaders = details.requestHeaders || [];
    let taskId = reqIdToTask.get(details.requestId);

    if (!taskId) {
      for (const h of reqHeaders) {
        if (h.name.toLowerCase() === "x-ytbridge-id" && h.value) {
          taskId = h.value;
          reqIdToTask.set(details.requestId, taskId);
          break;
        }
      }
    }
    if (!taskId) return {};

    const meta = pendingTasks.get(taskId);
    if (!meta) return {};

    let curHost = "";
    try {
      curHost = new URL(details.url).hostname;
    } catch (_) {}
    const allowAuthHeaders = isSameCookieSite(curHost, meta.origHost);

    const desired = meta.headers || {};
    const overrideNames = new Set(
      Object.keys(desired).map((k) => k.toLowerCase())
    );
    overrideNames.add("x-ytbridge-id");

    const filtered = reqHeaders.filter(
      (h) => !overrideNames.has(h.name.toLowerCase())
    );

    for (const [k, v] of Object.entries(desired)) {
      const low = k.toLowerCase();
      if ((low === "cookie" || low === "authorization") && !allowAuthHeaders) {
        continue;
      }
      filtered.push({ name: k, value: String(v) });
    }
    return { requestHeaders: filtered };
  },
  { urls: ["http://*/*", "https://*/*"] },
  ["blocking", "requestHeaders"]
);

// Detect whether wire response used Content-Encoding (gzip/br/deflate/zstd)
browser.webRequest.onHeadersReceived.addListener(
  (details) => {
    const taskId = reqIdToTask.get(details.requestId);
    if (!taskId) return;
    for (const h of details.responseHeaders || []) {
      if (h.name.toLowerCase() === "content-encoding" && h.value && h.value.toLowerCase() !== "identity") {
        encodedTasks.add(taskId);
        break;
      }
    }
  },
  { urls: ["http://*/*", "https://*/*"] },
  ["responseHeaders"]
);

function cleanupWebRequest(details) {
  reqIdToTask.delete(details.requestId);
}
browser.webRequest.onCompleted.addListener(cleanupWebRequest, { urls: ["http://*/*", "https://*/*"] });
browser.webRequest.onErrorOccurred.addListener(cleanupWebRequest, { urls: ["http://*/*", "https://*/*"] });

function b64ToUint8Array(b64) {
  const bin = atob(b64);
  const arr = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) {
    arr[i] = bin.charCodeAt(i);
  }
  return arr;
}

function concatChunks(chunks, totalLen) {
  const out = new Uint8Array(totalLen);
  let offset = 0;
  for (const c of chunks) {
    out.set(c, offset);
    offset += c.byteLength;
  }
  return out;
}

async function syncYoutubeCookies() {
  try {
    const all = await browser.cookies.getAll({});
    const ytCookies = all.filter(
      (c) => c.domain && (c.domain === "youtube.com" || c.domain.endsWith(".youtube.com"))
    );
    const names = new Set(ytCookies.map((c) => c.name));
    const hasLogin =
      names.has("LOGIN_INFO") &&
      (names.has("SAPISID") || names.has("__Secure-1PAPISID") || names.has("__Secure-3PAPISID"));

    const lines = ["# Netscape HTTP Cookie File"];
    for (const c of ytCookies) {
      let domain = c.domain;
      if (!c.hostOnly && !domain.startsWith(".")) {
        domain = "." + domain;
      }
      const includeSub = domain.startsWith(".") ? "TRUE" : "FALSE";
      const secure = c.secure ? "TRUE" : "FALSE";
      const exp = c.expirationDate ? Math.floor(c.expirationDate) : 2147483647;
      const path = c.path || "/";
      lines.push(`${domain}\t${includeSub}\t${path}\t${secure}\t${exp}\t${c.name}\t${c.value}`);
    }

    const res = await fetch(`${serverBase}/api/bridge/cookies`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        netscape_cookies: lines.join("\n") + "\n",
        count: ytCookies.length,
        has_login: hasLogin,
      }),
    });
    lastCookieSyncOk = res.ok;
    lastHasYtLogin = hasLogin;
    return { ok: res.ok, count: ytCookies.length, hasLogin };
  } catch (err) {
    lastCookieSyncOk = false;
    return { ok: false, error: String(err) };
  }
}

let cookieSyncTimer = null;
browser.cookies.onChanged.addListener((changeInfo) => {
  const dom = (changeInfo.cookie && changeInfo.cookie.domain) || "";
  if (dom === "youtube.com" || dom.endsWith(".youtube.com")) {
    if (cookieSyncTimer) clearTimeout(cookieSyncTimer);
    cookieSyncTimer = setTimeout(() => {
      if (isBackendConnected) syncYoutubeCookies();
    }, 2000);
  }
});

function updateBadge(connected) {
  if (isBackendConnected === connected) return;
  isBackendConnected = connected;
  try {
    browser.browserAction.setBadgeText({ text: connected ? "ON" : "" });
    browser.browserAction.setBadgeBackgroundColor({
      color: connected ? "#16a34a" : "#64748b",
    });
  } catch (_) {}
}

async function executeTask(task) {
  let origHost = "";
  try {
    origHost = new URL(task.url).hostname;
  } catch (_) {}

  pendingTasks.set(task.id, {
    headers: task.headers || {},
    origHost,
  });

  const ac = new AbortController();
  try {
    const fetchOpts = {
      method: task.method || "GET",
      headers: { "X-YTBridge-Id": task.id },
      credentials: "omit",
      redirect: "follow",
      cache: "no-store",
      signal: ac.signal,
    };
    if (task.body_b64 && task.method !== "GET" && task.method !== "HEAD") {
      fetchOpts.body = b64ToUint8Array(task.body_b64);
    }

    const resp = await fetch(task.url, fetchOpts);
    const wasCompressed = encodedTasks.has(task.id);

    const respHeaders = {};
    for (const [k, v] of resp.headers.entries()) {
      const low = k.toLowerCase();
      if (low === "content-encoding" || low === "transfer-encoding") continue;
      if (wasCompressed && low === "content-length") continue;
      respHeaders[k] = v;
    }

    const metaRes = await fetch(`${serverBase}/api/bridge/meta`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        id: task.id,
        status: resp.status,
        url: resp.url || task.url,
        headers: respHeaders,
      }),
    });
    const metaJson = await metaRes.json();
    if (metaJson.abort) {
      ac.abort();
      return;
    }

    if (task.method === "HEAD" || !resp.body) {
      await fetch(`${serverBase}/api/bridge/chunk?id=${encodeURIComponent(task.id)}&eof=1`, {
        method: "POST",
        body: new Uint8Array(0),
      });
      return;
    }

    const reader = resp.body.getReader();
    let bufferChunks = [];
    let bufferedBytes = 0;

    while (true) {
      const { done, value } = await reader.read();
      if (value && value.byteLength > 0) {
        bufferChunks.push(value);
        bufferedBytes += value.byteLength;
      }

      if ((done || bufferedBytes >= STREAM_FLUSH_BYTES) && (bufferedBytes > 0 || done)) {
        const payload = bufferedBytes > 0 ? concatChunks(bufferChunks, bufferedBytes) : new Uint8Array(0);
        bufferChunks = [];
        bufferedBytes = 0;

        const chunkRes = await fetch(
          `${serverBase}/api/bridge/chunk?id=${encodeURIComponent(task.id)}&eof=${done ? "1" : "0"}`,
          {
            method: "POST",
            headers: { "Content-Type": "application/octet-stream" },
            body: payload,
          }
        );
        const chunkJson = await chunkRes.json();
        if (chunkJson.abort) {
          ac.abort();
          try { await reader.cancel(); } catch (_) {}
          return;
        }
      }

      if (done) break;
    }
  } catch (err) {
    try {
      await fetch(`${serverBase}/api/bridge/meta`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          id: task.id,
          error: String(err && err.message ? err.message : err),
        }),
      });
    } catch (_) {}
  } finally {
    pendingTasks.delete(task.id);
    encodedTasks.delete(task.id);
  }
}

async function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

async function pollWorkerLoop(workerIdx) {
  while (true) {
    try {
      const res = await fetch(`${serverBase}/api/bridge/poll?wait=18&w=${workerIdx}`, {
        method: "GET",
        headers: { "X-Extension-Version": EXT_VERSION },
        cache: "no-store",
      });
      if (!res.ok) {
        updateBadge(false);
        await sleep(2500);
        continue;
      }
      const wasOffline = !isBackendConnected;
      updateBadge(true);
      if (wasOffline && workerIdx === 0) {
        syncYoutubeCookies();
      }
      const data = await res.json();
      if (data && data.task) {
        await executeTask(data.task);
      }
    } catch (_) {
      updateBadge(false);
      await sleep(2500);
    }
  }
}

browser.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || !msg.type) return false;

  if (msg.type === "GET_STATE") {
    sendResponse({
      connected: isBackendConnected,
      serverBase,
      hasLogin: lastHasYtLogin,
      cookieSyncOk: lastCookieSyncOk,
    });
    return false;
  }

  if (msg.type === "SYNC_COOKIES") {
    syncYoutubeCookies().then(sendResponse);
    return true;
  }

  if (msg.type === "OPEN_PANEL") {
    const targetUrl = msg.youtubeUrl
      ? `${serverBase}/?url=${encodeURIComponent(msg.youtubeUrl)}`
      : `${serverBase}/`;
    browser.tabs.create({ url: targetUrl });
    sendResponse({ ok: true });
    return false;
  }

  return false;
});

(async () => {
  await loadServerUrl();
  for (let i = 0; i < WORKER_COUNT; i++) {
    pollWorkerLoop(i);
  }
})();
