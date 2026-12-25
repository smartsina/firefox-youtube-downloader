/* Firefox Background Bridge Worker (v1.1.0)
 * Uses a dedicated bridge port (127.0.0.1:8788) and a single non-blocking batch
 * dispatcher so Firefox's 6-connection-per-host pool never deadlocks against UI tabs.
 * All YouTube & googlevideo.com requests execute via Firefox's fetch() (routing 100%
 * through Firefox's active VPN extension) with watchdog timeouts and live abort support.
 */

const EXT_VERSION = "1.1.0";
const UI_SERVER = "http://127.0.0.1:8787";
const BRIDGE_CANDIDATES = ["http://127.0.0.1:8788", "http://127.0.0.1:8787"];
const MAX_CONCURRENT_TASKS = 4;
const HEADER_TIMEOUT_MS = 48000;
const CHUNK_TIMEOUT_MS = 45000;
const STREAM_FLUSH_BYTES = 256 * 1024;

let bridgeBase = BRIDGE_CANDIDATES[0];
let uiBase = UI_SERVER;
let isBackendConnected = false;
let lastCookieSyncOk = false;
let lastHasYtLogin = false;

const pendingTasks = new Map();       // taskId -> { headers: Object, origHost: string }
const reqIdToTask = new Map();        // webRequest.requestId -> taskId
const encodedTasks = new Set();       // taskIds where wire response carried Content-Encoding
const inFlightControllers = new Map();// taskId -> AbortController

let slotWaiters = [];
function notifySlotFreed() {
  const waiters = slotWaiters;
  slotWaiters = [];
  for (const resolve of waiters) resolve();
}
function waitForFreeSlot(maxWaitMs = 1500) {
  if (inFlightControllers.size < MAX_CONCURRENT_TASKS) {
    return Promise.resolve();
  }
  return new Promise((resolve) => {
    const timer = setTimeout(resolve, maxWaitMs);
    slotWaiters.push(() => {
      clearTimeout(timer);
      resolve();
    });
  });
}

function isSameCookieSite(hostA, hostB) {
  if (!hostA || !hostB) return false;
  const a = hostA.toLowerCase();
  const b = hostB.toLowerCase();
  if (a === b) return true;
  if (
    (a === "youtube.com" || a.endsWith(".youtube.com")) &&
    (b === "youtube.com" || b.endsWith(".youtube.com"))
  ) {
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
    const overrideNames = new Set(Object.keys(desired).map((k) => k.toLowerCase()));
    overrideNames.add("x-ytbridge-id");

    const filtered = reqHeaders.filter((h) => !overrideNames.has(h.name.toLowerCase()));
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
      if (
        h.name.toLowerCase() === "content-encoding" &&
        h.value &&
        h.value.toLowerCase() !== "identity"
      ) {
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

async function readWithTimeout(reader, timeoutMs) {
  let timer = null;
  const timeoutPromise = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error("Stream chunk read timed out over VPN")), timeoutMs);
  });
  try {
    return await Promise.race([reader.read(), timeoutPromise]);
  } finally {
    if (timer) clearTimeout(timer);
  }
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

    const res = await fetch(`${bridgeBase}/api/bridge/cookies`, {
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
  inFlightControllers.set(task.id, ac);
  let headerTimer = setTimeout(() => ac.abort(), HEADER_TIMEOUT_MS);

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
    clearTimeout(headerTimer);
    headerTimer = null;

    const wasCompressed = encodedTasks.has(task.id);
    const respHeaders = {};
    for (const [k, v] of resp.headers.entries()) {
      const low = k.toLowerCase();
      if (low === "content-encoding" || low === "transfer-encoding") continue;
      if (wasCompressed && low === "content-length") continue;
      respHeaders[k] = v;
    }

    const metaRes = await fetch(`${bridgeBase}/api/bridge/meta`, {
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
      await fetch(`${bridgeBase}/api/bridge/chunk?id=${encodeURIComponent(task.id)}&eof=1`, {
        method: "POST",
        body: new Uint8Array(0),
      });
      return;
    }

    const reader = resp.body.getReader();
    let bufferChunks = [];
    let bufferedBytes = 0;

    while (true) {
      const { done, value } = await readWithTimeout(reader, CHUNK_TIMEOUT_MS);
      if (value && value.byteLength > 0) {
        bufferChunks.push(value);
        bufferedBytes += value.byteLength;
      }

      if ((done || bufferedBytes >= STREAM_FLUSH_BYTES) && (bufferedBytes > 0 || done)) {
        const payload =
          bufferedBytes > 0 ? concatChunks(bufferChunks, bufferedBytes) : new Uint8Array(0);
        bufferChunks = [];
        bufferedBytes = 0;

        const chunkRes = await fetch(
          `${bridgeBase}/api/bridge/chunk?id=${encodeURIComponent(task.id)}&eof=${done ? "1" : "0"}`,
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
    if (headerTimer) clearTimeout(headerTimer);
    try {
      await fetch(`${bridgeBase}/api/bridge/meta`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          id: task.id,
          error: String(err && err.message ? err.message : err),
        }),
      });
    } catch (_) {}
  } finally {
    if (headerTimer) clearTimeout(headerTimer);
    pendingTasks.delete(task.id);
    encodedTasks.delete(task.id);
    inFlightControllers.delete(task.id);
    notifySlotFreed();
  }
}

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

async function probeBridgeEndpoint() {
  for (const candidate of BRIDGE_CANDIDATES) {
    try {
      const r = await fetch(`${candidate}/api/bridge/status`, { cache: "no-store" });
      if (r.ok) {
        bridgeBase = candidate;
        return true;
      }
    } catch (_) {}
  }
  return false;
}

async function dispatcherLoop() {
  while (true) {
    try {
      if (!isBackendConnected) {
        const ok = await probeBridgeEndpoint();
        if (!ok) {
          updateBadge(false);
          await sleep(2200);
          continue;
        }
      }

      if (inFlightControllers.size >= MAX_CONCURRENT_TASKS) {
        await waitForFreeSlot(1500);
      }
      const capacity = Math.max(1, MAX_CONCURRENT_TASKS - inFlightControllers.size);

      const res = await fetch(
        `${bridgeBase}/api/bridge/poll?wait=8&max=${capacity}`,
        {
          method: "GET",
          headers: { "X-Extension-Version": EXT_VERSION },
          cache: "no-store",
        }
      );

      if (!res.ok) {
        updateBadge(false);
        await sleep(2000);
        continue;
      }

      const wasOffline = !isBackendConnected;
      updateBadge(true);
      if (wasOffline) {
        void syncYoutubeCookies();
      }

      const data = await res.json();
      if (data && Array.isArray(data.aborted_ids)) {
        for (const aid of data.aborted_ids) {
          const ctrl = inFlightControllers.get(aid);
          if (ctrl) ctrl.abort();
        }
      }

      const tasks = (data && data.tasks) || (data && data.task ? [data.task] : []);
      for (const t of tasks) {
        // Non-blocking dispatch so the poll loop immediately handles aborts & new tasks!
        void executeTask(t);
      }
    } catch (_) {
      updateBadge(false);
      await sleep(2000);
    }
  }
}

browser.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || !msg.type) return false;

  if (msg.type === "GET_STATE") {
    sendResponse({
      connected: isBackendConnected,
      serverBase: uiBase,
      bridgeBase,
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
      ? `${uiBase}/?url=${encodeURIComponent(msg.youtubeUrl)}`
      : `${uiBase}/`;
    browser.tabs.create({ url: targetUrl });
    sendResponse({ ok: true });
    return false;
  }

  return false;
});

void dispatcherLoop();
