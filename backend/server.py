"""Local HTTP server for both the RTL web dashboard and the Firefox WebExtension bridge."""

from __future__ import annotations

import json
import platform
import shutil
import subprocess
import threading
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from backend.bridge import GLOBAL_BRIDGE, BridgeCoordinator
from backend.downloader import (
    DownloadManager,
    InspectManager,
    _clean_error,
    default_download_dir,
    inspect_youtube_url,
    load_app_settings,
    open_folder_in_os,
    pick_cookies_dialog,
    pick_folder_dialog,
    prepare_cookie_payload,
    resolve_ffmpeg_path,
    save_app_settings,
)

UI_HTML_PATH = Path(__file__).resolve().parent.parent / "ui" / "index.html"
DEFAULT_PORT = 8787
DEFAULT_BRIDGE_PORT = 8788


def _open_in_firefox_or_default(url: str) -> None:
    """Prefer opening the panel directly inside Firefox so the extension bridge is active."""
    system = platform.system().lower()
    if system == "darwin" and Path("/Applications/Firefox.app").exists():
        subprocess.Popen(["open", "-a", "Firefox", url])
        return
    if system == "windows":
        ff = shutil.which("firefox")
        for candidate in (
            ff,
            r"C:\Program Files\Mozilla Firefox\firefox.exe",
            r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe",
        ):
            if candidate and Path(candidate).is_file():
                subprocess.Popen([candidate, url])
                return
    webbrowser.open(url)


class BridgeAppHandler(BaseHTTPRequestHandler):
    """Handles UI requests, downloader API, and Firefox Extension long-poll/stream bridge."""

    protocol_version = "HTTP/1.1"
    manager: DownloadManager
    inspector: InspectManager
    bridge: BridgeCoordinator

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _add_cors_headers(self) -> None:
        origin = self.headers.get("Origin") or "*"
        if origin.startswith("moz-extension://") or origin.startswith("http://127.0.0.1") or origin.startswith("http://localhost"):
            self.send_header("Access-Control-Allow-Origin", origin)
        else:
            self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Extension-Version")
        # Release socket immediately so Firefox's 6-connection-per-host pool never saturates!
        self.send_header("Connection", "close")
        self.close_connection = True

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self._add_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_json(self, payload: dict[str, Any], status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._add_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_raw_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return b""
        return self.rfile.read(length)

    def _read_json(self) -> dict[str, Any]:
        raw = self._read_raw_body()
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if route in {"/", "/index.html"}:
            html = UI_HTML_PATH.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()
            self.wfile.write(html)
            return

        if route == "/api/config":
            saved = load_app_settings()
            self._send_json(
                {
                    "default_dir": saved["output_dir"],
                    "use_firefox_vpn": saved["use_firefox_vpn"],
                    "cookie_mode": saved["cookie_mode"],
                    "cookie_file": saved["cookie_file"],
                    "proxy_url": saved["proxy_url"],
                    "has_ffmpeg": resolve_ffmpeg_path() is not None,
                    "bridge": self.bridge.get_status(),
                }
            )
            return

        if route == "/api/bridge/status":
            self._send_json(self.bridge.get_status())
            return

        if route == "/api/bridge/poll":
            wait_sec = float(qs.get("wait", ["8"])[0])
            max_tasks = int(qs.get("max", ["0"])[0])
            ext_ver = self.headers.get("X-Extension-Version", "")
            ua = self.headers.get("User-Agent", "")
            clamped_wait = min(max(wait_sec, 0.05), 15.0)
            if max_tasks >= 1:
                tasks, aborted_ids = self.bridge.poll_tasks(
                    wait_seconds=clamped_wait,
                    max_tasks=max_tasks,
                    version=ext_ver,
                    user_agent=ua,
                )
                self._send_json({"tasks": tasks, "aborted_ids": aborted_ids})
            else:
                task = self.bridge.poll_next_task(
                    wait_seconds=clamped_wait,
                    version=ext_ver,
                    user_agent=ua,
                )
                self._send_json({"task": task})
            return

        if route == "/api/status":
            self._send_json(self.manager.get_state())
            return

        if route == "/api/inspect-status":
            self._send_json(self.inspector.get_state())
            return

        self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        try:
            # Raw binary chunk push from Firefox Extension (zero base64 overhead!)
            if route == "/api/bridge/chunk":
                task_id = qs.get("id", [""])[0]
                eof = qs.get("eof", ["0"])[0] == "1"
                chunk = self._read_raw_body()
                res = self.bridge.submit_chunk(task_id=task_id, data=chunk, eof=eof)
                self._send_json(res)
                return

            data = self._read_json()

            if route == "/api/bridge/meta":
                keep_going = self.bridge.submit_meta(
                    task_id=str(data.get("id", "")),
                    status=int(data.get("status", 200)),
                    final_url=str(data.get("url", "")),
                    headers=data.get("headers") or {},
                    error=data.get("error"),
                )
                self._send_json({"ok": True, "abort": not keep_going})
                return

            if route == "/api/bridge/cookies":
                self.bridge.update_synced_cookies(
                    netscape_text=str(data.get("netscape_cookies", "")),
                    count=int(data.get("count", 0)),
                    has_login=bool(data.get("has_login", False)),
                )
                self._send_json({"ok": True})
                return

            if route == "/api/save-settings":
                saved = save_app_settings(data)
                self._send_json({"ok": True, "settings": saved})
                return

            if route == "/api/check-cookies":
                cookie_source = data.get("cookie_source")
                save_app_settings(data)
                diag = prepare_cookie_payload(cookie_source)
                self._send_json(
                    {
                        "status": diag.status,
                        "resolved_source": diag.resolved_source,
                        "message": diag.message,
                    }
                )
                return

            if route == "/api/inspect-start":
                url = str(data.get("url", "")).strip()
                mode = str(data.get("mode", "auto"))
                cookie_source = data.get("cookie_source", "extension")
                proxy_url = data.get("proxy_url")
                detail_level = str(data.get("detail_level", "full"))
                use_firefox_vpn = bool(data.get("use_firefox_vpn", True))
                save_app_settings(
                    {
                        "use_firefox_vpn": use_firefox_vpn,
                        "cookie_mode": data.get("cookie_mode"),
                        "cookie_file": data.get("cookie_file"),
                        "proxy_url": proxy_url,
                    }
                )
                self.inspector.start(
                    url_text=url,
                    mode=mode,
                    cookie_source=cookie_source,
                    proxy_url=proxy_url,
                    detail_level=detail_level,
                    use_firefox_vpn=use_firefox_vpn,
                )
                self._send_json({"ok": True})
                return

            if route == "/api/inspect":
                url = str(data.get("url", "")).strip()
                mode = str(data.get("mode", "auto"))
                cookie_source = data.get("cookie_source", "extension")
                proxy_url = data.get("proxy_url")
                detail_level = str(data.get("detail_level", "full"))
                use_firefox_vpn = bool(data.get("use_firefox_vpn", True))
                result = inspect_youtube_url(
                    url,
                    mode=mode,
                    cookie_source=cookie_source,
                    proxy_url=proxy_url,
                    detail_level=detail_level,
                    use_firefox_vpn=use_firefox_vpn,
                )
                self._send_json(result)
                return

            if route == "/api/download":
                items = data.get("items") or []
                quality = str(data.get("quality", "720"))
                output_dir = str(data.get("output_dir") or default_download_dir())
                playlist_title = data.get("playlist_title")
                cookie_source = data.get("cookie_source", "extension")
                proxy_url = data.get("proxy_url")
                custom_name = data.get("custom_name")
                use_firefox_vpn = bool(data.get("use_firefox_vpn", True))
                save_app_settings(
                    {
                        "output_dir": output_dir,
                        "use_firefox_vpn": use_firefox_vpn,
                        "cookie_mode": data.get("cookie_mode"),
                        "cookie_file": data.get("cookie_file"),
                        "proxy_url": proxy_url,
                    }
                )
                self.manager.start_job(
                    items=items,
                    quality_key=quality,
                    output_dir=output_dir,
                    playlist_title=playlist_title,
                    cookie_source=cookie_source,
                    proxy_url=proxy_url,
                    custom_name=custom_name,
                    use_firefox_vpn=use_firefox_vpn,
                )
                self._send_json({"ok": True})
                return

            if route == "/api/pause":
                paused = self.manager.pause()
                self._send_json({"paused": paused})
                return

            if route == "/api/resume":
                resumed = self.manager.resume()
                self._send_json({"resumed": resumed})
                return

            if route == "/api/cancel":
                cancelled = self.manager.cancel()
                self._send_json({"cancelled": cancelled})
                return

            if route == "/api/open-folder":
                target = Path(str(data.get("path") or default_download_dir())).expanduser()
                open_folder_in_os(target)
                self._send_json({"ok": True})
                return

            if route == "/api/pick-folder":
                initial = Path(str(data.get("initial_dir") or default_download_dir())).expanduser()
                chosen = pick_folder_dialog(initial)
                if chosen:
                    save_app_settings({"output_dir": chosen})
                self._send_json({"path": chosen})
                return

            if route == "/api/pick-cookies":
                chosen = pick_cookies_dialog()
                if chosen:
                    save_app_settings({"cookie_mode": "file", "cookie_file": chosen})
                self._send_json({"path": chosen})
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._send_json({"error": _clean_error(exc)}, status=HTTPStatus.BAD_REQUEST)


def create_server(
    host: str = "127.0.0.1",
    port: int = 0,
    bridge: BridgeCoordinator | None = None,
) -> ThreadingHTTPServer:
    """Create the local HTTP server bound to `host:port`."""
    manager = DownloadManager()
    inspector = InspectManager()
    active_bridge = bridge or GLOBAL_BRIDGE

    class BoundHandler(BridgeAppHandler):
        pass

    BoundHandler.manager = manager
    BoundHandler.inspector = inspector
    BoundHandler.bridge = active_bridge
    return ThreadingHTTPServer((host, port), BoundHandler)


def main() -> None:
    """Start the UI server (port 8787) and dedicated Firefox bridge server (port 8788)."""
    ui_server = None
    for candidate_port in (DEFAULT_PORT, 8789, 0):
        try:
            ui_server = create_server("127.0.0.1", candidate_port)
            break
        except OSError:
            continue
    if ui_server is None:
        raise RuntimeError("Could not bind local UI server port.")

    # Dedicated port 8788 for Firefox Extension bridge so browser per-origin connection limits never collide with UI tabs
    bridge_server = None
    try:
        bridge_server = create_server("127.0.0.1", DEFAULT_BRIDGE_PORT)
        threading.Thread(target=bridge_server.serve_forever, daemon=True).start()
    except OSError:
        bridge_server = None

    actual_port = ui_server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}"
    print(f"Firefox YouTube Bridge & Downloader UI is running at: {url}")
    if bridge_server:
        print(f"Dedicated Firefox Extension Bridge port active on: http://127.0.0.1:{DEFAULT_BRIDGE_PORT}")
    print("Load/Reload the extension from extension/manifest.json in Firefox (about:debugging).")
    print("Press Ctrl+C to stop.")

    threading.Timer(0.6, lambda: _open_in_firefox_or_default(url)).start()
    try:
        ui_server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        ui_server.server_close()
        if bridge_server:
            bridge_server.server_close()
