/* Page-World Fetch Runner (executes inside https://www.youtube.com/robots.txt?yt_vpn_relay=1)
 * Because requests originate from a real tab (tabId >= 0) with page principal
 * https://www.youtube.com, Firefox VPN extensions (proxy.onRequest) route 100% of
 * requests through Firefox's VPN tunnel instead of bypassing moz-extension:// background fetches.
 */

(function () {
  if (window.__YT_VPN_PAGE_RUNNER_ACTIVE__) return;
  window.__YT_VPN_PAGE_RUNNER_ACTIVE__ = true;

  const HEADER_TIMEOUT_MS = 48000;
  const CHUNK_TIMEOUT_MS = 45000;
  const STREAM_FLUSH_BYTES = 256 * 1024;
  const controllers = new Map(); // taskId -> AbortController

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
      timer = setTimeout(
        () => reject(new Error("Stream chunk read timed out over Firefox VPN")),
        timeoutMs
      );
    });
    try {
      return await Promise.race([reader.read(), timeoutPromise]);
    } finally {
      if (timer) clearTimeout(timer);
    }
  }

  function emitToRelay(payload, transferList) {
    window.postMessage(
      Object.assign({ __ytBridgeDir: "PAGE_TO_EXT" }, payload),
      "*",
      transferList || []
    );
  }

  async function runFetchTask(task) {
    const ac = new AbortController();
    controllers.set(task.id, ac);
    let headerTimer = setTimeout(() => ac.abort(), HEADER_TIMEOUT_MS);

    try {
      // Pass NO custom headers here so Firefox NEVER sends a CORS OPTIONS preflight;
      // background.js webRequest.onBeforeSendHeaders injects exact yt-dlp headers on the wire!
      const opts = {
        method: task.method || "GET",
        mode: "cors",
        credentials: "omit",
        redirect: "follow",
        cache: "no-store",
        signal: ac.signal,
      };
      if (task.body_b64 && task.method !== "GET" && task.method !== "HEAD") {
        opts.body = b64ToUint8Array(task.body_b64);
      }

      const resp = await window.fetch(task.url, opts);
      clearTimeout(headerTimer);
      headerTimer = null;

      const respHeaders = {};
      for (const [k, v] of resp.headers.entries()) {
        respHeaders[k] = v;
      }

      emitToRelay({
        kind: "META",
        id: task.id,
        status: resp.status,
        url: resp.url || task.url,
        headers: respHeaders,
      });

      if (task.method === "HEAD" || !resp.body) {
        emitToRelay({ kind: "CHUNK", id: task.id, eof: true, buffer: new ArrayBuffer(0) });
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
          const merged =
            bufferedBytes > 0 ? concatChunks(bufferChunks, bufferedBytes) : new Uint8Array(0);
          bufferChunks = [];
          bufferedBytes = 0;

          if (!controllers.has(task.id)) {
            try { await reader.cancel(); } catch (_) {}
            return;
          }

          const ab = merged.buffer;
          emitToRelay(
            { kind: "CHUNK", id: task.id, eof: Boolean(done), buffer: ab },
            ab.byteLength > 0 ? [ab] : []
          );
        }

        if (done) break;
      }
    } catch (err) {
      if (headerTimer) clearTimeout(headerTimer);
      emitToRelay({
        kind: "ERROR",
        id: task.id,
        error: String(err && err.message ? err.message : err),
      });
    } finally {
      if (headerTimer) clearTimeout(headerTimer);
      controllers.delete(task.id);
    }
  }

  window.addEventListener("message", (ev) => {
    if (ev.source !== window || !ev.data || ev.data.__ytBridgeDir !== "EXT_TO_PAGE") return;
    const msg = ev.data;
    if (msg.kind === "EXEC" && msg.task) {
      void runFetchTask(msg.task);
    } else if (msg.kind === "ABORT" && msg.id) {
      const ctrl = controllers.get(msg.id);
      controllers.delete(msg.id);
      if (ctrl) ctrl.abort();
    }
  });

  emitToRelay({ kind: "PAGE_READY" });
})();
