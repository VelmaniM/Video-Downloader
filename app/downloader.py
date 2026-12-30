from __future__ import annotations

import asyncio
import gc
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

import yt_dlp
from yt_dlp.utils import DownloadError, download_range_func

from .config import (
    CONCURRENT_FRAGMENTS,
    COOKIES_DIR,
    DEFAULT_SPEED_PROFILE,
    DOWNLOAD_BUFFER_SIZE,
    DOWNLOADS_DIR,
    FFMPEG_PATH,
    FFPROBE_PATH,
    FORCE_IPV4,
    IS_CLOUD_MODE,
    JOBS_FILE,
    JS_RUNTIMES,
    MAX_AUTO_RESUMES,
    MAX_CONCURRENT_DOWNLOADS,
    MIN_FREE_DISK_BYTES,
    POT_SERVER_URL,
    PROXY_URL,
    SPEED_PROFILES,
    STALL_TIMEOUT_SECONDS,
    SUPPORTED_BROWSERS,
    TEMP_DIR,
    YTDLP_CACHE_DIR,
    format_bytes,
    format_duration,
    get_default_cookiefile,
    get_disk_status,
    parse_timestamp,
)


class DownloadCancelled(Exception):
    """Raised cleanly inside yt-dlp progress hook when a user cancels a job."""


class DownloadStalled(Exception):
    """Raised by the watchdog when zero bytes arrive for STALL_TIMEOUT_SECONDS."""


def _probe_media_details(file_path: Path) -> dict[str, Any]:
    """Read width, height, fps, duration, and codecs via ffprobe."""
    info: dict[str, Any] = {
        "duration": None,
        "width": None,
        "height": None,
        "fps": None,
        "has_video": False,
        "has_audio": False,
        "video_codec": None,
        "audio_codec": None,
    }
    if not FFPROBE_PATH or not file_path.is_file():
        return info
    try:
        proc = subprocess.run(
            [
                FFPROBE_PATH,
                "-v", "error",
                "-show_entries", "format=duration:stream=codec_type,codec_name,width,height,r_frame_rate,avg_frame_rate",
                "-of", "json",
                str(file_path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            return info
        probe = json.loads(proc.stdout or "{}")
    except Exception:
        return info

    dur_raw = (probe.get("format") or {}).get("duration")
    if dur_raw not in (None, "", "N/A"):
        try:
            info["duration"] = float(dur_raw)
        except ValueError:
            pass

    for s in probe.get("streams") or []:
        ctype = s.get("codec_type")
        if ctype == "video" and not info["has_video"]:
            info["has_video"] = True
            info["video_codec"] = (s.get("codec_name") or "").lower()
            info["width"] = int(s["width"]) if s.get("width") else None
            info["height"] = int(s["height"]) if s.get("height") else None
            rate = s.get("avg_frame_rate") or s.get("r_frame_rate") or ""
            if "/" in rate:
                try:
                    num, den = rate.split("/", 1)
                    if float(den) > 0:
                        fps_val = float(num) / float(den)
                        if 1 <= fps_val <= 240:
                            info["fps"] = fps_val
                except ValueError:
                    pass
        elif ctype == "audio" and not info["has_audio"]:
            info["has_audio"] = True
            info["audio_codec"] = (s.get("codec_name") or "").lower()
    return info


def _compute_4k_target(width: int, height: int) -> tuple[int, int]:
    """Compute even-dimension 4K target preserving exact aspect ratio (landscape & vertical)."""
    if width <= 0 or height <= 0:
        return 3840, 2160
    if width >= height:
        scale = min(3840 / width, 2160 / height)
        if scale <= 1.0:
            return (width // 2) * 2, (height // 2) * 2
        tw = int(round(width * scale / 2)) * 2
        th = int(round(height * scale / 2)) * 2
        return min(3840, max(2, tw)), min(2160, max(2, th))
    scale = min(2160 / width, 3840 / height)
    if scale <= 1.0:
        return (width // 2) * 2, (height // 2) * 2
    tw = int(round(width * scale / 2)) * 2
    th = int(round(height * scale / 2)) * 2
    return min(2160, max(2, tw)), min(3840, max(2, th))


def _enhance_to_4k60(
    src_path: Path,
    *,
    meta: dict[str, Any],
    on_progress: Any,
    cancel_event: threading.Event,
    force: bool = False,
) -> Path:
    """
    Enhance & upscale video to crisp 4K 60fps using Apple Silicon VideoToolbox hardware encoding.
    Returns src_path untouched if already 4K 60fps or if safe fallback is preferable.
    """
    if not FFMPEG_PATH or not meta.get("has_video"):
        return src_path

    w = meta.get("width") or 0
    h = meta.get("height") or 0
    fps = meta.get("fps") or 30.0
    duration = meta.get("duration") or 0.0

    already_4k = (w >= 3800 or h >= 3800)
    already_60 = fps >= 58.0
    if already_4k and already_60:
        return src_path

    # Avoid giant runaway re-encodes on multi-hour videos unless user explicitly picks Enhance
    if not force and duration > 30 * 60:
        return src_path

    tw, th = _compute_4k_target(w, h)
    est_bps = 18_000_000 if max(tw, th) >= 3800 else 10_000_000
    est_bytes = int((est_bps / 8) * max(duration, 10.0))
    free_bytes = get_disk_status()["free_bytes"]
    if free_bytes < est_bytes * 1.4 + MIN_FREE_DISK_BYTES:
        return src_path

    out_path = src_path.with_name(f"{src_path.stem}_4k60.mp4")
    filters: list[str] = []
    if tw != w or th != h:
        filters.append(f"scale={tw}:{th}:flags=lanczos")
    filters.append("unsharp=5:5:0.65:3:3:0.0")
    filters.append("eq=contrast=1.04:saturation=1.06:brightness=0.01")
    if not already_60:
        filters.append("fps=60")
    vf = ",".join(filters)

    audio_args = (
        ["-c:a", "copy"]
        if meta.get("audio_codec") in ("aac", "mp3", "alac")
        else ["-c:a", "aac", "-b:a", "192k"]
    )
    bitrate = "22M" if max(tw, th) >= 3800 else "12M"

    encoder_configs = [
        ["-c:v", "h264_videotoolbox", "-b:v", bitrate, "-pix_fmt", "yuv420p", "-profile:v", "high", "-allow_sw", "1"],
        ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p"],
    ]

    for enc_args in encoder_configs:
        if cancel_event.is_set():
            raise DownloadCancelled("Cancelled by user")
        if out_path.exists():
            try:
                out_path.unlink()
            except OSError:
                pass
        cmd = [
            FFMPEG_PATH,
            "-y",
            "-hide_banner",
            "-loglevel", "error",
            "-i", str(src_path),
            "-vf", vf,
            *enc_args,
            *audio_args,
            "-progress", "pipe:1",
            "-nostats",
            str(out_path),
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
            last_emit = 0.0
            assert proc.stdout is not None
            for line in proc.stdout:
                if cancel_event.is_set():
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    if out_path.exists():
                        out_path.unlink(missing_ok=True)
                    raise DownloadCancelled("Cancelled by user")
                line = line.strip()
                if line.startswith("out_time_us=") and duration > 0:
                    now = time.monotonic()
                    if now - last_emit >= 0.35:
                        last_emit = now
                        try:
                            sec = int(line.split("=", 1)[1]) / 1_000_000.0
                            pct = max(0.0, min(99.5, (sec / duration) * 100.0))
                            on_progress(pct, sec, duration)
                        except ValueError:
                            pass
            rc = proc.wait()
            if rc == 0 and out_path.is_file() and out_path.stat().st_size > 1024:
                enhanced_meta = _probe_media_details(out_path)
                if enhanced_meta.get("has_video") and (
                    not duration or not enhanced_meta.get("duration") or enhanced_meta["duration"] >= duration * 0.92
                ):
                    try:
                        src_path.unlink()
                    except OSError:
                        pass
                    return out_path
        except DownloadCancelled:
            raise
        except Exception:
            pass
        if out_path.exists():
            try:
                out_path.unlink()
            except OSError:
                pass

    return src_path


def _verify_media_file(
    file_path: Path,
    *,
    is_audio: bool,
    expected_duration: Optional[float] = None,
    is_trimmed: bool = False,
) -> dict[str, Any]:
    """Verify downloaded file is complete, valid, and not silently truncated."""
    size = file_path.stat().st_size if file_path.is_file() else 0
    if size <= 0:
        raise RuntimeError("Downloaded file is empty.")

    meta = _probe_media_details(file_path)
    meta["verified"] = False

    if not FFPROBE_PATH:
        meta["verified"] = size > 1024
        return meta

    if is_audio and not meta.get("has_audio"):
        raise RuntimeError("Audio file is missing a valid audio stream.")
    if not is_audio and not meta.get("has_video") and not meta.get("has_audio"):
        raise RuntimeError("Downloaded file contains no readable media streams.")

    actual_dur = meta.get("duration")
    if (
        not is_trimmed
        and expected_duration
        and expected_duration >= 20
        and actual_dur is not None
        and actual_dur > 0
    ):
        min_ok = min(expected_duration * 0.92, expected_duration - 10)
        if actual_dur < min_ok:
            raise RuntimeError(
                f"Download appears incomplete ({format_duration(actual_dur)} of {format_duration(expected_duration)}). "
                "Click Resume to finish."
            )

    meta["verified"] = True
    return meta


def _clean_zero_byte_fragments(job_tmp: Path) -> None:
    """Remove empty partial fragment files before auto-resuming so yt-dlp re-fetches them cleanly."""
    if not job_tmp.is_dir():
        return
    for p in list(job_tmp.iterdir()):
        try:
            if p.is_file() and ".part-Frag" in p.name and p.stat().st_size == 0:
                p.unlink()
        except OSError:
            pass


class _SleepInhibitor:
    """Keep macOS awake during active downloads so 5hr+ jobs never stop when idle."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = 0
        self._proc: Optional[subprocess.Popen[Any]] = None

    def acquire(self) -> None:
        if sys.platform != "darwin":
            return
        with self._lock:
            self._active += 1
            if self._proc is None or self._proc.poll() is not None:
                try:
                    self._proc = subprocess.Popen(
                        ["caffeinate", "-i", "-w", str(os.getpid())],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except OSError:
                    self._proc = None

    def release(self) -> None:
        if sys.platform != "darwin":
            return
        with self._lock:
            self._active = max(0, self._active - 1)
            if self._active == 0 and self._proc is not None:
                try:
                    self._proc.terminate()
                except OSError:
                    pass
                self._proc = None


_sleep_guard = _SleepInhibitor()


class _SilentLogger:
    """Suppress noisy yt-dlp stdout warnings while keeping actionable messages."""

    def __init__(self, warnings_sink: Optional[list[str]] = None, on_retry: Optional[Any] = None) -> None:
        self._warnings = warnings_sink
        self._on_retry = on_retry

    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        text = str(msg)
        if self._warnings is not None and len(self._warnings) < 20:
            self._warnings.append(text)
        if self._on_retry and ("retry" in text.lower() or "timed out" in text.lower() or "503" in text):
            self._on_retry("Network hiccup — auto-retrying segment…")

    def error(self, msg: str) -> None:
        text = str(msg)
        if self._warnings is not None and len(self._warnings) < 20:
            self._warnings.append(text)
        if self._on_retry and ("retry" in text.lower() or "timed out" in text.lower() or "503" in text):
            self._on_retry("Segment timeout — auto-retrying…")


def translate_error(raw: str) -> str:
    """Convert raw yt-dlp error strings into clean, actionable messages."""
    text = (raw or "").strip()
    low = text.lower()

    if "private video" in low or "video is private" in low:
        return "This video is private and cannot be downloaded."
    if "live event has ended" in low:
        return "This livestream has ended and is still being processed by the platform. Try again shortly."
    if "not a bot" in low or "sign in to confirm you're not a bot" in low or "sign in to confirm you\u2019re not a bot" in low:
        return "This video couldn't be accessed right now due to platform verification. Please try again later."
    if "only works when logged-in" in low or "sign in to confirm" in low or "login required" in low or "log in" in low or ("cookies" in low and "sign in" in low):
        return "This video requires sign-in on that platform and isn't publicly accessible."
    if "no video formats found" in low:
        return "No downloadable video formats were found for this link yet. Please try again in a moment."
    if "confirm your age" in low or "age-restricted" in low:
        return "This video is age-restricted and cannot be downloaded publicly."
    if "video unavailable" in low or "not available" in low or "has been removed" in low or "deleted" in low:
        return "This video is unavailable, removed, or region-locked."
    if "geo" in low and ("restrict" in low or "block" in low or "country" in low):
        return "This video is geo-restricted in your region."
    if "unsupported url" in low:
        return "This URL isn't recognized as a supported video page. Paste a direct link to the video/reel/post."
    if "http error 429" in low or "too many requests" in low:
        return "The platform temporarily rate-limited requests (HTTP 429). Wait a moment and click Retry."
    if "http error 403" in low or "forbidden" in low:
        return "Access was temporarily denied. Please retry in a few seconds."
    if "http error 404" in low or "not found" in low:
        return "The video link returned 404 Not Found. Double-check the URL."
    if "no space left" in low or "disk full" in low:
        return "Unable to save the file right now. Please check available storage and retry."
    if "ffmpeg" in low and "not found" in low:
        return "Video processor is unavailable. Please restart the app."
    if "timed out" in low or "timeout" in low or "connection reset" in low or "name or service not known" in low:
        return "Network connection interrupted or timed out. Click Retry — partial progress is saved and will resume automatically."
    if "live event will begin" in low or "premieres in" in low:
        return "This livestream/premiere hasn't started yet."
    if "copyright" in low:
        return "This video is blocked due to a copyright claim."

    # Strip leading "ERROR: " boilerplate for readability
    cleaned = re.sub(r"^ERROR:\s*(\[[^\]]+\]\s*[^:]+:\s*)?", "", text).strip()
    return cleaned or "Download failed. Please verify the URL and try again."


def _extract_youtube_id(url: str) -> Optional[str]:
    for pat in (
        r"(?:youtube\.com/(?:watch\?.*?v=|live/|shorts/|embed/|v/)|youtu\.be/)([A-Za-z0-9_-]{11})",
    ):
        m = re.search(pat, url or "")
        if m:
            return m.group(1)
    return None


def _candidate_urls(url: str) -> list[str]:
    """Return normalized YouTube URLs prioritizing canonical /watch?v=<id> for fastest extraction."""
    vid = _extract_youtube_id(url)
    if vid and _is_youtube_url(url):
        watch_url = f"https://www.youtube.com/watch?v={vid}"
        if watch_url != url:
            return [watch_url, url]
        return [watch_url]
    return [url]


def _is_youtube_url(url: str) -> bool:
    low = (url or "").lower()
    return any(h in low for h in ("youtube.com/", "youtu.be/", "music.youtube.com/"))


def _should_try_fallback(err_text: str) -> bool:
    low = (err_text or "").lower()
    triggers = (
        "not a bot",
        "sign in",
        "login required",
        "log in",
        "no video formats found",
        "requested format is not available",
        "live event has ended",
        "http error 403",
        "forbidden",
        "cookies",
        "video unavailable",
        "not available",
        "player response",
        "extraction failed",
    )
    return any(t in low for t in triggers)


def _merge_extractor_args(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    """Deep-merge yt-dlp extractor_args dicts without dropping sibling keys."""
    merged: dict[str, Any] = {k: (dict(v) if isinstance(v, dict) else v) for k, v in (base or {}).items()}
    for ie_key, val in (extra or {}).items():
        if isinstance(val, dict) and isinstance(merged.get(ie_key), dict):
            sub = dict(merged[ie_key])
            sub.update(val)
            merged[ie_key] = sub
        else:
            merged[ie_key] = dict(val) if isinstance(val, dict) else val
    return merged


def _youtube_strategies(
    url: str,
    *,
    has_cookies: bool,
    preferred: Optional[str] = None,
    for_inspect: bool = False,
) -> list[tuple[str, str, bool, dict[str, Any]]]:
    """Return ordered (label, target_url, use_cookies, extra_ydl_opts) strategies optimized for speed."""
    candidates = _candidate_urls(url)
    watch_url = candidates[0]

    strategies: list[tuple[str, str, bool, dict[str, Any]]] = []
    if for_inspect:
        # Fast inspect path: skip heavy QuickJS player deciphering & POT fetches so formats return in ~1-3s!
        if has_cookies:
            strategies.append(
                (
                    "default_cookies_nojs",
                    watch_url,
                    True,
                    {
                        "extractor_args": {"youtube": {"player_skip": ["js"], "fetch_pot": ["never"]}},
                        "_use_pot": False,
                        "_skip_js": True,
                    },
                )
            )
            strategies.append(
                (
                    "tv_cookies_nojs",
                    watch_url,
                    True,
                    {
                        "extractor_args": {
                            "youtube": {"player_client": ["tv"], "player_skip": ["js"], "fetch_pot": ["never"]}
                        },
                        "_use_pot": False,
                        "_skip_js": True,
                    },
                )
            )
            strategies.append(
                (
                    "mweb_cookies_nojs",
                    watch_url,
                    True,
                    {
                        "extractor_args": {
                            "youtube": {"player_client": ["mweb"], "player_skip": ["js"], "fetch_pot": ["never"]}
                        },
                        "_use_pot": False,
                        "_skip_js": True,
                    },
                )
            )
        else:
            strategies.append(
                (
                    "default_nojs",
                    watch_url,
                    False,
                    {
                        "extractor_args": {"youtube": {"player_skip": ["js"], "fetch_pot": ["never"]}},
                        "_use_pot": False,
                        "_skip_js": True,
                    },
                )
            )
        strategies.append(
            (
                "android_vr_nojs",
                watch_url,
                False,
                {
                    "extractor_args": {
                        "youtube": {"player_client": ["android_vr"], "player_skip": ["js"], "fetch_pot": ["never"]}
                    },
                    "_use_pot": False,
                    "_skip_js": True,
                },
            )
        )
        strategies.append(
            (
                "visionos_nojs",
                watch_url,
                False,
                {
                    "extractor_args": {
                        "youtube": {"player_client": ["visionos"], "player_skip": ["js"], "fetch_pot": ["never"]}
                    },
                    "_use_pot": False,
                    "_skip_js": True,
                },
            )
        )
        if has_cookies:
            strategies.append(
                (
                    "default_cookies_full",
                    watch_url,
                    True,
                    {"_use_pot": False, "_skip_js": False},
                )
            )
        return strategies

    # Download path: full JS deciphering (needed for playable/downloadable signed stream URLs)
    if has_cookies:
        strategies.append(("default_cookies", watch_url, True, {"_use_pot": False}))
        strategies.append(
            (
                "tv_cookies_fast",
                watch_url,
                True,
                {"extractor_args": {"youtube": {"player_client": ["tv"]}}, "_use_pot": False},
            )
        )
        strategies.append(
            (
                "mweb_safari_cookies",
                watch_url,
                True,
                {"extractor_args": {"youtube": {"player_client": ["mweb", "web_safari"]}}, "_use_pot": False},
            )
        )
        strategies.append(("default_pot_cookies", watch_url, True, {"_use_pot": True}))
    else:
        strategies.append(("default", watch_url, False, {"_use_pot": False}))
        strategies.append(("default_pot", watch_url, False, {"_use_pot": True}))

    strategies.append(
        (
            "android_vr_nocookies",
            watch_url,
            False,
            {"extractor_args": {"youtube": {"player_client": ["android_vr"]}}, "_use_pot": False},
        )
    )
    strategies.append(
        (
            "visionos_nocookies",
            watch_url,
            False,
            {"extractor_args": {"youtube": {"player_client": ["visionos"]}}, "_use_pot": False},
        )
    )
    if has_cookies:
        strategies.append(("default_nocookies", watch_url, False, {"_use_pot": True}))

    if preferred:
        matched = [s for s in strategies if s[0] == preferred]
        rest = [s for s in strategies if s[0] != preferred]
        if matched:
            return matched + rest
    return strategies


def _make_temp_cookie_copy(src: Path) -> Optional[Path]:
    """Copy cookies file to an isolated temp file so yt-dlp never corrupts the shared env file."""
    try:
        tmp = COOKIES_DIR / f".tmp_{uuid.uuid4().hex[:10]}.txt"
        shutil.copyfile(src, tmp)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        return tmp
    except OSError:
        return None


def _base_ydl_opts(
    cookies_browser: Optional[str] = None,
    cookies_file_id: Optional[str] = None,
    logger: Optional[Any] = None,
    concurrent_fragments: Optional[int] = None,
    use_cookies: bool = True,
    cookiefile_override: Optional[Path] = None,
    use_pot: bool = False,
) -> dict[str, Any]:
    """Build hardened yt-dlp base options optimized for speed, caching & 5hr+ videos."""
    frags = int(concurrent_fragments) if concurrent_fragments else CONCURRENT_FRAGMENTS
    frags = max(1, min(32, frags))
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "nocheckcertificate": False,
        "socket_timeout": 20,
        "retries": 15,
        "fragment_retries": 20,
        "file_access_retries": 5,
        "extractor_retries": 5,
        "buffersize": DOWNLOAD_BUFFER_SIZE,
        "cachedir": str(YTDLP_CACHE_DIR),
        "retry_sleep_functions": {
            "http": lambda n: min(2 ** n, 15),
            "fragment": lambda n: min(1.5 ** n, 10),
            "extractor": lambda n: min(2 ** n, 15),
        },
        "windowsfilenames": True,
        "trim_file_name": 180,
        "no_color": True,
        "geo_bypass": True,
        "concurrent_fragment_downloads": frags,
    }

    if PROXY_URL:
        opts["proxy"] = PROXY_URL

    if FORCE_IPV4:
        opts["source_address"] = "0.0.0.0"

    if use_pot and POT_SERVER_URL:
        ea = opts.setdefault("extractor_args", {})
        ea.setdefault("youtubepot-bgutilhttp", {})["base_url"] = [POT_SERVER_URL]
    else:
        # Explicitly disable auto-loaded POT plugins unless a fallback strategy requests them
        ea = opts.setdefault("extractor_args", {})
        ea.setdefault("youtube", {})["fetch_pot"] = ["never"]

    if JS_RUNTIMES:
        opts["js_runtimes"] = JS_RUNTIMES

    if FFMPEG_PATH:
        opts["ffmpeg_location"] = str(Path(FFMPEG_PATH).parent)

    if logger is not None:
        opts["logger"] = logger

    # Optional cookies handling (explicit upload > browser > env default)
    if use_cookies:
        if cookiefile_override is not None and cookiefile_override.is_file():
            opts["cookiefile"] = str(cookiefile_override)
        elif cookies_file_id:
            safe_name = Path(cookies_file_id).name
            cookie_path = (COOKIES_DIR / safe_name).resolve()
            if cookie_path.parent == COOKIES_DIR.resolve() and cookie_path.is_file():
                opts["cookiefile"] = str(cookie_path)
        elif cookies_browser:
            b = cookies_browser.strip().lower()
            if b in SUPPORTED_BROWSERS:
                opts["cookiesfrombrowser"] = (b,)
        else:
            default_cookie = get_default_cookiefile()
            if default_cookie is not None:
                opts["cookiefile"] = str(default_cookie)

    return opts


def _estimate_format_size(fmt: dict[str, Any], duration: Optional[float]) -> Optional[int]:
    if fmt.get("filesize"):
        return int(fmt["filesize"])
    if fmt.get("filesize_approx"):
        return int(fmt["filesize_approx"])
    tbr = fmt.get("tbr")
    if tbr and duration and duration > 0:
        return int((float(tbr) * 1000 / 8) * float(duration))
    return None


def _build_quality_options(info: dict[str, Any]) -> dict[str, Any]:
    """Produce clean, deduplicated video and audio quality choices with size estimates."""
    formats = info.get("formats") or []
    duration = info.get("duration")

    best_audio_size = 0
    best_audio_abr = 0.0
    for f in formats:
        acodec = f.get("acodec")
        vcodec = f.get("vcodec")
        if acodec and acodec != "none" and (not vcodec or vcodec == "none"):
            abr = float(f.get("abr") or f.get("tbr") or 0)
            sz = _estimate_format_size(f, duration) or 0
            if abr > best_audio_abr or (abr == best_audio_abr and sz > best_audio_size):
                best_audio_abr = abr
                best_audio_size = sz

    # Group video tracks by height
    by_height: dict[int, dict[str, Any]] = {}
    for f in formats:
        vcodec = f.get("vcodec")
        if not vcodec or vcodec == "none":
            continue
        height = f.get("height")
        if not height or not isinstance(height, int):
            continue

        # Normalize weird aspect ratios like 1080x1920 vertical reels cleanly
        width = f.get("width") or 0
        # For vertical videos (e.g., 1080x1920), label using min(width, height) standard tier
        tier = min(width, height) if width and height and height > width else height
        # Snap close tiers (e.g., 1078 -> 1080, 718 -> 720)
        for std in (2160, 1440, 1080, 720, 480, 360, 240, 144):
            if abs(tier - std) <= 24:
                tier = std
                break

        has_audio = bool(f.get("acodec") and f.get("acodec") != "none")
        sz = _estimate_format_size(f, duration)
        total_sz = sz if (has_audio or not sz) else sz + best_audio_size
        fps = f.get("fps") or 0
        ext = (f.get("ext") or "mp4").lower()
        tbr = float(f.get("tbr") or 0)

        # Prefer MP4/H264 slightly when quality ties, higher fps/bitrate otherwise
        is_avc = "avc" in vcodec.lower() or "h264" in vcodec.lower()
        score = (1 if is_avc else 0, 1 if ext == "mp4" else 0, fps, tbr)

        prev = by_height.get(tier)
        if prev is None or score > prev["_score"]:
            label_map = {
                2160: "4K Ultra HD",
                1440: "2K QHD",
                1080: "Full HD",
                720: "HD",
                480: "SD",
                360: "Compact",
                240: "Low",
                144: "Ultra Low",
            }
            desc = label_map.get(tier, "")
            by_height[tier] = {
                "id": f"video_{tier}",
                "height": tier,
                "label": f"{tier}p" + (f" · {desc}" if desc else ""),
                "fps": int(round(fps)) if fps and fps >= 24 else None,
                "ext": "mp4",
                "size_bytes": total_sz if total_sz else None,
                "size_human": format_bytes(total_sz) if total_sz else "Auto",
                "codec": "H.264" if is_avc else vcodec.split(".")[0].upper(),
                "has_audio": has_audio,
                "_score": score,
            }

    video_options = [
        {k: v for k, v in item.items() if k != "_score"}
        for _, item in sorted(by_height.items(), key=lambda kv: kv[0], reverse=True)
    ]

    # Always provide 4K 60fps Enhanced Auto + Best Original at top
    top_size = video_options[0]["size_bytes"] if video_options else None
    auto_option = {
        "id": "best_4k60",
        "height": 2160,
        "label": "4K 60fps · Enhanced (Auto)",
        "fps": 60,
        "ext": "mp4",
        "size_bytes": top_size,
        "size_human": format_bytes(top_size) if top_size else "Auto",
        "codec": "Ultra HD Clarity",
        "has_audio": True,
    }

    audio_size_mp3_192 = int((192 * 1000 / 8) * float(duration)) if duration else None
    audio_size_mp3_320 = int((320 * 1000 / 8) * float(duration)) if duration else None
    audio_options = [
        {
            "id": "audio_m4a",
            "label": "Audio Only · M4A (Original, Fastest)",
            "ext": "m4a",
            "size_bytes": best_audio_size or None,
            "size_human": format_bytes(best_audio_size) if best_audio_size else "Auto",
            "note": "No re-encoding — best for 5hr+ podcasts & lectures",
        },
        {
            "id": "audio_mp3_192",
            "label": "Audio Only · MP3 (192 kbps)",
            "ext": "mp3",
            "size_bytes": audio_size_mp3_192,
            "size_human": format_bytes(audio_size_mp3_192) if audio_size_mp3_192 else "Auto",
            "note": "Balanced quality & compatibility",
        },
        {
            "id": "audio_mp3_320",
            "label": "Audio Only · MP3 (320 kbps)",
            "ext": "mp3",
            "size_bytes": audio_size_mp3_320,
            "size_human": format_bytes(audio_size_mp3_320) if audio_size_mp3_320 else "Auto",
            "note": "Maximum MP3 quality",
        },
    ]

    return {
        "auto_option": auto_option,
        "video_options": video_options,
        "audio_options": audio_options,
    }


def _unique_destination_path(filename: str) -> Path:
    """Return a non-colliding path directly inside DOWNLOADS_DIR."""
    clean_name = Path(filename).name
    target = DOWNLOADS_DIR / clean_name
    if not target.exists():
        return target
    stem = target.stem
    suffix = target.suffix
    counter = 2
    while True:
        candidate = DOWNLOADS_DIR / f"{stem} ({counter}){suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


class DownloadManager:
    """Thread-safe download queue with SSE real-time broadcasting and JSON persistence."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._cancel_flags: dict[str, threading.Event] = {}
        self._executor = ThreadPoolExecutor(
            max_workers=MAX_CONCURRENT_DOWNLOADS, thread_name_prefix="omni-dl"
        )
        self._subscribers: dict[asyncio.Queue[str], Optional[str]] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._last_persist = 0.0
        self._inspect_sem = threading.Semaphore(1 if IS_CLOUD_MODE else 4)
        self._inspect_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._last_yt_strategy: Optional[str] = None
        self._load_jobs()

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    @staticmethod
    def _public_job(job: dict[str, Any]) -> dict[str, Any]:
        """Strip internal/sensitive fields before sending job state to clients."""
        return {
            k: v for k, v in job.items()
            if k not in ("owner_id", "cookies_file_id", "cookies_browser")
        }

    def subscribe(self, owner_id: Optional[str] = None) -> asyncio.Queue[str]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=200)
        with self._lock:
            self._subscribers[q] = owner_id
        return q

    def unsubscribe(self, q: asyncio.Queue[str]) -> None:
        with self._lock:
            self._subscribers.pop(q, None)

    def _emit_job_update(self, job: dict[str, Any], force_persist: bool = False) -> None:
        job_owner = job.get("owner_id")
        snapshot = self._public_job(job)
        payload = json.dumps({"type": "job", "job": snapshot}, ensure_ascii=False)
        loop = self._loop
        if loop and not loop.is_closed():
            with self._lock:
                subs = list(self._subscribers.items())
            for q, sub_owner in subs:
                if sub_owner is not None and job_owner != sub_owner:
                    continue
                def _put(queue: asyncio.Queue[str] = q, msg: str = payload) -> None:
                    try:
                        queue.put_nowait(msg)
                    except asyncio.QueueFull:
                        try:
                            queue.get_nowait()
                            queue.put_nowait(msg)
                        except Exception:
                            pass
                loop.call_soon_threadsafe(_put)

        now = time.monotonic()
        if force_persist or (now - self._last_persist) >= 1.5:
            self._persist_jobs()
            self._last_persist = now

    def _persist_jobs(self) -> None:
        with self._lock:
            data = list(self._jobs.values())
        tmp = JOBS_FILE.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, JOBS_FILE)
        except Exception:
            pass

    def _load_jobs(self) -> None:
        if not JOBS_FILE.is_file():
            return
        try:
            raw = json.loads(JOBS_FILE.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                return
            for item in raw:
                if not isinstance(item, dict) or "id" not in item:
                    continue
                # Mark interrupted active jobs cleanly so user can one-click Resume!
                if item.get("status") in ("queued", "starting", "downloading", "processing"):
                    item["status"] = "interrupted"
                    item["phase"] = "Paused (server restarted) — click Resume to continue"
                # Verify completed file still exists
                if item.get("status") == "completed" and item.get("filename"):
                    fp = DOWNLOADS_DIR / item["filename"]
                    item["file_exists"] = fp.is_file()
                self._jobs[item["id"]] = item
        except Exception:
            pass

    def list_jobs(self, owner_id: Optional[str] = None) -> list[dict[str, Any]]:
        with self._lock:
            items = [
                dict(j) for j in self._jobs.values()
                if owner_id is None or j.get("owner_id") == owner_id
            ]
        public_items = []
        for item in items:
            if item.get("status") == "completed" and item.get("filename"):
                item["file_exists"] = (DOWNLOADS_DIR / item["filename"]).is_file()
            public_items.append(self._public_job(item))
        public_items.sort(key=lambda j: j.get("created_at", 0), reverse=True)
        return public_items

    def get_job(self, job_id: str, owner_id: Optional[str] = None) -> Optional[dict[str, Any]]:
        with self._lock:
            j = self._jobs.get(job_id)
            if not j:
                return None
            if owner_id is not None and j.get("owner_id") != owner_id:
                return None
            return dict(j)

    def _cache_key(self, url: str, has_cookies: bool) -> str:
        norm = _candidate_urls(url)[0]
        return f"{int(has_cookies)}|{norm}"

    def _get_cached_inspect(self, key: str) -> Optional[dict[str, Any]]:
        with self._lock:
            entry = self._inspect_cache.get(key)
            if not entry:
                return None
            ts, data = entry
            if (time.monotonic() - ts) > 600:
                self._inspect_cache.pop(key, None)
                return None
            return dict(data)

    def _set_cached_inspect(self, key: str, data: dict[str, Any]) -> None:
        with self._lock:
            if len(self._inspect_cache) >= 64:
                oldest = min(self._inspect_cache, key=lambda k: self._inspect_cache[k][0])
                self._inspect_cache.pop(oldest, None)
            self._inspect_cache[key] = (time.monotonic(), dict(data))

    def _run_inspect_worker(
        self,
        *,
        strategies: list[tuple[str, str, bool, dict[str, Any]]],
        cookie_src: Optional[Path],
        budget_s: float,
    ) -> tuple[Optional[dict[str, Any]], str, list[dict[str, Any]], Optional[str]]:
        """Run all inspect strategies in a SINGLE killable subprocess (imports yt-dlp only once!)."""
        worker_code = r"""
import json, os, re, shutil, sys, time
from pathlib import Path
import yt_dlp

cfg = json.loads(sys.stdin.read())
strategies = cfg["strategies"]
cookie_src = Path(cfg["cookie_src"]) if cfg.get("cookie_src") else None
tmp_dir = Path(cfg["tmp_dir"])
cache_dir = cfg["cache_dir"]
force_ipv4 = bool(cfg.get("force_ipv4"))
proxy_url = cfg.get("proxy_url")
pot_url = cfg.get("pot_url")
js_runtimes = cfg.get("js_runtimes") or {}
budget_s = float(cfg.get("budget_s", 28.0))
sock_timeout = int(cfg.get("socket_timeout", 8))

def merge_ea(base, extra):
    m = {k: (dict(v) if isinstance(v, dict) else v) for k, v in (base or {}).items()}
    for ik, val in (extra or {}).items():
        if isinstance(val, dict) and isinstance(m.get(ik), dict):
            s = dict(m[ik]); s.update(val); m[ik] = s
        else:
            m[ik] = dict(val) if isinstance(val, dict) else val
    return m

def should_fallback(msg):
    low = (msg or "").lower()
    return any(t in low for t in (
        "not a bot", "sign in", "login required", "log in", "no video formats found",
        "requested format is not available", "live event has ended", "http error 403",
        "forbidden", "cookies", "video unavailable", "not available", "player response",
        "extraction failed", "timed out", "timeout", "page needs to be reloaded",
    ))

started = time.monotonic()
log = []
last_err = None
bot_err = None

for idx, (label, target_url, use_cookies, extra) in enumerate(strategies):
    if idx > 0 and (time.monotonic() - started) >= budget_s:
        break
    t0 = time.monotonic()
    tmp_cookie = None
    try:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
            "extract_flat": "in_playlist",
            "lazy_playlist": True,
            "check_formats": False,
            "no_color": True,
            "geo_bypass": True,
            "socket_timeout": sock_timeout,
            "retries": 0,
            "extractor_retries": 0,
            "cachedir": cache_dir,
        }
        if force_ipv4:
            opts["source_address"] = "0.0.0.0"
        if proxy_url:
            opts["proxy"] = proxy_url
        if use_cookies and cookie_src and cookie_src.is_file():
            tmp_cookie = tmp_dir / f".ck_{os.getpid()}_{idx}.txt"
            shutil.copyfile(cookie_src, tmp_cookie)
            opts["cookiefile"] = str(tmp_cookie)
        use_pot = bool(extra.get("_use_pot", False))
        skip_js = bool(extra.get("_skip_js", False))
        opts["js_runtimes"] = {} if skip_js else js_runtimes
        ea = {"youtubepot-bgutilhttp": {"base_url": [pot_url]}} if (use_pot and pot_url) else {"youtube": {"fetch_pot": ["never"]}}
        if "extractor_args" in extra:
            ea = merge_ea(ea, extra["extractor_args"])
        opts["extractor_args"] = ea
        for k, v in extra.items():
            if k not in ("extractor_args", "_use_pot", "_skip_js"):
                opts[k] = v
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(target_url, download=False)
        ms = int((time.monotonic() - t0) * 1000)
        if info:
            is_pl = info.get("_type") == "playlist"
            if not is_pl and not (info.get("formats") or []) and idx + 1 < len(strategies):
                log.append({"strategy": label, "ok": False, "ms": ms, "error": "empty_formats"})
                continue
            # Project only the tiny metadata subset needed (avoids LazyList errors & 15x faster than sanitize_info!)
            slim = {
                "_type": info.get("_type"),
                "id": info.get("id"),
                "title": info.get("title"),
                "uploader": info.get("uploader"),
                "channel": info.get("channel"),
                "creator": info.get("creator"),
                "extractor": info.get("extractor"),
                "extractor_key": info.get("extractor_key"),
                "duration": info.get("duration"),
                "thumbnail": info.get("thumbnail"),
                "webpage_url": info.get("webpage_url"),
                "view_count": info.get("view_count"),
                "upload_date": info.get("upload_date"),
                "is_live": info.get("is_live"),
                "was_live": info.get("was_live"),
                "subtitles": {k: [] for k in list((info.get("subtitles") or {}).keys())[:30]},
                "automatic_captions": {k: [] for k in list((info.get("automatic_captions") or {}).keys())[:20]},
                "formats": [
                    {
                        "format_id": f.get("format_id"),
                        "ext": f.get("ext"),
                        "vcodec": f.get("vcodec"),
                        "acodec": f.get("acodec"),
                        "width": f.get("width"),
                        "height": f.get("height"),
                        "fps": f.get("fps"),
                        "tbr": f.get("tbr"),
                        "abr": f.get("abr"),
                        "filesize": f.get("filesize"),
                        "filesize_approx": f.get("filesize_approx"),
                    }
                    for f in (info.get("formats") or [])
                    if isinstance(f, dict)
                ],
            }
            if is_pl and info.get("entries") is not None:
                raw_entries = []
                for e in info.get("entries"):
                    if e:
                        raw_entries.append({
                            "id": e.get("id"),
                            "title": e.get("title"),
                            "url": e.get("url"),
                            "webpage_url": e.get("webpage_url"),
                            "duration": e.get("duration"),
                            "thumbnail": e.get("thumbnail"),
                            "thumbnails": (e.get("thumbnails") or [])[-1:],
                        })
                    if len(raw_entries) >= 50:
                        break
                slim["entries"] = raw_entries
            log.append({"strategy": label, "ok": True, "ms": ms})
            sys.stdout.write(json.dumps({"ok": True, "strategy": label, "info": slim, "log": log}, ensure_ascii=False))
            sys.exit(0)
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        err = re.sub(r"\s+", " ", str(exc))[:220]
        last_err = str(exc)
        if "not a bot" in err.lower():
            bot_err = str(exc)
        log.append({"strategy": label, "ok": False, "ms": ms, "error": err})
        if idx + 1 < len(strategies) and should_fallback(str(exc)):
            continue
        break
    finally:
        if tmp_cookie is not None:
            try:
                tmp_cookie.unlink(missing_ok=True)
            except OSError:
                pass

sys.stdout.write(json.dumps({"ok": False, "error": bot_err or last_err or "Extraction failed.", "log": log}, ensure_ascii=False))
"""
        payload = json.dumps(
            {
                "strategies": [
                    [label, target_url, use_cookies, extra]
                    for label, target_url, use_cookies, extra in strategies
                ],
                "cookie_src": str(cookie_src) if cookie_src is not None else None,
                "tmp_dir": str(COOKIES_DIR),
                "cache_dir": str(YTDLP_CACHE_DIR),
                "force_ipv4": FORCE_IPV4,
                "proxy_url": PROXY_URL,
                "pot_url": POT_SERVER_URL,
                "js_runtimes": JS_RUNTIMES,
                "budget_s": budget_s,
                "socket_timeout": 10 if IS_CLOUD_MODE else 12,
            }
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", worker_code],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        try:
            stdout, _ = proc.communicate(input=payload, timeout=budget_s + 8.0)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            try:
                proc.communicate(timeout=2)
            except Exception:
                pass
            raise TimeoutError(f"Timed out after {budget_s:.0f}s") from exc

        if not (stdout or "").strip():
            raise DownloadError("Extractor exited without returning data.")
        res = json.loads(stdout)
        if res.get("ok"):
            return res.get("info"), res.get("strategy") or "default", res.get("log") or [], None
        return None, "default", res.get("log") or [], res.get("error") or "Extraction failed."

    def inspect_url(
        self,
        url: str,
        cookies_browser: Optional[str] = None,
        cookies_file_id: Optional[str] = None,
        debug: bool = False,
    ) -> dict[str, Any]:
        """Inspect any social media URL fast via single killable subprocess, caching & smart YouTube fallbacks."""
        default_cookie = get_default_cookiefile()
        has_cookies = bool(cookies_file_id or cookies_browser or default_cookie is not None)
        cache_key = self._cache_key(url, has_cookies)

        if not debug:
            cached = self._get_cached_inspect(cache_key)
            if cached is not None:
                cached["cached"] = True
                return cached

        is_yt = _is_youtube_url(url)
        if is_yt:
            strategies = _youtube_strategies(
                url,
                has_cookies=has_cookies,
                preferred=self._last_yt_strategy,
                for_inspect=True,
            )
        else:
            strategies = [("default", url, has_cookies, {"_use_pot": False, "_skip_js": True})]
            if has_cookies:
                strategies.append(("default_nocookies", url, False, {"_use_pot": False, "_skip_js": True}))

        cookie_src: Optional[Path] = None
        if cookies_file_id:
            safe_name = Path(cookies_file_id).name
            cand = (COOKIES_DIR / safe_name).resolve()
            if cand.parent == COOKIES_DIR.resolve() and cand.is_file():
                cookie_src = cand
        elif default_cookie is not None:
            cookie_src = default_cookie

        info = None
        winning_strategy = "default"
        last_exc: Optional[Exception] = None
        attempt_log: list[dict[str, Any]] = []
        started_all = time.monotonic()
        budget_s = 28.0 if IS_CLOUD_MODE else 45.0

        acquired = self._inspect_sem.acquire(timeout=18.0)
        if not acquired:
            raise ValueError("Server is busy analyzing another link. Please retry in a few seconds.")
        try:
            try:
                info, winning_strategy, attempt_log, err_str = self._run_inspect_worker(
                    strategies=strategies,
                    cookie_src=cookie_src,
                    budget_s=budget_s,
                )
                for entry in attempt_log:
                    tag = "inspect ok" if entry.get("ok") else "inspect fail"
                    print(
                        f"[{tag}] strategy={entry.get('strategy')} ms={entry.get('ms')} {entry.get('error','')}",
                        file=sys.stderr,
                        flush=True,
                    )
                if info and is_yt and not winning_strategy.endswith("_full"):
                    self._last_yt_strategy = winning_strategy
                if not info:
                    msg = translate_error(err_str or "Extraction failed.")
                    if debug:
                        msg = f"{msg} | debug={json.dumps(attempt_log)}"
                    raise ValueError(msg)
            except TimeoutError as exc:
                last_exc = exc
                msg = translate_error(str(exc))
                if debug:
                    msg = f"{msg} | debug={json.dumps(attempt_log)}"
                raise ValueError(msg) from exc
            except ValueError:
                raise
            except Exception as exc:
                last_exc = exc
                msg = translate_error(str(exc))
                if debug:
                    msg = f"{msg} | debug={json.dumps(attempt_log)}"
                raise ValueError(msg) from exc
        finally:
            self._inspect_sem.release()
            if IS_CLOUD_MODE:
                gc.collect()

        if not info and last_exc:
            msg = translate_error(str(last_exc))
            if debug:
                msg = f"{msg} | debug={json.dumps(attempt_log)}"
            raise ValueError(msg) from last_exc

        if not info:
            raise ValueError("Could not extract any media information from that URL.")

        # Handle playlist/profile links gracefully
        if info.get("_type") == "playlist" and info.get("entries"):
            entries_raw = [e for e in (info.get("entries") or []) if e]
            entries = []
            for idx, e in enumerate(entries_raw[:50], start=1):
                entry_url = e.get("webpage_url") or e.get("url")
                if entry_url and not str(entry_url).startswith("http"):
                    if "youtube" in str(info.get("extractor_key", "")).lower():
                        entry_url = f"https://www.youtube.com/watch?v={entry_url}"
                entries.append(
                    {
                        "index": idx,
                        "id": e.get("id") or str(idx),
                        "title": e.get("title") or f"Video #{idx}",
                        "url": entry_url,
                        "duration": e.get("duration"),
                        "duration_human": format_duration(e.get("duration")),
                        "thumbnail": (e.get("thumbnails") or [{}])[-1].get("url") or e.get("thumbnail"),
                    }
                )
            return {
                "is_playlist": True,
                "title": info.get("title") or "Playlist",
                "uploader": info.get("uploader") or info.get("channel") or "Unknown",
                "extractor": info.get("extractor_key") or info.get("extractor") or "Social Media",
                "entry_count": len(entries_raw),
                "shown_count": len(entries),
                "entries": entries,
                "webpage_url": info.get("webpage_url") or url,
                "disk": get_disk_status(),
            }

        quality_data = _build_quality_options(info)
        duration = info.get("duration")

        # Collect available subtitle languages
        subs = sorted(set(list((info.get("subtitles") or {}).keys())))
        auto_subs = sorted(set(list((info.get("automatic_captions") or {}).keys())))
        common_order = ["en", "ta", "hi", "es", "fr", "de", "ja", "ko", "pt", "ar"]
        subtitle_langs = sorted(
            set(subs),
            key=lambda c: (common_order.index(c) if c in common_order else 999, c),
        )
        if not subtitle_langs and auto_subs:
            subtitle_langs = [c for c in common_order if c in auto_subs][:6]

        is_live = bool(info.get("is_live"))
        was_live = bool(info.get("was_live"))
        long_video_notice = bool(duration and duration >= 3600 * 2)  # >= 2 hours

        result = {
            "is_playlist": False,
            "id": info.get("id"),
            "title": info.get("title") or "Untitled Video",
            "uploader": info.get("uploader") or info.get("channel") or info.get("creator") or "Unknown Creator",
            "extractor": info.get("extractor_key") or info.get("extractor") or "Video",
            "duration": duration,
            "duration_human": format_duration(duration),
            "thumbnail": info.get("thumbnail"),
            "webpage_url": info.get("webpage_url") or url,
            "view_count": info.get("view_count"),
            "upload_date": info.get("upload_date"),
            "is_live": is_live,
            "was_live": was_live,
            "long_video_notice": long_video_notice,
            "auto_option": quality_data["auto_option"],
            "video_options": quality_data["video_options"],
            "audio_options": quality_data["audio_options"],
            "subtitle_langs": subtitle_langs[:20],
            "disk": get_disk_status(),
            "js_runtime": next(iter(JS_RUNTIMES.keys()), None),
            "client_strategy": winning_strategy,
            "elapsed_ms": int((time.monotonic() - started_all) * 1000),
            "cached": False,
        }
        if debug:
            result["debug_log"] = attempt_log
        self._set_cached_inspect(cache_key, result)
        return result

    def enqueue(
        self,
        *,
        url: str,
        quality_id: str = "best",
        title: Optional[str] = None,
        thumbnail: Optional[str] = None,
        uploader: Optional[str] = None,
        extractor: Optional[str] = None,
        duration: Optional[float] = None,
        embed_subtitles: bool = False,
        subtitle_lang: str = "en",
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        cookies_browser: Optional[str] = None,
        cookies_file_id: Optional[str] = None,
        speed_profile: str = DEFAULT_SPEED_PROFILE,
        client_strategy: Optional[str] = None,
        owner_id: Optional[str] = None,
        existing_job_id: Optional[str] = None,
    ) -> dict[str, Any]:
        # Validate optional trim range early
        start_sec = parse_timestamp(start_time)
        end_sec = parse_timestamp(end_time)
        if start_sec is not None and end_sec is not None and end_sec <= start_sec:
            raise ValueError("Clip end time must be greater than start time.")

        sp = (speed_profile or DEFAULT_SPEED_PROFILE).strip().lower()
        if sp not in SPEED_PROFILES:
            sp = DEFAULT_SPEED_PROFILE

        job_id = existing_job_id or uuid.uuid4().hex[:12]
        cancel_event = threading.Event()

        job: dict[str, Any] = {
            "id": job_id,
            "url": url,
            "quality_id": quality_id or "best",
            "speed_profile": sp,
            "concurrent_fragments": SPEED_PROFILES[sp],
            "title": title or "Fetching video details…",
            "thumbnail": thumbnail,
            "uploader": uploader or "",
            "extractor": extractor or "Video",
            "duration": duration,
            "duration_human": format_duration(duration),
            "embed_subtitles": bool(embed_subtitles),
            "subtitle_lang": subtitle_lang or "en",
            "start_time": start_time.strip() if start_time and start_time.strip() else None,
            "end_time": end_time.strip() if end_time and end_time.strip() else None,
            "start_sec": start_sec,
            "end_sec": end_sec,
            "cookies_browser": cookies_browser,
            "cookies_file_id": cookies_file_id,
            "client_strategy": client_strategy,
            "owner_id": owner_id,
            "status": "queued",
            "phase": "Queued — waiting for slot…",
            "progress": 0.0,
            "downloaded_bytes": 0,
            "total_bytes": 0,
            "downloaded_human": "0 B",
            "total_human": "—",
            "speed_bps": 0,
            "speed_human": "—",
            "eta_seconds": None,
            "eta_human": "—",
            "stream_label": "",
            "filename": None,
            "file_size_bytes": 0,
            "file_size_human": "—",
            "file_exists": False,
            "error": None,
            "created_at": time.time(),
            "finished_at": None,
        }

        with self._lock:
            if existing_job_id and existing_job_id in self._jobs:
                job["created_at"] = self._jobs[existing_job_id].get("created_at", time.time())
            self._jobs[job_id] = job
            self._cancel_flags[job_id] = cancel_event

        self._emit_job_update(job, force_persist=True)
        self._executor.submit(self._run_download, job_id, cancel_event)
        return self._public_job(job)

    def retry_job(self, job_id: str, owner_id: Optional[str] = None) -> dict[str, Any]:
        old = self.get_job(job_id, owner_id=owner_id)
        if not old:
            raise KeyError("Download job not found.")
        if old.get("status") in ("queued", "starting", "downloading", "processing"):
            return self._public_job(old)
        # Keep the SAME job_id so yt-dlp resumes any existing .part file inside TEMP_DIR/job_id!
        return self.enqueue(
            url=old["url"],
            quality_id=old.get("quality_id", "best"),
            title=old.get("title"),
            thumbnail=old.get("thumbnail"),
            uploader=old.get("uploader"),
            extractor=old.get("extractor"),
            duration=old.get("duration"),
            embed_subtitles=bool(old.get("embed_subtitles")),
            subtitle_lang=old.get("subtitle_lang", "en"),
            start_time=old.get("start_time"),
            end_time=old.get("end_time"),
            cookies_browser=old.get("cookies_browser"),
            cookies_file_id=old.get("cookies_file_id"),
            speed_profile=old.get("speed_profile", DEFAULT_SPEED_PROFILE),
            client_strategy=old.get("client_strategy"),
            owner_id=old.get("owner_id"),
            existing_job_id=job_id,
        )

    def cancel_job(self, job_id: str, owner_id: Optional[str] = None) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or (owner_id is not None and job.get("owner_id") != owner_id):
                raise KeyError("Download job not found.")
            ev = self._cancel_flags.get(job_id)
            if ev:
                ev.set()
            if job.get("status") in ("queued", "starting", "downloading", "processing"):
                job["status"] = "cancelled"
                job["phase"] = "Cancelling…"
                job["speed_human"] = "—"
                job["eta_human"] = "—"
                self._emit_job_update(job, force_persist=True)
            return self._public_job(job)

    def delete_job(self, job_id: str, delete_file: bool = False, owner_id: Optional[str] = None) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or (owner_id is not None and job.get("owner_id") != owner_id):
                raise KeyError("Download job not found.")
            ev = self._cancel_flags.pop(job_id, None)
            if ev:
                ev.set()
            self._jobs.pop(job_id, None)

        # Clean temp directory for this job
        job_tmp = (TEMP_DIR / job_id).resolve()
        if job_tmp.parent == TEMP_DIR.resolve() and job_tmp.exists():
            shutil.rmtree(job_tmp, ignore_errors=True)

        if delete_file and job.get("filename"):
            target = (DOWNLOADS_DIR / Path(job["filename"]).name).resolve()
            if target.parent == DOWNLOADS_DIR.resolve() and target.is_file():
                try:
                    target.unlink()
                except OSError:
                    pass

        self._persist_jobs()

    def clear_finished(self, owner_id: Optional[str] = None) -> int:
        with self._lock:
            to_remove = [
                jid for jid, j in self._jobs.items()
                if j.get("status") in ("completed", "failed", "cancelled")
                and (owner_id is None or j.get("owner_id") == owner_id)
            ]
            for jid in to_remove:
                self._jobs.pop(jid, None)
                self._cancel_flags.pop(jid, None)
                job_tmp = (TEMP_DIR / jid).resolve()
                if job_tmp.parent == TEMP_DIR.resolve() and job_tmp.exists():
                    shutil.rmtree(job_tmp, ignore_errors=True)
        self._persist_jobs()
        return len(to_remove)

    def cleanup_expired(self, max_age_seconds: int) -> int:
        """Delete old finished jobs, downloaded files, and orphan temp dirs (for cloud hosting)."""
        now = time.time()
        removed = 0
        referenced_files: set[str] = set()
        active_ids: set[str] = set()
        expired_jobs: list[tuple[str, Optional[str]]] = []

        with self._lock:
            for jid, j in list(self._jobs.items()):
                status = j.get("status")
                if status in ("queued", "starting", "downloading", "processing"):
                    active_ids.add(jid)
                    if j.get("filename"):
                        referenced_files.add(Path(j["filename"]).name)
                    continue
                ref_ts = float(j.get("finished_at") or j.get("created_at") or now)
                if (now - ref_ts) >= max_age_seconds:
                    expired_jobs.append((jid, j.get("filename")))
                    self._jobs.pop(jid, None)
                    self._cancel_flags.pop(jid, None)
                    removed += 1
                elif j.get("filename"):
                    referenced_files.add(Path(j["filename"]).name)

        for jid, fname in expired_jobs:
            job_tmp = (TEMP_DIR / jid).resolve()
            if job_tmp.parent == TEMP_DIR.resolve() and job_tmp.exists():
                shutil.rmtree(job_tmp, ignore_errors=True)
            if fname:
                target = (DOWNLOADS_DIR / Path(fname).name).resolve()
                if target.parent == DOWNLOADS_DIR.resolve() and target.is_file():
                    try:
                        target.unlink()
                    except OSError:
                        pass

        # Sweep orphan files directly in DOWNLOADS_DIR older than max_age_seconds
        try:
            for p in DOWNLOADS_DIR.iterdir():
                if not p.is_file() or p.name.startswith("."):
                    continue
                if p.name in referenced_files:
                    continue
                if (now - p.stat().st_mtime) >= max_age_seconds:
                    p.unlink(missing_ok=True)
                    removed += 1
        except OSError:
            pass

        # Sweep orphan temp dirs
        try:
            for d in TEMP_DIR.iterdir():
                if not d.is_dir() or d.name in active_ids:
                    continue
                if (now - d.stat().st_mtime) >= max_age_seconds:
                    shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass

        if expired_jobs:
            self._persist_jobs()
        return removed

    def _update(self, job_id: str, force_persist: bool = False, **fields: Any) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            job.update(fields)
            self._emit_job_update(job, force_persist=force_persist)

    def _build_format_selector(self, quality_id: str) -> tuple[str, Optional[list[dict[str, Any]]], bool]:
        """Return (format_string, postprocessors, is_audio_only)."""
        qid = (quality_id or "best").strip().lower()

        if qid == "audio_m4a":
            return (
                "bestaudio[ext=m4a]/bestaudio/best",
                [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "m4a",
                        "preferredquality": "0",
                    }
                ],
                True,
            )
        if qid == "audio_mp3_192":
            return (
                "bestaudio/best",
                [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "192",
                    }
                ],
                True,
            )
        if qid == "audio_mp3_320":
            return (
                "bestaudio/best",
                [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "320",
                    }
                ],
                True,
            )

        if qid.startswith("video_"):
            try:
                height = int(qid.split("_", 1)[1])
            except ValueError:
                height = 2160
            # Never block 4K/60fps VP9/AV1 sources with ext=mp4 — merge highest quality + best audio!
            fmt = (
                f"bestvideo[height<={height}]+bestaudio/"
                f"bestvideo[width<={height}]+bestaudio/"
                f"best[height<={height}]/"
                f"best"
            )
            return fmt, [], False

        # best / best_4k60: always grab highest true quality up to 4K 60fps (VP9/AV1/H.264)
        return (
            "bestvideo[height<=2160]+bestaudio/bestvideo+bestaudio/best",
            [],
            False,
        )

    def _run_download(self, job_id: str, cancel_event: threading.Event) -> None:
        job = self.get_job(job_id)
        if not job:
            return
        if cancel_event.is_set():
            self._update(job_id, status="cancelled", phase="Cancelled", force_persist=True)
            return

        # Pre-flight disk space check so huge downloads don't crash at 99%
        disk = get_disk_status()
        if disk["free_bytes"] < MIN_FREE_DISK_BYTES:
            self._update(
                job_id,
                status="failed",
                phase="Insufficient disk space",
                error=f"Only {format_bytes(disk['free_bytes'])} free. Free up at least 512 MB and retry.",
                force_persist=True,
            )
            return

        job_tmp = TEMP_DIR / job_id
        job_tmp.mkdir(parents=True, exist_ok=True)
        warnings: list[str] = []

        _sleep_guard.acquire()
        self._update(
            job_id,
            status="starting",
            phase="Connecting & preparing stream…",
            error=None,
            force_persist=True,
        )

        # Shared watchdog state — detects silent stalls and triggers clean auto-resume!
        stall_event = threading.Event()
        stop_watchdog = threading.Event()
        stream_lock = threading.Lock()
        stream_state: dict[str, Any] = {
            "files_seen": [],
            "last_emit": 0.0,
            "last_activity": time.monotonic(),
            "in_postprocess": False,
            "stream_best_dl": {},
            "stream_sample": {},  # fname -> (monotonic_time, downloaded_bytes, ema_bps)
        }

        def watchdog_loop() -> None:
            while not stop_watchdog.wait(2.0):
                if cancel_event.is_set():
                    return
                with stream_lock:
                    if stream_state["in_postprocess"]:
                        continue
                    idle = time.monotonic() - stream_state["last_activity"]
                if idle >= STALL_TIMEOUT_SECONDS:
                    stall_event.set()
                    return

        watchdog = threading.Thread(target=watchdog_loop, daemon=True, name=f"wd-{job_id}")
        watchdog.start()

        def notify_retry(msg: str) -> None:
            if not cancel_event.is_set():
                self._update(job_id, status="downloading", phase=msg)

        def progress_hook(d: dict[str, Any]) -> None:
            if cancel_event.is_set():
                raise DownloadCancelled("Cancelled by user")
            if stall_event.is_set():
                raise DownloadStalled("Connection stalled — auto-resuming")

            status = d.get("status")
            fname = d.get("filename") or ""
            now = time.monotonic()
            speed = 0.0
            with stream_lock:
                stream_state["in_postprocess"] = False
                if fname and fname not in stream_state["files_seen"]:
                    stream_state["files_seen"].append(fname)
                stream_idx = max(1, len(stream_state["files_seen"]))
                if status == "downloading":
                    raw_dl = float(d.get("downloaded_bytes") or 0)
                    prev_best = stream_state["stream_best_dl"].get(fname, 0.0)
                    if raw_dl > prev_best:
                        stream_state["last_activity"] = now
                    downloaded = max(raw_dl, prev_best)
                    stream_state["stream_best_dl"][fname] = downloaded

                    if (now - stream_state["last_emit"]) < 0.25:
                        return
                    stream_state["last_emit"] = now

                    # Compute true aggregate speed across all concurrent worker threads via EMA
                    sample = stream_state["stream_sample"].get(fname)
                    yt_spd = float(d.get("speed") or 0)
                    if sample is not None:
                        prev_t, prev_dl, prev_ema = sample
                        dt = now - prev_t
                        dd = downloaded - prev_dl
                        if dt >= 0.15 and dd >= 0:
                            inst_spd = dd / dt
                            ema = inst_spd if prev_ema <= 0 else (0.35 * inst_spd + 0.65 * prev_ema)
                            speed = max(ema, yt_spd) if yt_spd > ema * 1.2 else ema
                        else:
                            speed = prev_ema or yt_spd
                    else:
                        speed = yt_spd
                    stream_state["stream_sample"][fname] = (now, downloaded, speed)
                else:
                    stream_state["last_activity"] = now
                    downloaded = float(d.get("downloaded_bytes") or d.get("total_bytes") or 0)

            if status == "downloading":
                total = float(d.get("total_bytes") or d.get("total_bytes_estimate") or 0)
                if total > 0 and downloaded < total and speed > 1024:
                    eta: Optional[float] = (total - downloaded) / speed
                else:
                    eta = d.get("eta")

                raw_pct = (downloaded / total * 100.0) if total > 0 else 0.0
                raw_pct = max(0.0, min(99.9, raw_pct))

                frag_idx = d.get("fragment_index")
                frag_cnt = d.get("fragment_count")
                if frag_idx and frag_cnt:
                    frag_pct = min(99.9, (float(frag_idx) / float(frag_cnt)) * 100.0)
                    if total <= 0:
                        raw_pct = frag_pct
                    frag_info = f" · seg {frag_idx}/{frag_cnt}"
                else:
                    frag_info = ""

                is_audio_job = job.get("quality_id", "").startswith("audio_")
                if is_audio_job:
                    stream_label = f"Audio Stream{frag_info}"
                    overall_pct = raw_pct
                elif stream_idx == 1:
                    stream_label = f"Video Stream{frag_info}"
                    overall_pct = raw_pct * 0.85
                else:
                    stream_label = f"Audio Stream{frag_info}"
                    overall_pct = 85.0 + raw_pct * 0.14

                self._update(
                    job_id,
                    status="downloading",
                    phase=f"Downloading {stream_label}…",
                    progress=round(min(99.5, overall_pct), 1),
                    downloaded_bytes=int(downloaded),
                    total_bytes=int(total),
                    downloaded_human=format_bytes(downloaded),
                    total_human=format_bytes(total) if total > 0 else "Streaming…",
                    speed_bps=int(speed),
                    speed_human=f"{format_bytes(speed)}/s" if speed > 0 else "—",
                    eta_seconds=int(eta) if eta is not None else None,
                    eta_human=format_duration(eta) if eta is not None else "—",
                    stream_label=stream_label,
                )
            elif status == "finished":
                is_audio_job = job.get("quality_id", "").startswith("audio_")
                pct = 99.0 if is_audio_job else (85.0 if stream_idx == 1 else 99.0)
                self._update(
                    job_id,
                    status="processing",
                    phase="Stream downloaded — preparing next step…",
                    progress=pct,
                    downloaded_bytes=int(downloaded),
                    downloaded_human=format_bytes(downloaded),
                    speed_human="—",
                    eta_human="—",
                    force_persist=True,
                )

        def postprocessor_hook(d: dict[str, Any]) -> None:
            if cancel_event.is_set():
                raise DownloadCancelled("Cancelled by user")
            with stream_lock:
                stream_state["in_postprocess"] = True
                stream_state["last_activity"] = time.monotonic()
            pp_status = d.get("status")
            pp_name = d.get("postprocessor") or ""
            if pp_status in ("started", "processing"):
                if "ExtractAudio" in pp_name:
                    phase = "Preparing audio…"
                elif "Merger" in pp_name:
                    phase = "Finalizing video & audio…"
                elif "EmbedSubtitle" in pp_name:
                    phase = "Adding subtitles…"
                elif "MoveFiles" in pp_name:
                    phase = "Saving video…"
                else:
                    phase = "Finalizing video…"
                self._update(
                    job_id,
                    status="processing",
                    phase=phase,
                    progress=99.2,
                    speed_human="—",
                    eta_human="—",
                    force_persist=True,
                )

        fmt_str, postprocessors, is_audio = self._build_format_selector(job["quality_id"])
        initial_frags = int(job.get("concurrent_fragments") or CONCURRENT_FRAGMENTS)
        is_trimmed = job.get("start_sec") is not None or job.get("end_sec") is not None
        merge_fmt = "mp4"

        def build_opts(
            frags: int,
            container: str,
            *,
            use_cookies: bool = True,
            cookiefile_override: Optional[Path] = None,
            extra_opts: Optional[dict[str, Any]] = None,
        ) -> dict[str, Any]:
            opts = _base_ydl_opts(
                cookies_browser=job.get("cookies_browser"),
                cookies_file_id=job.get("cookies_file_id"),
                logger=_SilentLogger(warnings, on_retry=notify_retry),
                concurrent_fragments=frags,
                use_cookies=use_cookies,
                cookiefile_override=cookiefile_override,
                use_pot=bool((extra_opts or {}).get("_use_pot", False)),
            )
            opts.update(
                {
                    "format": fmt_str,
                    "format_sort": ["res:2160", "fps:60", "hdr", "vbr", "acodec:m4a"],
                    "outtmpl": str(job_tmp / "%(title).110B [%(id)s].%(ext)s"),
                    "noplaylist": True,
                    "continuedl": True,
                    "overwrites": False,
                    "nopart": False,
                    "progress_hooks": [progress_hook],
                    "postprocessor_hooks": [postprocessor_hook],
                    "postprocessors": list(postprocessors or []),
                }
            )
            if extra_opts:
                if "extractor_args" in extra_opts:
                    opts["extractor_args"] = _merge_extractor_args(
                        opts.get("extractor_args") or {},
                        extra_opts["extractor_args"],
                    )
                for k, v in extra_opts.items():
                    if k not in ("extractor_args", "_use_pot", "_skip_js"):
                        opts[k] = v
            if not is_audio:
                opts["merge_output_format"] = container
            if job.get("embed_subtitles") and not is_audio:
                lang = (job.get("subtitle_lang") or "en").strip()
                opts["writesubtitles"] = True
                opts["writeautomaticsub"] = True
                opts["subtitleslangs"] = [lang, f"{lang}.*"]
                opts["postprocessors"].append({"key": "FFmpegEmbedSubtitle"})
            start_sec = job.get("start_sec")
            end_sec = job.get("end_sec")
            if start_sec is not None or end_sec is not None:
                s = float(start_sec) if start_sec is not None else 0.0
                e = float(end_sec) if end_sec is not None else float("inf")
                opts["download_ranges"] = download_range_func(None, [(s, e)])
                opts["force_keyframes_at_cuts"] = True
            return opts

        try:
            info = None
            cur_frags = initial_frags
            default_cookie = get_default_cookiefile()
            has_cookies = bool(job.get("cookies_file_id") or job.get("cookies_browser") or default_cookie is not None)
            if _is_youtube_url(job["url"]):
                dl_strategies = _youtube_strategies(
                    job["url"],
                    has_cookies=has_cookies,
                    preferred=job.get("client_strategy"),
                    for_inspect=False,
                )
            else:
                dl_strategies = [("default", job["url"], has_cookies, {})]
                if has_cookies:
                    dl_strategies.append(("default_nocookies", job["url"], False, {}))
            strat_idx = 0
            force_fallback_fmt = False
            max_iters = MAX_AUTO_RESUMES + len(dl_strategies)
            for attempt in range(max_iters):
                if cancel_event.is_set():
                    raise DownloadCancelled("Cancelled by user")

                stall_event.clear()
                with stream_lock:
                    stream_state["last_activity"] = time.monotonic()
                    stream_state["in_postprocess"] = False

                strat_label, target_url, use_cookies, extra_opts = dl_strategies[strat_idx]
                tmp_cookie: Optional[Path] = None
                try:
                    if use_cookies and not job.get("cookies_file_id") and not job.get("cookies_browser") and default_cookie is not None:
                        tmp_cookie = _make_temp_cookie_copy(default_cookie)
                    run_opts = build_opts(
                        cur_frags,
                        merge_fmt,
                        use_cookies=use_cookies,
                        cookiefile_override=tmp_cookie,
                        extra_opts=extra_opts,
                    )
                    if force_fallback_fmt:
                        run_opts["format"] = "bestvideo+bestaudio/best"
                    with yt_dlp.YoutubeDL(run_opts) as ydl:
                        info = ydl.extract_info(target_url, download=True)
                    break
                except DownloadCancelled:
                    raise
                except Exception as exc:
                    if cancel_event.is_set():
                        raise DownloadCancelled("Cancelled by user") from exc

                    msg_low = str(exc).lower()
                    if strat_idx + 1 < len(dl_strategies) and _should_try_fallback(str(exc)):
                        strat_idx += 1
                        print(
                            f"[dl fallback] {job_id}: {strat_label} failed ({str(exc)[:140]}), trying {dl_strategies[strat_idx][0]}",
                            file=sys.stderr,
                            flush=True,
                        )
                        self._update(
                            job_id,
                            status="starting",
                            phase="Trying alternate stream method…",
                            force_persist=True,
                        )
                        continue
                    if (
                        not is_audio
                        and not force_fallback_fmt
                        and ("requested format is not available" in msg_low or "no video formats found" in msg_low)
                        and attempt < MAX_AUTO_RESUMES
                    ):
                        force_fallback_fmt = True
                        self._update(
                            job_id,
                            status="starting",
                            phase="Adjusting format for best available stream…",
                            force_persist=True,
                        )
                        continue
                    is_stall = isinstance(exc, DownloadStalled) or stall_event.is_set()
                    is_rate_limit = any(k in msg_low for k in ("429", "503", "too many requests", "service unavailable"))
                    is_transient = is_stall or is_rate_limit or any(
                        k in msg_low
                        for k in (
                            "timed out",
                            "timeout",
                            "connection reset",
                            "connection aborted",
                            "remote end closed",
                            "incomplete read",
                            "broken pipe",
                            "ssl",
                            "temporarily unavailable",
                            "empty",
                            "no such file or directory",  # transient fragment race on resume
                            "403",  # expired signed URL on 5hr+ download — re-extract refreshes it!
                        )
                    )
                    is_merge_codec_err = (
                        not is_audio
                        and merge_fmt == "mp4"
                        and ("ffmpeg" in msg_low or "mux" in msg_low or "codec" in msg_low or "tag" in msg_low)
                    )

                    if is_merge_codec_err and attempt < MAX_AUTO_RESUMES:
                        merge_fmt = "mkv"
                        self._update(
                            job_id,
                            status="processing",
                            phase="Incompatible MP4 codec — switching to lossless MKV container…",
                            force_persist=True,
                        )
                        continue

                    if is_transient and attempt < MAX_AUTO_RESUMES:
                        _clean_zero_byte_fragments(job_tmp)
                        if (is_rate_limit or is_stall) and cur_frags > 4:
                            cur_frags = max(4, cur_frags // 2)
                        elif is_rate_limit and cur_frags > 2:
                            cur_frags = 2
                        wait_s = min(2.0 * (attempt + 1), 8.0)
                        reason = (
                            "Connection stalled"
                            if is_stall
                            else ("Rate limit detected" if is_rate_limit else "Network hiccup / URL expired")
                        )
                        self._update(
                            job_id,
                            status="downloading",
                            phase=f"{reason} — auto-resuming saved progress ({attempt + 1}/{MAX_AUTO_RESUMES}, {cur_frags}×)…",
                            concurrent_fragments=cur_frags,
                            force_persist=True,
                        )
                        time.sleep(wait_s)
                        continue
                    raise
                finally:
                    if tmp_cookie is not None:
                        tmp_cookie.unlink(missing_ok=True)

            if cancel_event.is_set():
                raise DownloadCancelled("Cancelled by user")

            # Update metadata if job was queued without prior inspect
            expected_dur = job.get("duration")
            if info:
                expected_dur = info.get("duration") or expected_dur
                self._update(
                    job_id,
                    title=info.get("title") or job.get("title"),
                    thumbnail=info.get("thumbnail") or job.get("thumbnail"),
                    uploader=info.get("uploader") or info.get("channel") or job.get("uploader"),
                    extractor=info.get("extractor_key") or job.get("extractor"),
                    duration=expected_dur,
                    duration_human=format_duration(expected_dur),
                )

            # Locate the finished media file in job_tmp reliably
            self._update(
                job_id,
                status="processing",
                phase="Checking video quality & completeness…",
                progress=96.0,
                speed_human="—",
                eta_human="—",
                force_persist=True,
            )
            media_file = self._find_output_file(job_tmp, info)
            if not media_file or not media_file.is_file():
                raise RuntimeError("Download finished, but the output media file could not be found.")

            # Verify file integrity & completeness before enhancement/saving!
            check = _verify_media_file(
                media_file,
                is_audio=is_audio,
                expected_duration=expected_dur,
                is_trimmed=is_trimmed,
            )

            # Automatic 4K 60fps clarity enhancement when best_4k60 mode is selected.
            # Skip software re-encoding in cloud mode (512MB RAM containers) to avoid OOM restarts.
            want_enhance = (
                (not IS_CLOUD_MODE)
                and (not is_audio)
                and (job.get("quality_id") in ("best_4k60", "enhance_4k60"))
            )
            if want_enhance:
                w = check.get("width") or 0
                h = check.get("height") or 0
                fps = check.get("fps") or 0
                needs_work = (w < 3800 and h < 3800) or (fps < 58.0)
                if needs_work:
                    with stream_lock:
                        stream_state["in_postprocess"] = True
                    self._update(
                        job_id,
                        status="processing",
                        phase="Enhancing clarity to 4K 60fps…",
                        progress=96.5,
                        speed_human="—",
                        eta_human="—",
                        force_persist=True,
                    )

                    def on_enhance_progress(pct: float, cur_s: float, total_s: float) -> None:
                        ui_pct = 96.5 + (pct / 100.0) * 3.2
                        self._update(
                            job_id,
                            status="processing",
                            phase=f"Enhancing clarity to 4K 60fps… ({pct:.0f}%)",
                            progress=round(min(99.7, ui_pct), 1),
                            eta_human=format_duration(max(0.0, total_s - cur_s)) if total_s > cur_s else "—",
                        )

                    media_file = _enhance_to_4k60(
                        media_file,
                        meta=check,
                        on_progress=on_enhance_progress,
                        cancel_event=cancel_event,
                        force=(job.get("quality_id") == "enhance_4k60"),
                    )
                    # Re-probe final enhanced output for exact resolution/fps badge
                    check = _verify_media_file(
                        media_file,
                        is_audio=False,
                        expected_duration=expected_dur,
                        is_trimmed=is_trimmed,
                    )

            # Atomically move into DOWNLOADS_DIR with unique readable filename
            dest = _unique_destination_path(media_file.name)
            shutil.move(str(media_file), str(dest))
            final_size = dest.stat().st_size

            # Cleanup temp directory now that output is safely moved & verified
            shutil.rmtree(job_tmp, ignore_errors=True)

            res_label = ""
            if not is_audio and check.get("height"):
                h_val = check["height"]
                w_val = check.get("width") or 0
                fps_val = int(round(check.get("fps") or 0))
                if max(w_val, h_val) >= 3800 or min(w_val, h_val) >= 2100:
                    res_label = "4K"
                elif max(w_val, h_val) >= 2500 or min(w_val, h_val) >= 1400:
                    res_label = "2K"
                else:
                    res_label = f"{min(w_val, h_val) if (w_val and h_val > w_val) else h_val}p"
                if fps_val >= 55:
                    res_label += " 60fps"
                res_label = f" · {res_label}"

            dur_badge = f" · {format_duration(check['duration'])}" if check.get("duration") else ""
            self._update(
                job_id,
                status="completed",
                phase=f"Saved & Verified ✓{res_label}{dur_badge}",
                progress=100.0,
                filename=dest.name,
                file_size_bytes=final_size,
                file_size_human=format_bytes(final_size),
                downloaded_bytes=final_size,
                total_bytes=final_size,
                downloaded_human=format_bytes(final_size),
                total_human=format_bytes(final_size),
                speed_bps=0,
                speed_human="—",
                eta_seconds=0,
                eta_human="0:00",
                file_exists=True,
                verified=bool(check.get("verified")),
                finished_at=time.time(),
                force_persist=True,
            )

        except DownloadCancelled:
            self._update(
                job_id,
                status="cancelled",
                phase="Cancelled — partial file kept for Resume",
                speed_human="—",
                eta_human="—",
                force_persist=True,
            )
        except Exception as exc:
            err_msg = translate_error(str(exc))
            self._update(
                job_id,
                status="failed",
                phase="Failed — click Resume / Retry to continue from saved bytes",
                error=err_msg,
                speed_human="—",
                eta_human="—",
                force_persist=True,
            )
        finally:
            stop_watchdog.set()
            _sleep_guard.release()

    @staticmethod
    def _find_output_file(job_tmp: Path, info: Optional[dict[str, Any]]) -> Optional[Path]:
        # First check yt-dlp's requested_downloads filepath if present
        if info:
            req = info.get("requested_downloads") or []
            for entry in req:
                fp = entry.get("filepath")
                if fp:
                    p = Path(fp)
                    if p.is_file() and not p.name.endswith((".part", ".ytdl", ".vtt", ".srt")):
                        return p

        # Fallback: pick largest non-temp file inside job_tmp
        ignored_suffixes = (".part", ".ytdl", ".temp", ".vtt", ".srt", ".ass", ".json", ".webp", ".jpg", ".png")
        candidates = [
            p for p in job_tmp.iterdir()
            if p.is_file() and not p.name.lower().endswith(ignored_suffixes)
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda p: p.stat().st_size, reverse=True)
        return candidates[0]


manager = DownloadManager()
