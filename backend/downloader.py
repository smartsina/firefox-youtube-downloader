"""Cross-platform YouTube inspection, quality/size calculation, and Firefox-bridged downloader."""

from __future__ import annotations

import concurrent.futures
import io
import json
import os
import platform
import re
import shutil
import subprocess
import sysconfig
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, urlparse

import yt_dlp
from yt_dlp.cookies import YoutubeDLCookieJar, load_cookies

from backend.bridge import GLOBAL_BRIDGE, firefox_bridge_context

ANSI_REGEX = re.compile(r"\x1b\[[0-9;]*m")
URL_REGEX = re.compile(r"https?://[^\s<>\"']+")
QUALITY_LABEL_RE = re.compile(r"\b(4320|2160|1440|1080|720|480|360|240|144)p\b", re.IGNORECASE)
FAST_BATCH_QUALITIES = ("2160", "1440", "1080", "720", "480", "360", "240", "audio")
KNOWN_BROWSERS = ("firefox", "chrome", "brave", "safari", "edge", "opera", "chromium")
SETTINGS_PATH = Path(__file__).resolve().parent.parent / "settings.json"


class DownloadCancelled(Exception):
    """Raised when the user cancels an active inspection or download job."""


class DownloadPaused(Exception):
    """Raised when the user pauses an active download job (preserving .part files)."""


@dataclass(frozen=True)
class ParsedYouTubeURL:
    """Classified YouTube link extracted from text."""

    kind: Literal["video", "playlist", "video_in_playlist"]
    original_url: str
    video_url: str | None
    playlist_url: str | None


@dataclass(frozen=True)
class QualityOption:
    """Selectable video or audio quality option."""

    key: str
    label: str
    height: int | None = None
    size_bytes: int | None = None
    size_text: str = ""


@dataclass(frozen=True)
class CookieDiagnosis:
    """Result of loading and verifying YouTube authentication cookies in memory."""

    status: Literal["authenticated", "unauthenticated", "none", "error"]
    resolved_source: str
    message: str
    netscape_text: str | None = None


def default_download_dir() -> Path:
    """Return cross-platform default download folder."""
    return Path.home() / "Downloads" / "YouTubeDownloads"


def load_app_settings(settings_file: Path = SETTINGS_PATH) -> dict[str, Any]:
    """Load persisted user settings from disk, returning safe defaults when absent."""
    defaults: dict[str, Any] = {
        "output_dir": str(default_download_dir()),
        "use_firefox_vpn": True,
        "cookie_mode": "extension",
        "cookie_file": "",
        "proxy_url": "",
    }
    if not settings_file.is_file():
        return defaults
    try:
        raw = json.loads(settings_file.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k in ("output_dir", "cookie_mode", "cookie_file", "proxy_url"):
                if isinstance(raw.get(k), str) and (k != "output_dir" or raw[k].strip()):
                    defaults[k] = raw[k].strip()
            if isinstance(raw.get("use_firefox_vpn"), bool):
                defaults["use_firefox_vpn"] = raw["use_firefox_vpn"]
    except Exception:
        pass
    return defaults


def save_app_settings(updates: dict[str, Any], settings_file: Path = SETTINGS_PATH) -> dict[str, Any]:
    """Merge and persist user settings to `settings.json`."""
    current = load_app_settings(settings_file)
    for k in ("output_dir", "cookie_mode", "cookie_file", "proxy_url"):
        if k in updates and updates[k] is not None:
            val = str(updates[k]).strip()
            if k == "output_dir" and not val:
                continue
            current[k] = val
    if "use_firefox_vpn" in updates and updates["use_firefox_vpn"] is not None:
        current["use_firefox_vpn"] = bool(updates["use_firefox_vpn"])
    try:
        settings_file.write_text(
            json.dumps(current, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass
    return current


def resolve_ffmpeg_path() -> str | None:
    """Return ffmpeg binary path from system PATH or bundled imageio-ffmpeg."""
    for candidate_dir in ("/opt/homebrew/bin", "/usr/local/bin"):
        candidate = Path(candidate_dir) / "ffmpeg"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def resolve_js_runtimes() -> dict[str, dict[str, Any]]:
    """Discover installed JS runtimes (deno, node, bun, quickjs) across Mac & Windows."""
    is_win = platform.system().lower() == "windows"
    ext = ".exe" if is_win else ""
    home = Path.home()

    search_dirs: list[Path] = []
    scripts_dir = sysconfig.get_path("scripts")
    if scripts_dir:
        search_dirs.append(Path(scripts_dir))

    if is_win:
        prog = os.environ.get("ProgramFiles", r"C:\Program Files")
        local_app = os.environ.get("LOCALAPPDATA", "")
        search_dirs.extend(
            [
                Path(prog) / "nodejs",
                Path(local_app) / "Programs" / "nodejs" if local_app else home,
                home / ".deno" / "bin",
                home / ".bun" / "bin",
            ]
        )
    else:
        search_dirs.extend(
            [
                Path("/opt/homebrew/bin"),
                Path("/usr/local/bin"),
                home / ".deno" / "bin",
                home / ".bun" / "bin",
            ]
        )

    candidates = (
        ("deno", "deno"),
        ("node", "node"),
        ("bun", "bun"),
        ("quickjs", "qjs"),
    )
    runtimes: dict[str, dict[str, Any]] = {}
    for runtime_key, binary_name in candidates:
        found = shutil.which(binary_name)
        if not found:
            for d in search_dirs:
                p = d / f"{binary_name}{ext}"
                if p.is_file() and os.access(p, os.X_OK):
                    found = str(p)
                    break
        runtimes[runtime_key] = {"path": found} if found else {}

    return runtimes


def sanitize_filename(name: str, max_len: int = 80) -> str:
    """Sanitize a string for safe folder/file names on both macOS and Windows."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name).strip(" .")
    if not cleaned:
        return "YouTube_Playlist"
    return cleaned[:max_len].rstrip(" .")


def format_bytes(num_bytes: int | float | None) -> str:
    """Format byte size into KB/MB/GB."""
    if not num_bytes or num_bytes <= 0:
        return ""
    val = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            return f"{val:.1f} {unit}" if unit in {"MB", "GB"} else f"{val:.0f} {unit}"
        val /= 1024.0
    return ""


def format_duration(seconds: int | float | None) -> str:
    """Format duration seconds as MM:SS or HH:MM:SS."""
    if not seconds or seconds <= 0:
        return "--:--"
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def open_folder_in_os(path: Path) -> None:
    """Open `path` in Finder (macOS), Explorer (Windows), or xdg-open (Linux)."""
    path.mkdir(parents=True, exist_ok=True)
    system = platform.system().lower()
    if system == "windows":
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif system == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def pick_folder_dialog(initial_dir: Path) -> str | None:
    """Open a native folder picker dialog on macOS or Windows."""
    system = platform.system().lower()
    start = str(initial_dir if initial_dir.exists() else Path.home())

    if system == "darwin":
        escaped = start.replace('"', '\\"')
        script = f'POSIX path of (choose folder with prompt "پوشه ذخیره دانلودها را انتخاب کنید:" default location POSIX file "{escaped}")'
        res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip().rstrip("/")
        return None

    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        chosen = filedialog.askdirectory(initialdir=start, title="انتخاب پوشه ذخیره")
        root.destroy()
        return chosen or None
    except Exception:
        return None


def pick_cookies_dialog(initial_dir: Path | None = None) -> str | None:
    """Open a native file picker dialog for a Netscape cookies.txt file."""
    system = platform.system().lower()
    start = str(initial_dir if initial_dir and initial_dir.exists() else Path.home())

    if system == "darwin":
        escaped = start.replace('"', '\\"')
        script = f'POSIX path of (choose file with prompt "فایل cookies.txt را انتخاب کنید:" default location POSIX file "{escaped}")'
        res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
        return None

    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        chosen = filedialog.askopenfilename(
            initialdir=start,
            title="انتخاب فایل cookies.txt",
            filetypes=[("Cookie files", "*.txt"), ("All files", "*.*")],
        )
        root.destroy()
        return chosen or None
    except Exception:
        return None


def _clean_error(exc: Exception | str) -> str:
    """Strip ANSI color codes from yt-dlp error strings."""
    return ANSI_REGEX.sub("", str(exc)).strip()


def _jar_has_youtube_auth(jar: YoutubeDLCookieJar) -> bool:
    """Check whether `jar` holds active logged-in YouTube session cookies."""
    names = {c.name for c in jar.get_cookies_for_url("https://www.youtube.com")}
    has_sid = bool(names & {"SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID"})
    return bool("LOGIN_INFO" in names and has_sid)


def _jar_to_netscape(jar: YoutubeDLCookieJar) -> str:
    """Serialize a CookieJar to Netscape format in memory so disk files are never modified."""
    buf = io.StringIO()
    jar.save(buf, ignore_discard=True, ignore_expires=True)
    return buf.getvalue()


def prepare_cookie_payload(cookie_source: str | None) -> CookieDiagnosis:
    """Load cookies into memory from Firefox Extension live sync, browser DB, or cookies.txt."""
    src = (cookie_source or "extension").strip()
    if src == "none":
        return CookieDiagnosis(
            status="none",
            resolved_source="none",
            message="بدون کوکی",
            netscape_text=None,
        )

    if src == "extension":
        synced_txt, has_login, count = GLOBAL_BRIDGE.get_synced_cookies()
        if GLOBAL_BRIDGE.is_connected():
            if has_login and synced_txt:
                return CookieDiagnosis(
                    status="authenticated",
                    resolved_source="extension",
                    message="✅ کوکی اکانت یوتیوب به‌صورت زنده از اکستنشن فایرفاکس دریافت شد",
                    netscape_text=synced_txt,
                )
            return CookieDiagnosis(
                status="unauthenticated",
                resolved_source="extension",
                message=(
                    f"⚠️ اکستنشن فایرفاکس متصل است ({count} کوکی)، اما در فایرفاکس وارد اکانت یوتیوب نشده‌اید."
                ),
                netscape_text=synced_txt or None,
            )
        return CookieDiagnosis(
            status="unauthenticated",
            resolved_source="extension",
            message="⚠️ اکستنشن فایرفاکس هنوز متصل نشده است — اکستنشن را از about:debugging در فایرفاکس لود کنید.",
            netscape_text=None,
        )

    helper_ydl = yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True})

    if src == "auto":
        synced_txt, has_login, _ = GLOBAL_BRIDGE.get_synced_cookies()
        if has_login and synced_txt:
            return CookieDiagnosis(
                status="authenticated",
                resolved_source="extension",
                message="✅ متصل به اکانت یوتیوب از طریق اکستنشن فایرفاکس",
                netscape_text=synced_txt,
            )
        auto_browsers = (
            ("firefox", "safari")
            if platform.system().lower() == "darwin"
            else ("firefox", "edge", "chromium")
        )
        for b_name in auto_browsers:
            try:
                jar = load_cookies(None, (b_name,), helper_ydl)
                if _jar_has_youtube_auth(jar):
                    return CookieDiagnosis(
                        status="authenticated",
                        resolved_source=b_name,
                        message=f"✅ متصل به اکانت یوتیوب از طریق {b_name.capitalize()}",
                        netscape_text=_jar_to_netscape(jar),
                    )
            except Exception:
                continue
        return CookieDiagnosis(
            status="unauthenticated",
            resolved_source="none",
            message="⚠️ اکانت لاگین‌شده یوتیوب پیدا نشد — اکستنشن فایرفاکس را فعال کنید یا فایل cookies.txt بدهید.",
            netscape_text=None,
        )

    if src in KNOWN_BROWSERS:
        try:
            jar = load_cookies(None, (src,), helper_ydl)
        except Exception as exc:
            cause = _clean_error(exc.__context__ or exc)
            return CookieDiagnosis(
                status="error",
                resolved_source=src,
                message=f"❌ امکان خواندن کوکی از {src.capitalize()} وجود ندارد ({cause}).",
                netscape_text=None,
            )

        serialized = _jar_to_netscape(jar)
        if _jar_has_youtube_auth(jar):
            return CookieDiagnosis(
                status="authenticated",
                resolved_source=src,
                message=f"✅ اکانت یوتیوب در {src.capitalize()} شناسایی شد",
                netscape_text=serialized,
            )
        return CookieDiagnosis(
            status="unauthenticated",
            resolved_source=src,
            message=f"⚠️ در مرورگر {src.capitalize()} وارد اکانت یوتیوب نشده‌اید.",
            netscape_text=serialized,
        )

    cookie_path = Path(src).expanduser()
    if not cookie_path.is_file():
        return CookieDiagnosis(
            status="error",
            resolved_source="file",
            message="❌ فایل cookies.txt انتخاب‌شده پیدا نشد.",
            netscape_text=None,
        )

    try:
        raw_text = cookie_path.read_text(encoding="utf-8", errors="ignore")
        jar = load_cookies(io.StringIO(raw_text), None, helper_ydl)
        serialized = _jar_to_netscape(jar)
    except Exception as exc:
        return CookieDiagnosis(
            status="error",
            resolved_source="file",
            message=f"❌ فرمت فایل cookies.txt معتبر نیست ({_clean_error(exc)}).",
            netscape_text=None,
        )

    if _jar_has_youtube_auth(jar):
        return CookieDiagnosis(
            status="authenticated",
            resolved_source="file",
            message=f"✅ اکانت یوتیوب در فایل {cookie_path.name} شناسایی شد",
            netscape_text=serialized,
        )
    return CookieDiagnosis(
        status="unauthenticated",
        resolved_source="file",
        message=f"⚠️ فایل {cookie_path.name} فاقد کوکی لاگین یوتیوب (LOGIN_INFO) است.",
        netscape_text=serialized,
    )


def _is_signin_bot_error(err_msg: str) -> bool:
    lowered = err_msg.lower()
    return "sign in to confirm" in lowered or "not a bot" in lowered


def _explain_signin_error(diag: CookieDiagnosis, used_bridge: bool) -> str:
    bridge_hint = (
        "با وجود عبور از فایرفاکس، یوتیوب روی IP فعلی VPN فایرفاکس درخواست ورود به اکانت کرده است. "
        "کافی است داخل فایرفاکس وارد سایت youtube.com شوید تا اکستنشن کوکی لاگین شما را خودکار همگام کند."
        if used_bridge
        else "یوتیوب روی IP فعلی درخواست احراز هویت کرده است. اکستنشن فایرفاکس را متصل کنید یا کوکی اکانت یوتیوب بدهید."
    )
    if diag.status in {"unauthenticated", "error"}:
        return f"{diag.message}\n{bridge_hint}"
    return bridge_hint


def _apply_network_opts(
    ydl_opts: dict[str, Any],
    cookie_source: str | None = None,
    proxy_url: str | None = None,
    netscape_cookie_text: str | None = None,
    use_firefox_vpn: bool = False,
) -> None:
    """Configure JS challenge solver, chunked/native HLS transport, cookies, and proxy."""
    ydl_opts["no_color"] = True
    ydl_opts["js_runtimes"] = resolve_js_runtimes()
    ydl_opts["remote_components"] = ["ejs:github"]
    # Ensure HLS and progressive/DASH downloads go through yt-dlp's Python RequestHandler (Firefox Bridge!)
    ydl_opts["hls_prefer_native"] = True
    ydl_opts["http_chunk_size"] = 2 * 1024 * 1024
    ydl_opts["socket_timeout"] = 55
    ydl_opts["retries"] = 5
    ydl_opts["fragment_retries"] = 5
    ydl_opts["extractor_retries"] = 3
    ydl_opts["file_access_retries"] = 3

    if not use_firefox_vpn and proxy_url and proxy_url.strip():
        ydl_opts["proxy"] = proxy_url.strip()

    if netscape_cookie_text:
        ydl_opts["cookiefile"] = io.StringIO(netscape_cookie_text)
        return

    if not cookie_source or cookie_source.strip() == "none":
        return

    diag = prepare_cookie_payload(cookie_source)
    if diag.netscape_text:
        ydl_opts["cookiefile"] = io.StringIO(diag.netscape_text)


def parse_youtube_url(text: str) -> ParsedYouTubeURL | None:
    """Extract and classify the first YouTube URL found in `text`."""
    match = URL_REGEX.search(text or "")
    if not match:
        return None
    raw_url = match.group(0).rstrip(".,);]")
    parsed = urlparse(raw_url)
    host = parsed.netloc.lower().removeprefix("www.")

    if host not in {"youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}:
        return None

    qs = parse_qs(parsed.query)
    list_id = qs.get("list", [None])[0]
    video_id = qs.get("v", [None])[0]

    if host == "youtu.be":
        path_id = parsed.path.strip("/").split("/")[0]
        if path_id:
            video_id = path_id
    elif parsed.path.startswith("/shorts/") or parsed.path.startswith("/live/"):
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2:
            video_id = parts[1]

    clean_video_url = f"https://www.youtube.com/watch?v={video_id}" if video_id else None
    clean_playlist_url = (
        f"https://www.youtube.com/playlist?list={list_id}" if list_id else None
    )

    if parsed.path == "/playlist" and clean_playlist_url:
        return ParsedYouTubeURL("playlist", raw_url, None, clean_playlist_url)
    if clean_video_url and clean_playlist_url:
        return ParsedYouTubeURL("video_in_playlist", raw_url, clean_video_url, clean_playlist_url)
    if clean_video_url:
        return ParsedYouTubeURL("video", raw_url, clean_video_url, None)
    if clean_playlist_url:
        return ParsedYouTubeURL("playlist", raw_url, None, clean_playlist_url)
    return None


def _estimate_format_size(fmt: dict[str, Any], duration: int | float | None) -> int | None:
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    if size and int(size) > 0:
        return int(size)
    bitrate_kbps = fmt.get("tbr") or fmt.get("vbr") or fmt.get("abr")
    if bitrate_kbps and duration and float(duration) > 0:
        return int((float(bitrate_kbps) * 1000.0 / 8.0) * float(duration))
    return None


def _resolve_format_resolution(fmt: dict[str, Any]) -> int | None:
    note = str(fmt.get("format_note") or "")
    m = QUALITY_LABEL_RE.search(note)
    if m:
        return int(m.group(1))
    width = fmt.get("width")
    height = fmt.get("height")
    if width and height:
        res = min(int(width), int(height))
        return res if res >= 144 else None
    if height and int(height) >= 144:
        return int(height)
    return None


def extract_qualities_from_info(info: dict[str, Any]) -> list[QualityOption]:
    """Extract ONLY the actually available qualities and estimated download sizes for a video."""
    formats = info.get("formats") or []
    duration = info.get("duration")

    best_m4a_audio = 0
    best_any_audio = 0
    has_any_audio = False

    for fmt in formats:
        if fmt.get("has_drm") or fmt.get("ext") == "mhtml":
            continue
        if str(fmt.get("format_id") or "").startswith("sb"):
            continue
        vcodec = fmt.get("vcodec")
        acodec = fmt.get("acodec")
        if acodec not in (None, "none"):
            has_any_audio = True
        if vcodec in (None, "none") and acodec not in (None, "none"):
            est = _estimate_format_size(fmt, duration) or 0
            if est > best_any_audio:
                best_any_audio = est
            if fmt.get("ext") == "m4a" and est > best_m4a_audio:
                best_m4a_audio = est

    chosen_audio_size = best_m4a_audio or best_any_audio

    mp4_by_res: dict[int, int] = {}
    any_by_res: dict[int, int] = {}
    present_resolutions: set[int] = set()

    for fmt in formats:
        if fmt.get("has_drm") or fmt.get("ext") == "mhtml":
            continue
        if str(fmt.get("format_id") or "").startswith("sb"):
            continue
        vcodec = fmt.get("vcodec")
        if vcodec in (None, "none", "images"):
            continue
        res = _resolve_format_resolution(fmt)
        if not res:
            continue

        present_resolutions.add(res)
        est_video = _estimate_format_size(fmt, duration) or 0
        has_muxed_audio = fmt.get("acodec") not in (None, "none")
        total_est = (
            est_video
            if has_muxed_audio
            else (est_video + chosen_audio_size if est_video > 0 else 0)
        )

        if res not in any_by_res or total_est > any_by_res[res]:
            any_by_res[res] = total_est
        if fmt.get("ext") == "mp4":
            if res not in mp4_by_res or total_est > mp4_by_res[res]:
                mp4_by_res[res] = total_est

    options: list[QualityOption] = []
    for res in sorted(present_resolutions, reverse=True):
        size = mp4_by_res.get(res) or any_by_res.get(res) or None
        options.append(
            QualityOption(
                key=str(res),
                label=f"{res}p",
                height=res,
                size_bytes=size,
                size_text=format_bytes(size),
            )
        )

    if has_any_audio:
        audio_size = chosen_audio_size or None
        options.append(
            QualityOption(
                key="audio",
                label="فقط صدا (MP3)",
                height=None,
                size_bytes=audio_size,
                size_text=format_bytes(audio_size),
            )
        )

    return options


def _build_probe_ydl(
    proxy_url: str | None,
    netscape_cookie_text: str | None,
    use_firefox_vpn: bool,
) -> yt_dlp.YoutubeDL:
    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
    }
    _apply_network_opts(
        ydl_opts,
        proxy_url=proxy_url,
        netscape_cookie_text=netscape_cookie_text,
        use_firefox_vpn=use_firefox_vpn,
    )
    return yt_dlp.YoutubeDL(ydl_opts)


def _inspect_single_video_raw(
    target_url: str,
    proxy_url: str | None = None,
    netscape_cookie_text: str | None = None,
    use_firefox_vpn: bool = False,
    ydl: yt_dlp.YoutubeDL | None = None,
) -> dict[str, Any]:
    with firefox_bridge_context(enabled=use_firefox_vpn):
        if ydl is not None:
            return ydl.extract_info(target_url, download=False)
        ydl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "skip_download": True,
        }
        _apply_network_opts(
            ydl_opts,
            proxy_url=proxy_url,
            netscape_cookie_text=netscape_cookie_text,
            use_firefox_vpn=use_firefox_vpn,
        )
        with yt_dlp.YoutubeDL(ydl_opts) as tmp_ydl:
            return tmp_ydl.extract_info(target_url, download=False)


def inspect_youtube_url(
    url_text: str,
    mode: str = "auto",
    cookie_source: str | None = "extension",
    proxy_url: str | None = None,
    detail_level: str = "full",
    use_firefox_vpn: bool = True,
    on_progress: Callable[[int, int, str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Inspect a YouTube video or playlist URL in 'fast' or 'full' detail level."""
    parsed = parse_youtube_url(url_text)
    if not parsed:
        raise ValueError("لینک واردشده معتبر نیست. لطفاً یک لینک یوتیوب وارد کنید.")

    if parsed.kind == "video_in_playlist" and mode == "auto":
        return {
            "type": "choice",
            "video_url": parsed.video_url,
            "playlist_url": parsed.playlist_url,
        }

    if use_firefox_vpn and not GLOBAL_BRIDGE.is_connected():
        raise RuntimeError(
            "حالت «استفاده از اینترنت و VPN فایرفاکس» فعال است اما اکستنشن فایرفاکس هنوز متصل نیست.\n"
            "لطفاً فایرفاکس را باز کنید و اکستنشن را از صفحه about:debugging بارگذاری نمایید (یا تیک VPN فایرفاکس را بردارید)."
        )

    diag = prepare_cookie_payload(cookie_source)
    cookie_text = diag.netscape_text

    if mode == "playlist" or (parsed.kind == "playlist" and mode == "auto"):
        target_url = parsed.playlist_url or parsed.original_url
        if on_progress:
            on_progress(0, 0, "در حال دریافت لیست ویدیوهای پلی‌لیست...")

        flat_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": "in_playlist",
            "skip_download": True,
        }
        _apply_network_opts(
            flat_opts,
            proxy_url=proxy_url,
            netscape_cookie_text=cookie_text,
            use_firefox_vpn=use_firefox_vpn,
        )
        try:
            with firefox_bridge_context(enabled=use_firefox_vpn):
                with yt_dlp.YoutubeDL(flat_opts) as ydl:
                    info = ydl.extract_info(target_url, download=False)
        except Exception as exc:
            err_str = _clean_error(exc)
            if _is_signin_bot_error(err_str):
                raise RuntimeError(_explain_signin_error(diag, use_firefox_vpn)) from exc
            raise

        raw_entries: list[dict[str, Any]] = []
        for idx, entry in enumerate(info.get("entries") or [], start=1):
            if not entry:
                continue
            vid_id = entry.get("id")
            entry_url = entry.get("url") or (
                f"https://www.youtube.com/watch?v={vid_id}" if vid_id else None
            )
            if not entry_url:
                continue
            if not entry_url.startswith("http"):
                entry_url = f"https://www.youtube.com/watch?v={entry_url}"
            raw_entries.append(
                {
                    "index": idx,
                    "title": entry.get("title") or f"Video {idx}",
                    "url": entry_url,
                    "duration": entry.get("duration"),
                }
            )

        if not raw_entries:
            raise ValueError("هیچ ویدیویی در این پلی‌لیست پیدا نشد.")

        if detail_level == "fast":
            if on_progress:
                on_progress(0, 1, "در حال بررسی سریع دسترسی یوتیوب...")
            auth_warning = ""
            try:
                _inspect_single_video_raw(
                    raw_entries[0]["url"],
                    proxy_url=proxy_url,
                    netscape_cookie_text=cookie_text,
                    use_firefox_vpn=use_firefox_vpn,
                )
            except Exception as exc:
                err_str = _clean_error(exc)
                if _is_signin_bot_error(err_str):
                    if len(raw_entries) > 1:
                        try:
                            _inspect_single_video_raw(
                                raw_entries[1]["url"],
                                proxy_url=proxy_url,
                                netscape_cookie_text=cookie_text,
                                use_firefox_vpn=use_firefox_vpn,
                            )
                        except Exception as exc2:
                            if _is_signin_bot_error(_clean_error(exc2)):
                                raise RuntimeError(
                                    _explain_signin_error(diag, use_firefox_vpn)
                                ) from exc2
                    else:
                        raise RuntimeError(_explain_signin_error(diag, use_firefox_vpn)) from exc
                elif diag.status != "authenticated":
                    auth_warning = diag.message

            fast_entries = [
                {
                    "index": item["index"],
                    "title": item["title"],
                    "url": item["url"],
                    "duration_text": format_duration(item.get("duration")),
                    "heights": [],
                    "has_audio": True,
                    "sizes": {},
                    "error": "",
                    "unavailable": False,
                }
                for item in raw_entries
            ]
            fast_qualities = [
                {
                    "key": q,
                    "label": "فقط صدا (MP3)" if q == "audio" else f"{q}p",
                    "height": None if q == "audio" else int(q),
                    "size_text": "",
                }
                for q in FAST_BATCH_QUALITIES
            ]
            if on_progress:
                on_progress(len(fast_entries), len(fast_entries), "بررسی سریع کامل شد.")
            return {
                "type": "playlist",
                "detail_level": "fast",
                "title": info.get("title") or "YouTube Playlist",
                "url": info.get("webpage_url") or target_url,
                "count": len(fast_entries),
                "entries": fast_entries,
                "qualities": fast_qualities,
                "warning": auth_warning,
                "cookie_status": asdict(diag),
            }

        total = len(raw_entries)
        if on_progress:
            on_progress(0, total, f"در حال بررسی کیفیت و حجم ویدیوها (0 از {total})...")

        enriched_by_index: dict[int, dict[str, Any]] = {}
        progress_lock = threading.Lock()
        completed_count = 0
        thread_local = threading.local()

        def get_worker_ydl() -> yt_dlp.YoutubeDL:
            ydl_inst = getattr(thread_local, "ydl", None)
            if ydl_inst is None:
                ydl_inst = _build_probe_ydl(proxy_url, cookie_text, use_firefox_vpn)
                thread_local.ydl = ydl_inst
            return ydl_inst

        def probe_one(item: dict[str, Any], ydl_inst: yt_dlp.YoutubeDL | None = None) -> dict[str, Any]:
            nonlocal completed_count
            if cancel_event and cancel_event.is_set():
                raise DownloadCancelled()
            idx = item["index"]
            try:
                active_ydl = ydl_inst or get_worker_ydl()
                v_info = _inspect_single_video_raw(
                    item["url"],
                    proxy_url=proxy_url,
                    netscape_cookie_text=cookie_text,
                    use_firefox_vpn=use_firefox_vpn,
                    ydl=active_ydl,
                )
                q_opts = extract_qualities_from_info(v_info)
                sizes: dict[str, int] = {}
                heights: list[int] = []
                has_audio = False
                for q in q_opts:
                    if q.size_bytes:
                        sizes[q.key] = q.size_bytes
                    if q.height:
                        heights.append(q.height)
                    elif q.key == "audio":
                        has_audio = True
                dur = v_info.get("duration") or item.get("duration")
                result_entry = {
                    "index": idx,
                    "title": v_info.get("title") or item["title"],
                    "url": item["url"],
                    "duration_text": format_duration(dur),
                    "heights": sorted(heights, reverse=True),
                    "has_audio": has_audio,
                    "sizes": sizes,
                    "error": "",
                    "unavailable": False,
                }
            except DownloadCancelled:
                raise
            except Exception as exc:
                err_txt = _clean_error(exc)
                low = err_txt.lower()
                hard_unavail = any(
                    phrase in low
                    for phrase in ("private video", "video unavailable", "has been removed", "deleted video")
                )
                result_entry = {
                    "index": idx,
                    "title": item["title"],
                    "url": item["url"],
                    "duration_text": format_duration(item.get("duration")),
                    "heights": [],
                    "has_audio": False,
                    "sizes": {},
                    "error": err_txt,
                    "unavailable": hard_unavail,
                }

            with progress_lock:
                completed_count += 1
                if on_progress:
                    on_progress(
                        completed_count,
                        total,
                        f"در حال بررسی کیفیت و حجم ویدیوها ({completed_count} از {total})...",
                    )
            return result_entry

        primary_ydl = _build_probe_ydl(proxy_url, cookie_text, use_firefox_vpn)
        first_res = probe_one(raw_entries[0], ydl_inst=primary_ydl)
        enriched_by_index[first_res["index"]] = first_res

        remaining_entries = raw_entries[1:]
        if first_res["error"] and _is_signin_bot_error(first_res["error"]):
            if not remaining_entries:
                raise RuntimeError(_explain_signin_error(diag, use_firefox_vpn))
            second_res = probe_one(remaining_entries[0], ydl_inst=primary_ydl)
            enriched_by_index[second_res["index"]] = second_res
            remaining_entries = remaining_entries[1:]
            if second_res["error"] and _is_signin_bot_error(second_res["error"]):
                raise RuntimeError(_explain_signin_error(diag, use_firefox_vpn))

        if remaining_entries:
            max_workers = min(2, len(remaining_entries))
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = [pool.submit(probe_one, item) for item in remaining_entries]
                for fut in concurrent.futures.as_completed(futures):
                    if cancel_event and cancel_event.is_set():
                        raise DownloadCancelled()
                    entry_data = fut.result()
                    enriched_by_index[entry_data["index"]] = entry_data

        ordered_entries = [enriched_by_index[i["index"]] for i in raw_entries]

        union_heights: set[int] = set()
        any_audio = False
        error_entries = [e for e in ordered_entries if e["error"]]
        signin_errors = [e for e in error_entries if _is_signin_bot_error(e["error"])]

        for e in ordered_entries:
            union_heights.update(e["heights"])
            if e["has_audio"]:
                any_audio = True

        if signin_errors and len(signin_errors) >= max(1, len(ordered_entries) // 2):
            raise RuntimeError(_explain_signin_error(diag, use_firefox_vpn))

        if not union_heights and not any_audio:
            if error_entries:
                raise RuntimeError(error_entries[0]["error"])
            raise ValueError("هیچ کیفیت قابل دانلودی برای ویدیوهای این پلی‌لیست پیدا نشد.")

        warning_banner = ""
        if error_entries:
            sample_err = error_entries[0]["error"]
            if signin_errors:
                warning_banner = (
                    f"⚠️ بررسی {len(signin_errors)} ویدیو به دلیل درخواست ورود یوتیوب ناتمام ماند. "
                    f"{_explain_signin_error(diag, use_firefox_vpn)}"
                )
            else:
                warning_banner = f"⚠️ {len(error_entries)} ویدیو غیرقابل دسترس یا دارای خطا بود: {sample_err[:160]}"

        playlist_qualities: list[dict[str, Any]] = [
            {"key": str(h), "label": f"{h}p", "height": h, "size_text": ""}
            for h in sorted(union_heights, reverse=True)
        ]
        if any_audio:
            playlist_qualities.append(
                {"key": "audio", "label": "فقط صدا (MP3)", "height": None, "size_text": ""}
            )

        return {
            "type": "playlist",
            "detail_level": "full",
            "title": info.get("title") or "YouTube Playlist",
            "url": info.get("webpage_url") or target_url,
            "count": len(ordered_entries),
            "entries": ordered_entries,
            "qualities": playlist_qualities,
            "warning": warning_banner,
            "cookie_status": asdict(diag),
        }

    target_url = parsed.video_url or parsed.original_url
    if on_progress:
        on_progress(0, 1, "در حال دریافت کیفیت‌ها و حجم ویدیو...")
    try:
        info = _inspect_single_video_raw(
            target_url,
            proxy_url=proxy_url,
            netscape_cookie_text=cookie_text,
            use_firefox_vpn=use_firefox_vpn,
        )
    except Exception as exc:
        err_str = _clean_error(exc)
        if _is_signin_bot_error(err_str):
            raise RuntimeError(_explain_signin_error(diag, use_firefox_vpn)) from exc
        raise

    quality_objs = extract_qualities_from_info(info)
    if not quality_objs:
        raise ValueError("هیچ فرمت قابل پخشی برای این ویدیو یافت نشد.")
    if on_progress:
        on_progress(1, 1, "بررسی کامل شد.")

    return {
        "type": "video",
        "title": info.get("title") or "YouTube Video",
        "url": info.get("webpage_url") or target_url,
        "thumbnail": info.get("thumbnail") or "",
        "uploader": info.get("uploader") or "",
        "duration_text": format_duration(info.get("duration")),
        "qualities": [asdict(q) for q in quality_objs],
        "cookie_status": asdict(diag),
    }


@dataclass
class InspectState:
    """Snapshot of an ongoing or finished URL/playlist inspection."""

    status: str = "idle"
    checked: int = 0
    total: int = 0
    percent: float = 0.0
    message: str = ""
    error: str = ""
    result: dict[str, Any] | None = None


class InspectManager:
    """Runs URL/playlist inspection in background with real-time progress reporting."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._job_id = 0
        self._state = InspectState()

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            return asdict(self._state)

    def start(
        self,
        url_text: str,
        mode: str = "auto",
        cookie_source: str | None = "extension",
        proxy_url: str | None = None,
        detail_level: str = "full",
        use_firefox_vpn: bool = True,
    ) -> None:
        with self._lock:
            self._cancel_event.set()
            self._cancel_event = threading.Event()
            cancel_ev = self._cancel_event
            self._job_id += 1
            job_id = self._job_id
            self._state = InspectState(
                status="running",
                checked=0,
                total=0,
                percent=0.0,
                message="در حال بررسی لینک...",
            )

        def on_progress(checked: int, total: int, msg: str) -> None:
            with self._lock:
                if self._job_id != job_id:
                    return
                pct = round((checked / total) * 100.0, 1) if total > 0 else 0.0
                self._state.checked = checked
                self._state.total = total
                self._state.percent = pct
                self._state.message = msg

        def runner() -> None:
            try:
                res = inspect_youtube_url(
                    url_text=url_text,
                    mode=mode,
                    cookie_source=cookie_source,
                    proxy_url=proxy_url,
                    detail_level=detail_level,
                    use_firefox_vpn=use_firefox_vpn,
                    on_progress=on_progress,
                    cancel_event=cancel_ev,
                )
                with self._lock:
                    if self._job_id != job_id:
                        return
                    self._state.status = "done"
                    self._state.percent = 100.0
                    self._state.result = res
            except DownloadCancelled:
                return
            except Exception as exc:
                with self._lock:
                    if self._job_id != job_id:
                        return
                    self._state.status = "error"
                    self._state.error = _clean_error(exc)

        threading.Thread(target=runner, daemon=True).start()


@dataclass
class ItemDownloadState:
    """Individual progress and byte stats for a single video inside a download job."""

    index: int
    title: str
    url: str
    status: str = "pending"
    phase: str = "در صف انتظار"
    percent: float = 0.0
    downloaded_bytes: int = 0
    total_bytes: int = 0
    downloaded_text: str = ""
    total_text: str = ""
    speed_text: str = ""
    eta_text: str = ""
    filename: str = ""
    error: str = ""


@dataclass
class DownloadState:
    """Thread-safe snapshot containing BOTH overall batch progress and per-item progress."""

    status: str = "idle"
    phase: str = ""
    current_index: int = 0
    total_items: int = 0
    completed_count: int = 0
    overall_percent: float = 0.0
    overall_downloaded_bytes: int = 0
    overall_total_bytes: int = 0
    overall_downloaded_text: str = ""
    overall_total_text: str = ""
    speed_text: str = ""
    output_dir: str = ""
    used_firefox_vpn: bool = True
    items: list[ItemDownloadState] = field(default_factory=list)
    completed_files: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class DownloadManager:
    """Manages background single-video and sequential playlist downloads with pause/resume."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._pause_event = threading.Event()
        self._wake_event = threading.Event()
        self._worker: threading.Thread | None = None
        self._state = DownloadState(output_dir=str(default_download_dir()))

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            return asdict(self._state)

    def is_running(self) -> bool:
        with self._lock:
            return self._state.status in {"running", "paused"}

    def pause(self) -> bool:
        """Pause the active download while preserving partial `.part` files for byte-exact resume."""
        with self._lock:
            if self._state.status != "running":
                return False
            self._pause_event.set()
            self._wake_event.clear()
            self._state.status = "paused"
            self._state.phase = "⏸ دانلود موقتاً متوقف شد (برای ادامه از همین نقطه، «ادامه دانلود» را بزنید)"
            self._state.speed_text = ""
            for it in self._state.items:
                if it.status in {"downloading", "merging"}:
                    it.status = "paused"
                    it.phase = "⏸ مکث شده"
                    it.speed_text = ""
                    it.eta_text = ""
        GLOBAL_BRIDGE.abort_all_active()
        return True

    def resume(self) -> bool:
        """Resume a paused download from where `.part` files left off."""
        with self._lock:
            if self._state.status != "paused":
                return False
            self._pause_event.clear()
            self._state.status = "running"
            self._state.phase = "▶ در حال ادامه دانلود از محل توقف..."
            for it in self._state.items:
                if it.status == "paused":
                    it.status = "downloading"
                    it.phase = "▶ در حال ادامه..."
        self._wake_event.set()
        return True

    def cancel(self) -> bool:
        with self._lock:
            if self._state.status not in {"running", "paused"}:
                return False
            self._cancel_event.set()
            self._pause_event.clear()
            self._state.phase = "در حال توقف..."
        self._wake_event.set()
        GLOBAL_BRIDGE.abort_all_active()
        return True

    def _recompute_overall_locked(self) -> None:
        items = self._state.items
        if not items:
            self._state.overall_percent = 0.0
            return

        total_dl = sum(it.downloaded_bytes for it in items)
        all_have_totals = all(it.total_bytes > 0 for it in items)
        known_total = sum(max(it.total_bytes, it.downloaded_bytes) for it in items)
        done_count = sum(1 for it in items if it.status == "completed")

        self._state.completed_count = done_count
        self._state.overall_downloaded_bytes = total_dl
        self._state.overall_downloaded_text = format_bytes(total_dl) or "0 B"

        if all_have_totals and known_total > 0:
            self._state.overall_total_bytes = known_total
            self._state.overall_total_text = format_bytes(known_total)
            pct = (total_dl / known_total) * 100.0
        else:
            self._state.overall_total_bytes = known_total if known_total > 0 else 0
            self._state.overall_total_text = (
                f"~{format_bytes(known_total)}" if known_total > 0 else ""
            )
            pct = sum(
                100.0 if it.status == "completed" else it.percent for it in items
            ) / len(items)

        if self._state.status == "completed" and done_count == len(items):
            pct = 100.0
        self._state.overall_percent = round(min(100.0, max(0.0, pct)), 1)

    def start_job(
        self,
        items: list[dict[str, Any]],
        quality_key: str,
        output_dir: str,
        playlist_title: str | None = None,
        cookie_source: str | None = "extension",
        proxy_url: str | None = None,
        custom_name: str | None = None,
        use_firefox_vpn: bool = True,
    ) -> None:
        if self.is_running():
            raise RuntimeError("یک دانلود دیگر در حال اجراست. ابتدا آن را متوقف کنید یا صبر کنید.")
        if not items:
            raise ValueError("هیچ ویدیویی برای دانلود انتخاب نشده است.")
        if use_firefox_vpn and not GLOBAL_BRIDGE.is_connected():
            raise RuntimeError(
                "حالت VPN فایرفاکس فعال است اما اکستنشن فایرفاکس متصل نیست. فایرفاکس را باز کنید و اکستنشن را فعال نمایید."
            )

        cleaned_custom = sanitize_filename(custom_name) if custom_name and custom_name.strip() else None
        target_dir = Path(output_dir).expanduser()
        if playlist_title:
            folder_name = cleaned_custom or sanitize_filename(playlist_title)
            target_dir = target_dir / folder_name
        target_dir.mkdir(parents=True, exist_ok=True)

        item_states: list[ItemDownloadState] = []
        for pos, raw in enumerate(items, start=1):
            exp_bytes = int(raw.get("expected_bytes") or 0)
            idx_val = int(raw.get("index", pos))
            item_title = (
                f"{idx_val:02d} - {cleaned_custom}"
                if cleaned_custom and playlist_title
                else str(raw.get("title") or f"Video {pos}")
            )
            item_states.append(
                ItemDownloadState(
                    index=idx_val,
                    title=item_title,
                    url=str(raw["url"]),
                    total_bytes=exp_bytes,
                    total_text=format_bytes(exp_bytes) if exp_bytes > 0 else "",
                )
            )

        self._cancel_event.clear()
        self._pause_event.clear()
        self._wake_event.clear()
        with self._lock:
            self._state = DownloadState(
                status="running",
                phase="آماده‌سازی دانلود...",
                current_index=0,
                total_items=len(item_states),
                output_dir=str(target_dir),
                used_firefox_vpn=use_firefox_vpn,
                items=item_states,
            )
            self._recompute_overall_locked()

        self._worker = threading.Thread(
            target=self._run_worker,
            args=(
                quality_key,
                target_dir,
                bool(playlist_title),
                cookie_source,
                proxy_url,
                cleaned_custom,
                use_firefox_vpn,
            ),
            daemon=True,
        )
        self._worker.start()

    def _run_worker(
        self,
        quality_key: str,
        target_dir: Path,
        is_playlist: bool,
        cookie_source: str | None,
        proxy_url: str | None,
        custom_name: str | None,
        use_firefox_vpn: bool,
    ) -> None:
        ffmpeg_path = resolve_ffmpeg_path()
        diag = prepare_cookie_payload(cookie_source)
        cookie_text = diag.netscape_text

        with self._lock:
            total = len(self._state.items)

        try:
            for pos in range(total):
                if self._cancel_event.is_set():
                    break

                stream_downloaded: dict[str, int] = {}
                stream_totals: dict[str, int] = {}

                while True:
                    if self._cancel_event.is_set():
                        break

                    if self._pause_event.is_set():
                        with self._lock:
                            it = self._state.items[pos]
                            if it.status != "completed":
                                it.status = "paused"
                                it.phase = "⏸ مکث شده"
                                it.speed_text = ""
                                it.eta_text = ""
                            self._state.status = "paused"
                            self._state.speed_text = ""
                        while self._pause_event.is_set() and not self._cancel_event.is_set():
                            self._wake_event.wait(timeout=0.4)
                        if self._cancel_event.is_set():
                            break
                        diag = prepare_cookie_payload(cookie_source)
                        cookie_text = diag.netscape_text

                    with self._lock:
                        item = self._state.items[pos]
                        item.status = "downloading"
                        item.phase = (
                            "در حال اتصال از طریق فایرفاکس..."
                            if use_firefox_vpn
                            else "در حال اتصال..."
                        )
                        self._state.status = "running"
                        self._state.current_index = pos + 1
                        self._state.phase = f"در حال دانلود ({pos + 1} از {total}): {item.title}"
                        url = item.url
                        idx_num = item.index
                        title = item.title
                        expected_bytes = item.total_bytes

                    try:
                        saved_path = self._download_single(
                            pos=pos,
                            url=url,
                            quality_key=quality_key,
                            target_dir=target_dir,
                            ffmpeg_path=ffmpeg_path,
                            prefix=f"{int(idx_num):02d} - " if is_playlist else "",
                            initial_expected_bytes=expected_bytes,
                            netscape_cookie_text=cookie_text,
                            proxy_url=proxy_url,
                            custom_name=custom_name,
                            use_firefox_vpn=use_firefox_vpn,
                            stream_downloaded=stream_downloaded,
                            stream_totals=stream_totals,
                        )
                        final_size = (
                            saved_path.stat().st_size if saved_path.exists() else expected_bytes
                        )
                        with self._lock:
                            it = self._state.items[pos]
                            it.status = "completed"
                            it.phase = "تکمیل شد"
                            it.percent = 100.0
                            if final_size > 0:
                                it.downloaded_bytes = final_size
                                it.total_bytes = final_size
                                it.downloaded_text = format_bytes(final_size)
                                it.total_text = format_bytes(final_size)
                            it.speed_text = ""
                            it.eta_text = ""
                            it.filename = saved_path.name
                            self._state.completed_files.append(saved_path.name)
                            self._state.speed_text = ""
                            self._recompute_overall_locked()
                        break
                    except DownloadPaused:
                        continue
                    except DownloadCancelled:
                        with self._lock:
                            it = self._state.items[pos]
                            it.status = "cancelled"
                            it.phase = "متوقف شد"
                            it.speed_text = ""
                            it.eta_text = ""
                            self._state.speed_text = ""
                            self._recompute_overall_locked()
                        break
                    except Exception as exc:
                        # If pause was triggered mid-chunk, treat aborted transport as a clean pause!
                        if self._pause_event.is_set() and not self._cancel_event.is_set():
                            continue
                        if self._cancel_event.is_set():
                            with self._lock:
                                it = self._state.items[pos]
                                it.status = "cancelled"
                                it.phase = "متوقف شد"
                                it.speed_text = ""
                                it.eta_text = ""
                                self._state.speed_text = ""
                                self._recompute_overall_locked()
                            break
                        clean_err = _clean_error(exc)
                        if _is_signin_bot_error(clean_err):
                            clean_err = _explain_signin_error(diag, use_firefox_vpn)
                        with self._lock:
                            it = self._state.items[pos]
                            it.status = "error"
                            it.phase = "خطا در دانلود"
                            it.error = clean_err
                            it.speed_text = ""
                            it.eta_text = ""
                            self._state.errors.append(f"#{idx_num} {title}: {clean_err}")
                            self._state.speed_text = ""
                            self._recompute_overall_locked()
                        break

                if self._cancel_event.is_set():
                    break

            with self._lock:
                if self._cancel_event.is_set():
                    for rem in self._state.items:
                        if rem.status == "pending":
                            rem.status = "cancelled"
                            rem.phase = "لغو شد"
                    self._state.status = "cancelled"
                    self._state.phase = "دانلود توسط کاربر متوقف شد."
                elif len(self._state.errors) == total and not self._state.completed_files:
                    self._state.status = "error"
                    self._state.phase = "دانلود با خطا مواجه شد."
                else:
                    self._state.status = "completed"
                    self._state.phase = "تمام دانلودها به پایان رسید!"
                self._state.speed_text = ""
                self._recompute_overall_locked()
        except Exception as exc:
            with self._lock:
                self._state.status = "error"
                self._state.phase = f"خطای غیرمنتظره: {_clean_error(exc)}"
                self._state.speed_text = ""

    def _download_single(
        self,
        pos: int,
        url: str,
        quality_key: str,
        target_dir: Path,
        ffmpeg_path: str | None,
        prefix: str,
        initial_expected_bytes: int,
        netscape_cookie_text: str | None = None,
        proxy_url: str | None = None,
        custom_name: str | None = None,
        use_firefox_vpn: bool = True,
        stream_downloaded: dict[str, int] | None = None,
        stream_totals: dict[str, int] | None = None,
    ) -> Path:
        if custom_name:
            base_name = f"{prefix}{custom_name}" if prefix else custom_name
            outtmpl = str(target_dir / f"{base_name}.%(ext)s")
        elif prefix:
            outtmpl = str(target_dir / f"{prefix}%(title).90s.%(ext)s")
        elif quality_key == "audio":
            outtmpl = str(target_dir / "%(title).100s [Audio].%(ext)s")
        else:
            outtmpl = str(target_dir / f"%(title).100s [{quality_key}p].%(ext)s")

        if stream_downloaded is None:
            stream_downloaded = {}
        if stream_totals is None:
            stream_totals = {}

        def progress_hook(d: dict[str, Any]) -> None:
            if self._cancel_event.is_set():
                raise DownloadCancelled()
            if self._pause_event.is_set():
                raise DownloadPaused()
            status = d.get("status")
            s_key = str(d.get("filename") or d.get("tmpfilename") or "stream0")

            if status == "downloading":
                total_b = int(d.get("total_bytes") or d.get("total_bytes_estimate") or 0)
                dl_b = int(d.get("downloaded_bytes") or 0)
                stream_downloaded[s_key] = dl_b
                if total_b > 0:
                    stream_totals[s_key] = total_b

                cum_dl = sum(stream_downloaded.values())
                known_streams_total = sum(stream_totals.values())
                eff_total = max(initial_expected_bytes, known_streams_total, cum_dl)
                pct = (cum_dl / eff_total * 100.0) if eff_total > 0 else 0.0
                speed = d.get("speed")
                eta = d.get("eta")
                spd_txt = f"{format_bytes(speed)}/s" if speed else ""

                with self._lock:
                    it = self._state.items[pos]
                    it.status = "downloading"
                    it.phase = "در حال دانلود..."
                    it.percent = round(min(pct, 99.4), 1)
                    it.downloaded_bytes = cum_dl
                    if eff_total > 0:
                        it.total_bytes = eff_total
                        it.total_text = format_bytes(eff_total)
                    it.downloaded_text = format_bytes(cum_dl) or "0 B"
                    it.speed_text = spd_txt
                    it.eta_text = format_duration(eta) if eta else ""
                    self._state.speed_text = spd_txt
                    self._recompute_overall_locked()

            elif status == "finished":
                total_b = int(d.get("total_bytes") or d.get("downloaded_bytes") or 0)
                if total_b > 0:
                    stream_downloaded[s_key] = total_b
                    stream_totals[s_key] = max(stream_totals.get(s_key, 0), total_b)
                cum_dl = sum(stream_downloaded.values())
                eff_total = max(initial_expected_bytes, sum(stream_totals.values()), cum_dl)

                with self._lock:
                    it = self._state.items[pos]
                    it.status = "merging"
                    it.phase = "در حال ادغام صدا و تصویر با ffmpeg..."
                    it.downloaded_bytes = cum_dl
                    if eff_total > 0:
                        it.total_bytes = eff_total
                        it.total_text = format_bytes(eff_total)
                        it.percent = round(min((cum_dl / eff_total) * 100.0, 99.6), 1)
                    it.downloaded_text = format_bytes(cum_dl) or it.downloaded_text
                    it.speed_text = ""
                    it.eta_text = ""
                    self._state.speed_text = ""
                    self._recompute_overall_locked()

        ydl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "continuedl": True,
            "outtmpl": outtmpl,
            "progress_hooks": [progress_hook],
            "windowsfilenames": platform.system().lower() == "windows",
        }
        _apply_network_opts(
            ydl_opts,
            proxy_url=proxy_url,
            netscape_cookie_text=netscape_cookie_text,
            use_firefox_vpn=use_firefox_vpn,
        )
        if ffmpeg_path:
            ydl_opts["ffmpeg_location"] = ffmpeg_path

        if quality_key == "audio":
            ydl_opts["format"] = "ba*/b"
            if ffmpeg_path:
                ydl_opts["postprocessors"] = [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "192",
                    }
                ]
        else:
            height = int(quality_key)
            if ffmpeg_path:
                ydl_opts["format"] = (
                    f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]/"
                    f"bv*[height<={height}]+ba/"
                    f"b[height<={height}]/"
                    "bv*+ba/b"
                )
                ydl_opts["format_sort"] = [f"res:{height}", "ext:mp4:m4a"]
                ydl_opts["merge_output_format"] = "mp4"
            else:
                ydl_opts["format"] = f"b[height<={height}][ext=mp4]/b[height<={height}]/b"

        with firefox_bridge_context(enabled=use_firefox_vpn):
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                requested = info.get("requested_downloads") or []
                if requested and requested[0].get("filepath"):
                    return Path(requested[0]["filepath"])
                prepared = Path(ydl.prepare_filename(info))
                if quality_key == "audio" and ffmpeg_path:
                    return prepared.with_suffix(".mp3")
                return prepared
