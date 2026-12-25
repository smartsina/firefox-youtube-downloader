"""Firefox WebExtension HTTP/HTTPS bridge and custom yt-dlp RequestHandler.

Routes yt-dlp network requests (metadata, player JS, and chunked video/audio streams)
through the connected Firefox extension so all YouTube traffic uses Firefox's active
VPN/proxy extension and live logged-in YouTube session cookies.
"""

from __future__ import annotations

import base64
import collections
import contextlib
import io
import queue
import threading
import time
import urllib.parse
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from yt_dlp.networking.common import (
    Features,
    Request,
    RequestHandler,
    Response,
    register_preference,
    register_rh,
)
from yt_dlp.networking.exceptions import (
    HTTPError,
    TransportError,
    UnsupportedRequest,
)

_THREAD_STATE = threading.local()


def is_bridge_enabled_for_thread() -> bool:
    """Return True if the current thread should route yt-dlp requests via Firefox."""
    return bool(getattr(_THREAD_STATE, "use_firefox_bridge", False))


@contextlib.contextmanager
def firefox_bridge_context(enabled: bool = True) -> Iterator[None]:
    """Enable or disable the Firefox extension network bridge on the current thread."""
    prev = getattr(_THREAD_STATE, "use_firefox_bridge", False)
    _THREAD_STATE.use_firefox_bridge = enabled
    try:
        yield
    finally:
        _THREAD_STATE.use_firefox_bridge = prev


@dataclass
class BridgeTask:
    """Represents one HTTP/HTTPS request queued for execution inside Firefox."""

    task_id: str
    url: str
    method: str
    headers: dict[str, str]
    body_b64: str | None
    created_at: float = field(default_factory=time.monotonic)
    meta_event: threading.Event = field(default_factory=threading.Event)
    chunk_queue: queue.Queue[bytes | None | Exception] = field(default_factory=queue.Queue)
    status: int = 200
    final_url: str = ""
    resp_headers: dict[str, str] = field(default_factory=dict)
    error: str | None = None
    aborted: bool = False


class BridgeStream(io.RawIOBase):
    """Readable binary stream fed by raw chunks pushed from the Firefox extension."""

    def __init__(self, task: BridgeTask, coordinator: "BridgeCoordinator", timeout: float) -> None:
        super().__init__()
        self._task = task
        self._coordinator = coordinator
        self._timeout = max(30.0, timeout)
        self._leftover = bytearray()
        self._eof = False

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        if self.closed or self._eof:
            return 0
        mv = memoryview(b)
        target_len = len(mv)
        if target_len == 0:
            return 0

        if not self._leftover:
            try:
                item = self._task.chunk_queue.get(timeout=self._timeout)
            except queue.Empty as exc:
                self._coordinator.mark_task_aborted(self._task.task_id)
                raise TransportError(cause="Timeout waiting for data chunk from Firefox extension") from exc

            if item is None:
                self._eof = True
                self._coordinator.finish_task(self._task.task_id)
                return 0
            if isinstance(item, Exception):
                self._eof = True
                self._coordinator.finish_task(self._task.task_id)
                raise TransportError(cause=item) from item
            self._leftover.extend(item)

        take = min(target_len, len(self._leftover))
        mv[:take] = self._leftover[:take]
        del self._leftover[:take]
        return take

    def close(self) -> None:
        if not self.closed:
            if not self._eof:
                self._coordinator.mark_task_aborted(self._task.task_id)
            else:
                self._coordinator.finish_task(self._task.task_id)
        super().close()


class BridgeCoordinator:
    """Coordinates batch long-polling, out-of-band abort signaling, and chunked streaming."""

    CONNECTION_TTL_SEC = 40.0

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._pending: collections.deque[BridgeTask] = collections.deque()
        self._active: dict[str, BridgeTask] = {}
        self._recent_aborted: collections.deque[str] = collections.deque(maxlen=64)
        self._last_poll_monotonic: float = 0.0
        self._extension_version: str = ""
        self._user_agent: str = ""
        self._synced_netscape_cookies: str = ""
        self._synced_has_login: bool = False
        self._synced_cookie_count: int = 0
        self._synced_at: float = 0.0
        self._total_requests_proxied: int = 0
        self._total_bytes_proxied: int = 0

    def record_heartbeat(self, version: str = "", user_agent: str = "") -> None:
        with self._cond:
            self._last_poll_monotonic = time.monotonic()
            if version:
                self._extension_version = version
            if user_agent:
                self._user_agent = user_agent

    def is_connected(self) -> bool:
        with self._cond:
            if self._last_poll_monotonic <= 0:
                return False
            return (time.monotonic() - self._last_poll_monotonic) <= self.CONNECTION_TTL_SEC

    def update_synced_cookies(self, netscape_text: str, count: int, has_login: bool) -> None:
        with self._cond:
            self._last_poll_monotonic = time.monotonic()
            self._synced_netscape_cookies = netscape_text or ""
            self._synced_cookie_count = int(count)
            self._synced_has_login = bool(has_login)
            self._synced_at = time.time()

    def get_synced_cookies(self) -> tuple[str, bool, int]:
        """Return `(netscape_text, has_login, cookie_count)` synced from Firefox."""
        with self._cond:
            return (
                self._synced_netscape_cookies,
                self._synced_has_login,
                self._synced_cookie_count,
            )

    def get_status(self) -> dict[str, Any]:
        with self._cond:
            connected = (
                self._last_poll_monotonic > 0
                and (time.monotonic() - self._last_poll_monotonic) <= self.CONNECTION_TTL_SEC
            )
            return {
                "connected": connected,
                "extension_version": self._extension_version,
                "has_youtube_login": self._synced_has_login,
                "cookie_count": self._synced_cookie_count,
                "pending_tasks": len(self._pending),
                "active_tasks": len(self._active),
                "total_requests_proxied": self._total_requests_proxied,
                "total_bytes_proxied": self._total_bytes_proxied,
            }

    def enqueue_request(
        self,
        url: str,
        method: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> BridgeTask:
        body_b64 = base64.b64encode(body).decode("ascii") if body else None
        task = BridgeTask(
            task_id=uuid.uuid4().hex[:12],
            url=url,
            method=method.upper(),
            headers=headers,
            body_b64=body_b64,
            final_url=url,
        )
        with self._cond:
            self._pending.append(task)
            self._active[task.task_id] = task
            self._total_requests_proxied += 1
            self._cond.notify_all()
        return task

    def poll_tasks(
        self,
        wait_seconds: float = 8.0,
        max_tasks: int = 4,
        version: str = "",
        user_agent: str = "",
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Wait for up to `max_tasks` pending tasks and return `(tasks, aborted_ids)`."""
        deadline = time.monotonic() + wait_seconds
        max_tasks = max(1, min(int(max_tasks), 8))
        with self._cond:
            self._last_poll_monotonic = time.monotonic()
            if version:
                self._extension_version = version
            if user_agent:
                self._user_agent = user_agent

            while not self._pending and not self._recent_aborted:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)
                self._last_poll_monotonic = time.monotonic()

            batch: list[dict[str, Any]] = []
            while self._pending and len(batch) < max_tasks:
                t = self._pending.popleft()
                if t.aborted:
                    continue
                batch.append(
                    {
                        "id": t.task_id,
                        "url": t.url,
                        "method": t.method,
                        "headers": t.headers,
                        "body_b64": t.body_b64,
                    }
                )

            aborted_ids = list(self._recent_aborted)
            self._recent_aborted.clear()
            return batch, aborted_ids

    def poll_next_task(
        self,
        wait_seconds: float = 8.0,
        version: str = "",
        user_agent: str = "",
    ) -> dict[str, Any] | None:
        """Backwards-compatible single-task poll helper."""
        batch, _ = self.poll_tasks(
            wait_seconds=wait_seconds,
            max_tasks=1,
            version=version,
            user_agent=user_agent,
        )
        return batch[0] if batch else None

    def submit_meta(
        self,
        task_id: str,
        status: int = 200,
        final_url: str = "",
        headers: dict[str, str] | None = None,
        error: str | None = None,
    ) -> bool:
        with self._cond:
            self._last_poll_monotonic = time.monotonic()
            task = self._active.get(task_id)
            if not task or task.aborted:
                return False
            if error:
                task.error = error
                task.chunk_queue.put(RuntimeError(error))
            else:
                task.status = int(status)
                task.final_url = final_url or task.url
                task.resp_headers = dict(headers or {})
            task.meta_event.set()
            return not task.aborted

    def submit_chunk(self, task_id: str, data: bytes, eof: bool) -> dict[str, Any]:
        with self._cond:
            self._last_poll_monotonic = time.monotonic()
            task = self._active.get(task_id)
            if not task or task.aborted:
                return {"ok": False, "abort": True}
            if data:
                self._total_bytes_proxied += len(data)
                task.chunk_queue.put(data)
            if eof:
                task.chunk_queue.put(None)
            return {"ok": True, "abort": task.aborted}

    def mark_task_aborted(self, task_id: str) -> None:
        with self._cond:
            task = self._active.pop(task_id, None)
            if task:
                task.aborted = True
            self._recent_aborted.append(task_id)
            self._cond.notify_all()

    def finish_task(self, task_id: str) -> None:
        with self._cond:
            self._active.pop(task_id, None)

    def abort_all_active(self) -> None:
        with self._cond:
            self._pending.clear()
            for tid, task in list(self._active.items()):
                task.aborted = True
                task.error = "Cancelled by user"
                task.meta_event.set()
                task.chunk_queue.put(RuntimeError("Cancelled by user"))
                self._recent_aborted.append(tid)
            self._active.clear()
            self._cond.notify_all()


GLOBAL_BRIDGE = BridgeCoordinator()


def _extract_request_body(data: Any) -> bytes | None:
    if data is None:
        return None
    if isinstance(data, bytes):
        return data
    if isinstance(data, bytearray | memoryview):
        return bytes(data)
    if isinstance(data, str):
        return data.encode("utf-8")
    if hasattr(data, "read"):
        return data.read()
    return bytes(data)


@register_rh
class FirefoxBridgeRH(RequestHandler):
    """Custom yt-dlp RequestHandler that tunnels HTTP/HTTPS through Firefox's fetch()."""

    _SUPPORTED_URL_SCHEMES = ("http", "https")
    _SUPPORTED_PROXY_SCHEMES = None
    _SUPPORTED_FEATURES = (Features.NO_PROXY, Features.ALL_PROXY)
    RH_NAME = "firefox_bridge"

    def _check_extensions(self, extensions: dict[str, Any]) -> None:
        super()._check_extensions(extensions)
        extensions.pop("cookiejar", None)
        extensions.pop("timeout", None)
        extensions.pop("legacy_ssl", None)
        extensions.pop("keep_header_casing", None)

    def _validate(self, request: Request) -> None:
        if not is_bridge_enabled_for_thread():
            raise UnsupportedRequest("Firefox bridge is not enabled for this thread")
        parsed = urllib.parse.urlparse(request.url)
        if parsed.hostname in {"127.0.0.1", "localhost", "::1"}:
            raise UnsupportedRequest("Localhost requests bypass Firefox bridge")
        super()._validate(request)

    def _send(self, request: Request) -> Response:
        if not GLOBAL_BRIDGE.is_connected():
            raise TransportError(
                cause="اکستنشن فایرفاکس متصل نیست. فایرفاکس را باز کنید و مطمئن شوید اکستنشن فعال است."
            )

        raw_headers = self._get_headers(request)
        clean_headers = {
            k: v
            for k, v in raw_headers.items()
            if k.lower() not in {"accept-encoding", "host", "connection", "content-length"}
        }

        has_cookie_hdr = any(k.lower() == "cookie" for k in clean_headers)
        if not has_cookie_hdr:
            cookiejar = self._get_cookiejar(request)
            cookies = cookiejar.get_cookies_for_url(request.url)
            if cookies:
                clean_headers["Cookie"] = "; ".join(f"{c.name}={c.value}" for c in cookies)

        body_bytes = _extract_request_body(request.data)
        method = request.method or ("POST" if body_bytes is not None else "GET")
        # Allow generous timeout (55s) for large YouTube JSON/player requests over browser VPNs
        timeout = max(55.0, self._calculate_timeout(request))

        last_err: str = ""
        for attempt in range(2):
            task = GLOBAL_BRIDGE.enqueue_request(
                url=request.url,
                method=method,
                headers=clean_headers,
                body=body_bytes,
            )

            if not task.meta_event.wait(timeout=timeout):
                GLOBAL_BRIDGE.mark_task_aborted(task.task_id)
                last_err = f"Firefox bridge timed out waiting for response: {request.url}"
                if attempt == 0 and GLOBAL_BRIDGE.is_connected():
                    continue
                raise TransportError(cause=last_err)

            if task.error:
                GLOBAL_BRIDGE.finish_task(task.task_id)
                last_err = task.error
                if (
                    attempt == 0
                    and "cancelled" not in last_err.lower()
                    and GLOBAL_BRIDGE.is_connected()
                ):
                    continue
                raise TransportError(cause=last_err)

            stream = io.BufferedReader(BridgeStream(task, GLOBAL_BRIDGE, timeout=timeout))
            resp = Response(
                fp=stream,
                url=task.final_url or request.url,
                headers=task.resp_headers,
                status=task.status,
            )
            if task.status >= 400:
                raise HTTPError(resp, redirect_loop=False)
            return resp

        raise TransportError(cause=last_err or f"Bridge request failed: {request.url}")


@register_preference(FirefoxBridgeRH)
def _firefox_bridge_preference(handler: RequestHandler, request: Request) -> int:
    return 1000 if is_bridge_enabled_for_thread() else -1000
