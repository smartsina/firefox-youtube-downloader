/* Firefox Background Bridge Coordinator (v1.2.0)
 *
 * Why v1.2.0 uses a real YouTube Relay Tab (https://www.youtube.com/robots.txt?yt_vpn_relay=1):
 * Firefox VPN extensions (Browsec, Windscribe, Hoxx, Urban VPN, etc.) implement
 * browser.proxy.onRequest and explicitly skip requests with tabId === -1 or
 * originUrl starting with "moz-extension://" (returning { type: "direct" }).
 * By executing fetches inside a lightweight inactive YouTube tab (tabId >= 0,
 * origin https://www.youtube.com), 100% of requests traverse Firefox's VPN tunnel!
 */

const EXT_VERSION = "1.2.0";
const UI_SERVER = "http://127.0.0.1:8787";
const BRIDGE_CANDIDATES = ["http://127.0.0.1:8788", "http://127.0.0.1:8787"];
const RELAY_URL = "https://www.youtube.com/robots.txt?yt_vpn_relay=1";
const MAX_CONCURRENT_TASKS = 4;

let bridgeBase = BRIDGE_CANDIDATES[0];
let uiBase = UI_SERVER;
let isBackendConnected = false;
let lastCookieSyncOk = false;
let lastHasYtLogin = false;

// Relay Tab & Port state
let relayPort = null;
let relayTabId = null;
let relayReady = false;
let relayReadyWaiters = [];
let creatingRelayPromise = null;

// Task & webRequest header maps
const pendingTasks = new Map();        // taskId -> { headers, origHost, done }
const tabUrlQueue = new Map();         // `${tabId}|${url}` -> string[] (FIFO taskIds)
const reqIdToTask = new Map();         // webRequest.requestId -> taskId
const encodedTasks = new Set();        // taskIds where wire response had Content-Encoding
const capturedWireHeaders = new Map(); // taskId -> Object (full wire response headers)
const inFlightTasks = new Set();       // active taskIds
const metaChainByTask = new Map();     // taskId -> Promise (ensures META posts before CHUNKs!)

let slotWaiters = [];
function notifySlotFreed() {
  const waiters = slotWaiters;
  slotWaiters = [];
  for (const r of waiters) r();
}
function waitForFreeSlot(maxWaitMs = 1500) {
  if (inFlightTasks.size < MAX_CONCURRENT_TASKS) return Promise.resolve();
  return new Promise((resolve) => {
    const t = setTimeout(resolve, maxWaitMs);
    slotWaiters.push(() => {
      clearTimeout(t);
      resolve();
    });
  });
}

function isSameCookieSite(hostA, hostB) {
  if (!hostA || !hostB) return false;
  const a = hostA.toLowerCase();
  const b = hostB.toLowerCase();
  if (a === b) return true;
  return (
    (a === "youtube.com" || a.endsWith(".youtube.com")) &&
    (b === "youtube.com" || b.endsWith(".youtube.com"))
  );
}

// 1. Transform https://www.youtube.com/robots.txt?yt_vpn_relay=1 into a clean 300-byte HTML relay page
browser.webRequest.onBeforeRequest.addListener(
  (details) => {
    if (details.type !== "main_frame" || !details.url.includes("yt_vpn_relay=1")) return {};
    try {
      const filter = browser.webRequest.filterResponseData(details.requestId);
      const encoder = new TextEncoder();
      let wrote = false;
      filter.ondata = () => {
        if (!wrote) {
          wrote = true;
          const html =
            '<!DOCTYPE html><html lang="fa" dir="rtl"><head><meta charset="utf-8">' +
            "<title>🦊 تب پل VPN فایرفاکس (نبندید)</title></head>" +
            '<body style="background:#0f172a;color:#e2e8f0;font-family:Tahoma,sans-serif;padding:28px;">' +
            '<h2 style="color:#4ade80;margin-top:0;">🦊 پل شبکه VPN فایرفاکس فعال است</h2>' +
            "<p>این تب بسیار سبک برای عبور ۱۰۰٪ ترافیک دانلودر یوتیوب از VPN داخلی فایرفاکس استفاده می‌شود. تا پایان دانلودها این تب را نبندید.</p>" +
            "</body></html>";
          filter.write(encoder.encode(html));
        }
      };
      filter.onstop = () => {
        filter.close();
      };
      filter.onerror = () => {
        try { filter.disconnect(); } catch (_) {}
      };
    } catch (_) {}
    return {};
  },
  { urls: ["*://www.youtube.com/robots.txt*"] },
  ["blocking"]
);

// 2. Match outgoing fetch from relayTabId and inject exact yt-dlp headers onto the wire
browser.webRequest.onBeforeSendHeaders.addListener(
  (details) => {
    let taskId = reqIdToTask.get(details.requestId);

    if (!taskId && details.tabId >= 0) {
      const key = `${details.tabId}|${details.url}`;
      const q = tabUrlQueue.get(key);
      if (q && q.length > 0) {
        taskId = q.shift();
        if (q.length === 0) tabUrlQueue.delete(key);
        reqIdToTask.set(details.requestId, taskId);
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

    const reqHeaders = details.requestHeaders || [];
    const desired = meta.headers || {};
    const overrideNames = new Set(Object.keys(desired).map((k) => k.toLowerCase()));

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

// 3. Strip CSP on relay page, record Content-Encoding, capture wire headers, and ensure CORS pass
browser.webRequest.onHeadersReceived.addListener(
  (details) => {
    const respHeaders = details.responseHeaders || [];

    if (details.type === "main_frame" && details.url.includes("yt_vpn_relay=1")) {
      const cleaned = respHeaders.filter((h) => {
        const low = h.name.toLowerCase();
        return (
          low !== "content-security-policy" &&
          low !== "content-security-policy-report-only" &&
          low !== "x-content-type-options" &&
          low !== "content-type" &&
          low !== "content-length"
        );
      });
      cleaned.push({ name: "Content-Type", value: "text/html; charset=utf-8" });
      return { responseHeaders: cleaned };
    }

    const taskId = reqIdToTask.get(details.requestId);
    if (!taskId) return {};

    let isCompressed = false;
    for (const h of respHeaders) {
      if (
        h.name.toLowerCase() === "content-encoding" &&
        h.value &&
        h.value.toLowerCase() !== "identity"
      ) {
        isCompressed = true;
        encodedTasks.add(taskId);
        break;
      }
    }

    const wireMap = {};
    for (const h of respHeaders) {
      const low = h.name.toLowerCase();
      if (low === "content-encoding" || low === "transfer-encoding") continue;
      if (isCompressed && low === "content-length") continue;
      if (low === "set-cookie") continue;
      wireMap[h.name] = h.value || "";
    }
    capturedWireHeaders.set(taskId, wireMap);

    // Guarantee CORS pass for page_runner.js running on https://www.youtube.com
    const corsFixed = respHeaders.filter((h) => {
      const low = h.name.toLowerCase();
      return (
        low !== "access-control-allow-origin" &&
        low !== "access-control-expose-headers" &&
        low !== "access-control-allow-credentials"
      );
    });
    corsFixed.push({ name: "Access-Control-Allow-Origin", value: "https://www.youtube.com" });
    corsFixed.push({ name: "Access-Control-Allow-Credentials", value: "true" });
    corsFixed.push({ name: "Access-Control-Expose-Headers", value: "*" });
    return { responseHeaders: corsFixed };
  },
  { urls: ["http://*/*", "https://*/*"] },
  ["blocking", "responseHeaders"]
);

function cleanupWebRequest(details) {
  reqIdToTask.delete(details.requestId);
}
browser.webRequest.onCompleted.addListener(cleanupWebRequest, { urls: ["http://*/*", "https://*/*"] });
browser.webRequest.onErrorOccurred.addListener(cleanupWebRequest, { urls: ["http://*/*", "https://*/*"] });

// Handle persistent Port connection from relay.js
browser.runtime.onConnect.addListener((port) => {
  if (port.name !== "yt-vpn-relay" || !port.sender || !port.sender.tab) return;
  relayPort = port;
  relayTabId = port.sender.tab.id;

  port.onMessage.addListener((msg) => {
    if (!msg) return;
    if (msg.kind === "RELAY_READY") {
      relayReady = true;
      const waiters = relayReadyWaiters;
      relayReadyWaiters = [];
      for (const resolve of waiters) resolve(true);
      return;
    }
    void handleRelayTaskEvent(msg);
  });

  port.onDisconnect.addListener(() => {
    if (relayPort === port) {
      relayPort = null;
      relayTabId = null;
      relayReady = false;
    }
  });
});

browser.tabs.onRemoved.addListener((tabId) => {
  if (tabId === relayTabId) {
    relayPort = null;
    relayTabId = null;
    relayReady = false;
  }
});

async function ensureRelayReady() {
  if (relayPort && relayReady && relayTabId !== null) {
    return relayTabId;
  }
  if (creatingRelayPromise) {
    return creatingRelayPromise;
  }

  creatingRelayPromise = (async () => {
    try {
      const existing = await browser.tabs.query({ url: ["*://www.youtube.com/robots.txt*"] });
      const match = existing.find((t) => t.url && t.url.includes("yt_vpn_relay=1"));
      if (match && match.id !== undefined) {
        await browser.tabs.reload(match.id);
      } else {
        await browser.tabs.create({ url: RELAY_URL, active: false });
      }

      const ok = await new Promise((resolve) => {
        if (relayPort && relayReady) {
          resolve(true);
          return;
        }
        const timer = setTimeout(() => resolve(false), 14000);
        relayReadyWaiters.push(() => {
          clearTimeout(timer);
          resolve(true);
        });
      });

      if (!ok || relayTabId === null) {
        throw new Error(
          "فایرفاکس نتوانست تب پل youtube.com را باز کند — مطمئن شوید VPN داخل فایرفاکس روشن و متصل است."
        );
      }
      return relayTabId;
    } finally {
      creatingRelayPromise = null;
    }
  })();

  return creatingRelayPromise;
}

function finalizeTaskCleanup(taskId) {
  pendingTasks.delete(taskId);
  encodedTasks.delete(taskId);
  capturedWireHeaders.delete(taskId);
  metaChainByTask.delete(taskId);
  if (inFlightTasks.delete(taskId)) {
    notifySlotFreed();
  }
}

function abortTaskInRelay(taskId) {
  if (relayPort) {
    try {
      relayPort.postMessage({ kind: "ABORT", id: taskId });
    } catch (_) {}
  }
  finalizeTaskCleanup(taskId);
}

async function handleRelayTaskEvent(msg) {
  const taskId = msg.id;
  if (!taskId || !pendingTasks.has(taskId)) return;

  if (msg.kind === "META") {
    const p = (async () => {
      try {
        const wireHdrs = capturedWireHeaders.get(taskId);
        const mergedHeaders = wireHdrs && Object.keys(wireHdrs).length > 0 ? wireHdrs : (msg.headers || {});
        const res = await fetch(`${bridgeBase}/api/bridge/meta`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            id: taskId,
            status: msg.status || 200,
            url: msg.url || "",
            headers: mergedHeaders,
          }),
        });
        const j = await res.json();
        if (j.abort) {
          abortTaskInRelay(taskId);
        }
      } catch (_) {
        abortTaskInRelay(taskId);
      }
    })();
    metaChainByTask.set(taskId, p);
    await p;
    return;
  }

  if (msg.kind === "CHUNK") {
    const prev = metaChainByTask.get(taskId) || Promise.resolve();
    const next = prev.then(async () => {
      if (!pendingTasks.has(taskId)) return;
      try {
        const bodyBuf = msg.buffer ? new Uint8Array(msg.buffer) : new Uint8Array(0);
        const res = await fetch(
          `${bridgeBase}/api/bridge/chunk?id=${encodeURIComponent(taskId)}&eof=${msg.eof ? "1" : "0"}`,
          {
            method: "POST",
            headers: { "Content-Type": "application/octet-stream" },
            body: bodyBuf,
          }
        );
        const j = await res.json();
        if (j.abort) {
          abortTaskInRelay(taskId);
          return;
        }
        if (msg.eof) {
          finalizeTaskCleanup(taskId);
        }
      } catch (_) {
        abortTaskInRelay(taskId);
      }
    });
    metaChainByTask.set(taskId, next);
    return;
  }

  if (msg.kind === "ERROR") {
    const prev = metaChainByTask.get(taskId) || Promise.resolve();
    await prev;
    try {
      await fetch(`${bridgeBase}/api/bridge/meta`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          id: taskId,
          error: msg.error || "Network error inside Firefox relay tab",
        }),
      });
    } catch (_) {}
    finalizeTaskCleanup(taskId);
  }
}

async function dispatchTaskToRelay(task) {
  inFlightTasks.add(task.id);
  let origHost = "";
  try {
    origHost = new URL(task.url).hostname;
  } catch (_) {}

  pendingTasks.set(task.id, {
    headers: task.headers || {},
    origHost,
  });

  try {
    const tabId = await ensureRelayReady();
    if (!relayPort) {
      throw new Error("Relay tab port disconnected");
    }

    const qKey = `${tabId}|${task.url}`;
    const q = tabUrlQueue.get(qKey) || [];
    q.push(task.id);
    tabUrlQueue.set(qKey, q);

    relayPort.postMessage({
      kind: "EXEC",
      task: {
        id: task.id,
        url: task.url,
        method: task.method || "GET",
        body_b64: task.body_b64 || null,
      },
    });
  } catch (err) {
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
    finalizeTaskCleanup(task.id);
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
      if (isBackendConnected) void syncYoutubeCookies();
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

      if (inFlightTasks.size >= MAX_CONCURRENT_TASKS) {
        await waitForFreeSlot(1500);
      }
      const capacity = Math.max(1, MAX_CONCURRENT_TASKS - inFlightTasks.size);

      const res = await fetch(`${bridgeBase}/api/bridge/poll?wait=8&max=${capacity}`, {
        method: "GET",
        headers: { "X-Extension-Version": EXT_VERSION },
        cache: "no-store",
      });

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
          abortTaskInRelay(aid);
        }
      }

      const tasks = (data && data.tasks) || (data && data.task ? [data.task] : []);
      for (const t of tasks) {
        void dispatchTaskToRelay(t);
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
      relayReady,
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
