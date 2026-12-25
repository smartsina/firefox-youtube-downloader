"""Unit and end-to-end tests for the Firefox VPN Bridge RequestHandler, downloader, and packager."""

from __future__ import annotations

import json
import threading
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yt_dlp
from yt_dlp.networking.common import Request
from yt_dlp.networking.exceptions import HTTPError

from backend import downloader
from backend.bridge import GLOBAL_BRIDGE, firefox_bridge_context
from backend.downloader import (
    DownloadManager,
    ItemDownloadState,
    extract_qualities_from_info,
    inspect_youtube_url,
    load_app_settings,
    parse_youtube_url,
    prepare_cookie_payload,
    sanitize_filename,
    save_app_settings,
)
from backend.server import create_server
from build_extension import build_extension_package


def test_end_to_end_firefox_extension_bridge_streaming() -> None:
    """Simulate Firefox Extension long-polling, cookie syncing, and streaming binary chunks to yt-dlp."""
    server = create_server("127.0.0.1", 0, bridge=GLOBAL_BRIDGE)
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    stop_ext = threading.Event()
    received_tasks: list[dict] = []

    def simulated_firefox_extension() -> None:
        # 1. Sync live YouTube cookies from simulated Firefox
        netscape = (
            "# Netscape HTTP Cookie File\n"
            ".youtube.com\tTRUE\t/\tTRUE\t2147483647\tLOGIN_INFO\tsim_login_tok\n"
            ".youtube.com\tTRUE\t/\tTRUE\t2147483647\tSAPISID\tsim_sapisid\n"
        )
        ck_req = urllib.request.Request(
            f"{base_url}/api/bridge/cookies",
            data=json.dumps(
                {"netscape_cookies": netscape, "count": 2, "has_login": True}
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(ck_req, timeout=5).read()

        # 2. Poll and execute tasks like extension/background.js
        while not stop_ext.is_set():
            try:
                with urllib.request.urlopen(f"{base_url}/api/bridge/poll?wait=0.4&max=4", timeout=3) as resp:
                    assert resp.headers.get("Connection", "").lower() == "close"
                    payload = json.loads(resp.read().decode("utf-8"))
            except Exception:
                break

            tasks = payload.get("tasks") or []
            for task in tasks:
                received_tasks.append(task)
                t_id = task["id"]

                if "flaky-once" in task["url"] and sum(1 for r in received_tasks if "flaky-once" in r["url"]) == 1:
                    meta_err = urllib.request.Request(
                        f"{base_url}/api/bridge/meta",
                        data=json.dumps({"id": t_id, "error": "Transient VPN reset"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    urllib.request.urlopen(meta_err, timeout=5).read()
                    continue

                if "notfound" in task["url"]:
                    meta_req = urllib.request.Request(
                        f"{base_url}/api/bridge/meta",
                        data=json.dumps(
                            {"id": t_id, "status": 404, "url": task["url"], "headers": {}}
                        ).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    urllib.request.urlopen(meta_req, timeout=5).read()
                    eof_req = urllib.request.Request(
                        f"{base_url}/api/bridge/chunk?id={t_id}&eof=1",
                        data=b"missing",
                        method="POST",
                    )
                    try:
                        urllib.request.urlopen(eof_req, timeout=5).read()
                    except OSError:
                        pass
                    continue

                part1 = b"CHUNK_ONE_" * 500
                part2 = b"CHUNK_TWO_" * 500
                total_len = len(part1) + len(part2)

                meta_req = urllib.request.Request(
                    f"{base_url}/api/bridge/meta",
                    data=json.dumps(
                        {
                            "id": t_id,
                            "status": 206,
                            "url": task["url"],
                            "headers": {
                                "Content-Type": "video/mp4",
                                "Content-Length": str(total_len),
                            },
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                urllib.request.urlopen(meta_req, timeout=5).read()

                c1_req = urllib.request.Request(
                    f"{base_url}/api/bridge/chunk?id={t_id}&eof=0",
                    data=part1,
                    headers={"Content-Type": "application/octet-stream"},
                    method="POST",
                )
                urllib.request.urlopen(c1_req, timeout=5).read()

                c2_req = urllib.request.Request(
                    f"{base_url}/api/bridge/chunk?id={t_id}&eof=1",
                    data=part2,
                    headers={"Content-Type": "application/octet-stream"},
                    method="POST",
                )
                urllib.request.urlopen(c2_req, timeout=5).read()

    ext_thread = threading.Thread(target=simulated_firefox_extension, daemon=True)
    ext_thread.start()

    try:
        # Wait briefly for simulated extension to connect & sync cookies
        for _ in range(30):
            if GLOBAL_BRIDGE.is_connected() and GLOBAL_BRIDGE.get_synced_cookies()[1]:
                break
            threading.Event().wait(0.05)

        assert GLOBAL_BRIDGE.is_connected()
        diag = prepare_cookie_payload("extension")
        assert diag.status == "authenticated"
        assert "LOGIN_INFO" in (diag.netscape_text or "")

        # Route a real yt-dlp Request through FirefoxBridgeRH!
        with firefox_bridge_context(enabled=True):
            ydl = yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True})
            resp = ydl.urlopen(
                Request(
                    "https://rr1---sn-test.googlevideo.com/videoplayback?itag=135",
                    headers={"Range": "bytes=0-9999"},
                )
            )
            assert resp.status == 206
            body = resp.read()
            assert body == (b"CHUNK_ONE_" * 500) + (b"CHUNK_TWO_" * 500)

            # Verify transient VPN error is automatically retried transparently
            retry_resp = ydl.urlopen(Request("https://www.youtube.com/youtubei/v1/next?flaky-once=1"))
            assert retry_resp.status == 206
            assert len(retry_resp.read()) == 10000

            # Verify HTTP 404 raises yt-dlp HTTPError properly
            with pytest.raises(HTTPError) as exc_info:
                ydl.urlopen(Request("https://www.youtube.com/notfound"))
            assert exc_info.value.status == 404

        assert len(received_tasks) == 4
        assert received_tasks[0]["headers"].get("Range") == "bytes=0-9999"
    finally:
        stop_ext.set()
        ext_thread.join(timeout=2)
        server.shutdown()
        server.server_close()


def test_parse_youtube_urls() -> None:
    v1 = parse_youtube_url("https://www.youtube.com/watch?v=j5TXBpEQP3o")
    assert v1 is not None and v1.kind == "video"
    pl = parse_youtube_url("https://youtube.com/playlist?list=PLAu43_uf7P18izTof-XmOO64n0K8HPeFt")
    assert pl is not None and pl.kind == "playlist"
    mixed = parse_youtube_url("https://www.youtube.com/watch?v=j5TXBpEQP3o&list=PLAu43")
    assert mixed is not None and mixed.kind == "video_in_playlist"
    assert parse_youtube_url("https://example.org") is None


def test_actual_qualities_and_playlist_sizes() -> None:
    sample = {
        "duration": 100,
        "formats": [
            {"format_id": "sb0", "ext": "mhtml", "vcodec": "images", "acodec": "none", "height": 1080},
            {"format_id": "140", "ext": "m4a", "vcodec": "none", "acodec": "mp4a", "filesize": 2 * 1024 * 1024},
            {"format_id": "135", "ext": "mp4", "vcodec": "avc1", "acodec": "none", "height": 480, "filesize": 15 * 1024 * 1024},
        ],
    }
    opts = extract_qualities_from_info(sample)
    assert [o.key for o in opts] == ["480", "audio"]
    assert opts[0].size_text == "17.0 MB"

    fake_flat = {
        "title": "Course",
        "webpage_url": "https://www.youtube.com/playlist?list=PL1",
        "entries": [
            {"id": "v1", "title": "L1", "duration": 100},
            {"id": "v2", "title": "L2", "duration": 100},
        ],
    }
    mock_ydl = MagicMock()
    mock_ydl.__enter__.return_value.extract_info.return_value = fake_flat

    with (
        patch.object(downloader.yt_dlp, "YoutubeDL", return_value=mock_ydl),
        patch.object(downloader, "_inspect_single_video_raw", return_value=sample),
    ):
        res_full = inspect_youtube_url(
            "https://www.youtube.com/playlist?list=PL1",
            mode="playlist",
            cookie_source="none",
            detail_level="full",
            use_firefox_vpn=False,
        )
        res_fast = inspect_youtube_url(
            "https://www.youtube.com/playlist?list=PL1",
            mode="playlist",
            cookie_source="none",
            detail_level="fast",
            use_firefox_vpn=False,
        )

    assert [q["key"] for q in res_full["qualities"]] == ["480", "audio"]
    assert res_full["entries"][0]["sizes"]["480"] == 17 * 1024 * 1024
    assert res_fast["detail_level"] == "fast"
    assert res_fast["count"] == 2


def test_custom_naming_and_dual_progress(tmp_path: Path) -> None:
    mgr = DownloadManager()
    mb = 1024 * 1024
    mgr._state.status = "running"
    mgr._state.total_items = 2
    mgr._state.items = [
        ItemDownloadState(index=1, title="A", url="u1", status="completed", percent=100.0, downloaded_bytes=10 * mb, total_bytes=10 * mb),
        ItemDownloadState(index=2, title="B", url="u2", status="downloading", percent=50.0, downloaded_bytes=15 * mb, total_bytes=30 * mb),
    ]
    with mgr._lock:
        mgr._recompute_overall_locked()
    st = mgr.get_state()
    assert st["overall_percent"] == 62.5
    assert st["completed_count"] == 1

    # Custom playlist naming
    mgr2 = DownloadManager()
    called_outtmpl: list[str] = []

    class FakeYDL:
        def __init__(self, opts):
            if "outtmpl" in opts:
                called_outtmpl.append(opts["outtmpl"])

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=True):
            target = Path(called_outtmpl[-1].replace("%(ext)s", "mp4"))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"ok")
            return {"requested_downloads": [{"filepath": str(target)}]}

    with patch.object(downloader.yt_dlp, "YoutubeDL", FakeYDL):
        mgr2.start_job(
            items=[
                {"index": 1, "title": "Raw 1", "url": "https://youtube.com/watch?v=1"},
                {"index": 2, "title": "Raw 2", "url": "https://youtube.com/watch?v=2"},
            ],
            quality_key="480",
            output_dir=str(tmp_path),
            playlist_title="Raw Playlist",
            cookie_source="none",
            custom_name="Physics 1",
            use_firefox_vpn=False,
        )
        assert mgr2._worker is not None
        mgr2._worker.join(timeout=5)

    st2 = mgr2.get_state()
    assert st2["completed_files"] == ["01 - Physics 1.mp4", "02 - Physics 1.mp4"]


def test_settings_and_extension_packager(tmp_path: Path) -> None:
    cfg = tmp_path / "settings.json"
    save_app_settings({"output_dir": "/tmp/dl", "use_firefox_vpn": False}, cfg)
    loaded = load_app_settings(cfg)
    assert loaded["output_dir"] == "/tmp/dl"
    assert loaded["use_firefox_vpn"] is False
    assert sanitize_filename("A:B*C?") == "A_B_C_"

    zip_p, xpi_p = build_extension_package()
    assert zip_p.is_file() and xpi_p.is_file()
    with zipfile.ZipFile(xpi_p, "r") as zf:
        names = set(zf.namelist())
        assert {
            "manifest.json",
            "background.js",
            "relay.js",
            "page_runner.js",
            "popup.html",
            "popup.js",
            "content.js",
        }.issubset(names)


def test_pause_and_resume_mid_download(tmp_path: Path) -> None:
    mgr = DownloadManager()
    attempt_count = 0
    started_first_chunk = threading.Event()

    class PausableFakeYDL:
        def __init__(self, opts):
            self.opts = opts
            assert opts.get("continuedl") is True

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=True):
            nonlocal attempt_count
            attempt_count += 1
            hooks = self.opts.get("progress_hooks") or []
            if attempt_count == 1:
                for h in hooks:
                    h(
                        {
                            "status": "downloading",
                            "filename": "part.mp4",
                            "downloaded_bytes": 500_000,
                            "total_bytes": 1_000_000,
                        }
                    )
                started_first_chunk.set()
                # Wait briefly for test thread to trigger pause(), then invoke hook again
                for _ in range(40):
                    threading.Event().wait(0.02)
                    for h in hooks:
                        h(
                            {
                                "status": "downloading",
                                "filename": "part.mp4",
                                "downloaded_bytes": 520_000,
                                "total_bytes": 1_000_000,
                            }
                        )

            target = Path(self.opts["outtmpl"].replace("%(ext)s", "mp4"))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"x" * 1024)
            return {"requested_downloads": [{"filepath": str(target)}]}

    with patch.object(downloader.yt_dlp, "YoutubeDL", PausableFakeYDL):
        mgr.start_job(
            items=[{"index": 1, "title": "Lecture 1", "url": "https://youtube.com/watch?v=1"}],
            quality_key="480",
            output_dir=str(tmp_path),
            playlist_title="Course",
            cookie_source="none",
            use_firefox_vpn=False,
        )
        assert started_first_chunk.wait(timeout=3)
        assert mgr.pause() is True
        threading.Event().wait(0.06)

        paused_state = mgr.get_state()
        assert paused_state["status"] == "paused"
        assert paused_state["items"][0]["status"] == "paused"
        assert paused_state["errors"] == []

        assert mgr.resume() is True
        assert mgr._worker is not None
        mgr._worker.join(timeout=5)

    final_state = mgr.get_state()
    assert final_state["status"] == "completed"
    assert final_state["errors"] == []
    assert attempt_count == 2
    assert len(final_state["completed_files"]) == 1
