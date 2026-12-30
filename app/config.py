from __future__ import annotations

import base64
import ipaddress
import os
import shutil
import socket
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

# Base paths
BASE_DIR = Path(__file__).resolve().parent.parent
DOWNLOADS_DIR = BASE_DIR / "downloads"
TEMP_DIR = DOWNLOADS_DIR / ".tmp"
COOKIES_DIR = DOWNLOADS_DIR / ".cookies"
YTDLP_CACHE_DIR = Path(os.environ.get("YTDLP_CACHE_DIR", str(DOWNLOADS_DIR / ".cache")))
JOBS_FILE = DOWNLOADS_DIR / ".jobs.json"
STATIC_DIR = BASE_DIR / "static"

for _d in (DOWNLOADS_DIR, TEMP_DIR, COOKIES_DIR, YTDLP_CACHE_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def init_ffmpeg_paths() -> tuple[Optional[str], Optional[str]]:
    """Ensure ffmpeg/ffprobe binaries are on PATH; skip static-ffmpeg if system binaries exist."""
    ffmpeg_path = shutil.which("ffmpeg")
    ffprobe_path = shutil.which("ffprobe")
    if not ffmpeg_path or not ffprobe_path:
        try:
            import static_ffmpeg

            static_ffmpeg.add_paths()
        except Exception:
            pass
        ffmpeg_path = shutil.which("ffmpeg")
        ffprobe_path = shutil.which("ffprobe")
    return ffmpeg_path, ffprobe_path


FFMPEG_PATH, FFPROBE_PATH = init_ffmpeg_paths()


def detect_js_runtimes() -> dict[str, dict[str, str]]:
    """Detect supported JS runtimes (quickjs / deno / node / bun) for yt-dlp EJS."""
    runtimes: dict[str, dict[str, str]] = {}

    candidate_bins = {
        "quickjs": [
            shutil.which("qjs"),
            "/usr/bin/qjs",
            "/usr/local/bin/qjs",
        ],
        "deno": [
            shutil.which("deno"),
            "/usr/local/bin/deno",
            "/root/.deno/bin/deno",
            str(Path.home() / ".deno" / "bin" / "deno"),
        ],
        "node": [
            shutil.which("node"),
            "/usr/local/bin/node",
            "/opt/homebrew/bin/node",
            str(Path.home() / ".local" / "node" / "bin" / "node"),
        ],
        "bun": [
            shutil.which("bun"),
            "/usr/local/bin/bun",
            str(Path.home() / ".bun" / "bin" / "bun"),
        ],
    }

    for name, paths in candidate_bins.items():
        for p in paths:
            if p and os.path.isfile(p) and os.access(p, os.X_OK):
                runtimes[name] = {"path": p}
                break

    return runtimes


def get_js_runtime_status() -> dict[str, Any]:
    """Return actual yt-dlp compatibility status for detected JS runtimes."""
    try:
        from yt_dlp.utils._jsruntime import BunJsRuntime, DenoJsRuntime, NodeJsRuntime, QuickJsRuntime

        classes = {
            "quickjs": QuickJsRuntime,
            "deno": DenoJsRuntime,
            "node": NodeJsRuntime,
            "bun": BunJsRuntime,
        }
        details: dict[str, Any] = {}
        for name, cfg in JS_RUNTIMES.items():
            cls = classes.get(name)
            if not cls:
                continue
            info = cls(cfg["path"]).info
            if info:
                details[name] = {
                    "path": info.path,
                    "version": info.version,
                    "supported": bool(info.supported),
                }
        return details
    except Exception:
        return {}


JS_RUNTIMES = detect_js_runtimes()

IS_CLOUD_MODE = (
    os.environ.get("OMNIDL_CLOUD_MODE", "").strip().lower() in ("1", "true", "yes")
    or os.environ.get("RENDER", "").strip().lower() in ("1", "true", "yes")
    or bool(os.environ.get("RAILWAY_ENVIRONMENT", "").strip())
)
FILE_RETENTION_SECONDS = max(300, int(os.environ.get("FILE_RETENTION_SECONDS", "1800")))
ENV_COOKIE_FILE = COOKIES_DIR / ".env_cookies.txt"
PROXY_URL: Optional[str] = os.environ.get("YTDLP_PROXY", "").strip() or None
FORCE_IPV4: bool = os.environ.get("YTDLP_FORCE_IPV4", "1").strip().lower() in ("1", "true", "yes")
POT_SERVER_URL: str = os.environ.get("POT_SERVER_URL", "http://127.0.0.1:4416").strip().rstrip("/")

# Cross-origin allowlist for split frontend (Vercel) -> backend (Render) hosting
_raw_origins = os.environ.get("ALLOWED_ORIGINS", "").strip()
ALLOWED_ORIGINS: list[str] = [o.strip().rstrip("/") for o in _raw_origins.split(",") if o.strip()]
ALLOWED_ORIGIN_REGEX: str = os.environ.get(
    "ALLOWED_ORIGIN_REGEX",
    r"^https://([a-z0-9-]+\.)*(vercel\.app|onrender\.com)$|^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
).strip()

# Concurrency & resilience defaults (tuned down on cloud free tiers to prevent OOM restarts)
MAX_CONCURRENT_DOWNLOADS = 1 if IS_CLOUD_MODE else 2
# Note: Do NOT set http_chunk_size globally — YouTube's DASH/post-live segment CDN
# hangs/times out when Range headers are forced onto small segment requests.
SPEED_PROFILES: dict[str, int] = {
    "max": 12 if IS_CLOUD_MODE else 24,
    "turbo": 8 if IS_CLOUD_MODE else 16,
    "balanced": 4 if IS_CLOUD_MODE else 8,
    "gentle": 2,
}
DEFAULT_SPEED_PROFILE = "turbo"
CONCURRENT_FRAGMENTS = SPEED_PROFILES[DEFAULT_SPEED_PROFILE]
DOWNLOAD_BUFFER_SIZE = (256 * 1024) if IS_CLOUD_MODE else (1024 * 1024)
STALL_TIMEOUT_SECONDS = 25          # Auto-reconnect & resume if zero bytes arrive for 25s
MAX_AUTO_RESUMES = 6                # Automatic stall/drop/rate-limit resume attempts per job
MIN_FREE_DISK_BYTES = 512 * 1024 * 1024  # Require at least 512 MB free before starting
SUPPORTED_BROWSERS = {"chrome", "safari", "firefox", "brave", "edge", "chromium", "opera"}


def _normalize_cookie_bytes(raw: bytes) -> bytes:
    """Normalize line endings, escaped newlines, and ensure Netscape header."""
    text = raw.decode("utf-8", errors="ignore").replace("\r\n", "\n").replace("\r", "\n")
    # Handle env vars pasted with literal \n or \t escapes
    if "\n" not in text and "\\n" in text:
        text = text.replace("\\n", "\n").replace("\\t", "\t")
    lines = text.splitlines()
    # Drop wrapping quotes if user pasted quotes around the value
    if len(lines) == 1 and lines[0].startswith(("'", '"')) and lines[0].endswith(("'", '"')):
        lines = [lines[0][1:-1]]
    cleaned = "\n".join(lines).strip()
    if cleaned and not cleaned.lower().startswith("# netscape http cookie file"):
        cleaned = "# Netscape HTTP Cookie File\n" + cleaned
    return (cleaned + "\n").encode("utf-8") if cleaned else b""


def _decode_b64_cookies(b64_val: str) -> Optional[bytes]:
    compact = "".join(b64_val.split())
    if not compact:
        return None
    pad = (-len(compact)) % 4
    if pad:
        compact += "=" * pad
    try:
        return base64.b64decode(compact, validate=False)
    except Exception:
        return None


def _get_default_cookie_source() -> tuple[Optional[Path], Optional[str]]:
    """Return (cookiefile_path, source_name) where source_name is 'path' | 'b64' | 'content'."""
    env_path = os.environ.get("YTDLP_COOKIES_PATH", "").strip()
    if env_path:
        p = Path(env_path).expanduser()
        if p.is_file():
            return p, "path"

    raw_bytes: Optional[bytes] = None
    source: Optional[str] = None
    b64_val = os.environ.get("YTDLP_COOKIES_B64", "").strip()
    if b64_val:
        decoded = _decode_b64_cookies(b64_val)
        if decoded:
            raw_bytes = _normalize_cookie_bytes(decoded)
            source = "b64"
    elif os.environ.get("YTDLP_COOKIES_CONTENT", "").strip():
        raw_bytes = _normalize_cookie_bytes(os.environ["YTDLP_COOKIES_CONTENT"].encode("utf-8"))
        source = "content"

    if raw_bytes:
        try:
            if not ENV_COOKIE_FILE.is_file() or ENV_COOKIE_FILE.read_bytes() != raw_bytes:
                ENV_COOKIE_FILE.write_bytes(raw_bytes)
                try:
                    os.chmod(ENV_COOKIE_FILE, 0o600)
                except OSError:
                    pass
            return ENV_COOKIE_FILE, source
        except OSError:
            return None, None

    return None, None


def get_default_cookiefile() -> Optional[Path]:
    """Return a configured default Netscape cookies.txt path from env vars, if present."""
    path, _ = _get_default_cookie_source()
    return path


def get_cookie_diagnostics() -> dict[str, Any]:
    """Return non-sensitive metadata about server-configured cookies (never reveals values)."""
    import time

    path, source = _get_default_cookie_source()
    diag: dict[str, Any] = {
        "configured": path is not None,
        "source": source,
        "valid_netscape": False,
        "youtube_cookies": 0,
        "has_auth_cookie": False,
        "expired_auth": False,
    }
    if path is None:
        return diag
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return diag

    now = time.time()
    tab_lines = 0
    auth_names = {"SID", "SAPISID", "__Secure-1PSID", "__Secure-3PSID", "LOGIN_INFO"}
    auth_found = 0
    auth_expired = 0
    for line in text.splitlines():
        s = line.strip()
        if not s or (s.startswith("#") and not s.startswith("#HttpOnly_")):
            continue
        if s.startswith("#HttpOnly_"):
            s = s[len("#HttpOnly_"):]
        parts = s.split("\t")
        if len(parts) < 7:
            continue
        tab_lines += 1
        domain = parts[0].lower()
        try:
            exp = float(parts[4])
        except ValueError:
            exp = 0.0
        name = parts[5]
        if "youtube.com" in domain or "youtu.be" in domain or "google.com" in domain:
            if "youtube.com" in domain:
                diag["youtube_cookies"] += 1
            if name in auth_names:
                auth_found += 1
                if exp > 0 and exp < now:
                    auth_expired += 1

    diag["valid_netscape"] = tab_lines > 0
    diag["has_auth_cookie"] = auth_found > 0
    diag["expired_auth"] = auth_found > 0 and auth_expired == auth_found
    return diag


def get_pot_status() -> dict[str, Any]:
    """Check whether the local bgutil-pot Rust PO token server is installed and reachable."""
    import urllib.request

    binary_ok = shutil.which("bgutil-pot") is not None
    plugin_ok = False
    try:
        import importlib.util

        plugin_ok = importlib.util.find_spec("yt_dlp_plugins.extractor.getpot_bgutil_http") is not None
    except Exception:
        plugin_ok = False

    server_up = False
    if POT_SERVER_URL:
        try:
            with urllib.request.urlopen(f"{POT_SERVER_URL}/ping", timeout=1.5) as resp:
                server_up = resp.status == 200
        except Exception:
            server_up = False

    return {
        "binary": binary_ok,
        "plugin": plugin_ok,
        "server_up": server_up,
        "url": POT_SERVER_URL if server_up else None,
    }


def get_disk_status() -> dict[str, int | float]:
    """Return disk space metrics for the downloads directory."""
    usage = shutil.disk_usage(DOWNLOADS_DIR)
    return {
        "total_bytes": usage.total,
        "used_bytes": usage.used,
        "free_bytes": usage.free,
        "free_gb": round(usage.free / (1024 ** 3), 2),
    }


def is_safe_http_url(raw_url: str) -> tuple[bool, str]:
    """Validate that a URL is well-formed http(s) and does not point to private/local hosts."""
    if not raw_url or not isinstance(raw_url, str):
        return False, "Please paste a valid video URL."

    url = raw_url.strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False, "Only http:// and https:// URLs are supported."
    if not parsed.netloc or not parsed.hostname:
        return False, "The URL is missing a valid domain name."

    host = parsed.hostname.strip().lower()
    if host in ("localhost", "0.0.0.0", "127.0.0.1", "::1") or host.endswith(".local"):
        return False, "Local or internal network URLs are not allowed."

    # Check literal IPs
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False, "Private or internal IP addresses are not allowed."
    except ValueError:
        # Not a literal IP; resolve cautiously for SSRF protection
        try:
            addr_info = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            for entry in addr_info:
                ip = ipaddress.ip_address(entry[4][0])
                if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                    return False, "This domain resolves to a private network address."
        except socket.gaierror:
            # DNS might fail transiently or require proxy; let yt-dlp report nicely if unreachable
            pass

    return True, url


def format_bytes(num: Optional[float]) -> str:
    if not num or num <= 0:
        return "—"
    units = ["B", "KB", "MB", "GB", "TB"]
    val = float(num)
    for unit in units:
        if val < 1024.0 or unit == units[-1]:
            return f"{val:.1f} {unit}" if unit not in ("B", "KB") else f"{val:.0f} {unit}"
        val /= 1024.0
    return f"{val:.1f} TB"


def format_duration(seconds: Optional[float]) -> str:
    if seconds is None or seconds < 0:
        return "—"
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:d}:{s:02d}"


def parse_timestamp(value: Optional[str]) -> Optional[float]:
    """Parse HH:MM:SS, MM:SS, or raw seconds into float seconds."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if ":" in raw:
        parts = raw.split(":")
        if len(parts) > 3:
            raise ValueError(f"Invalid timestamp format: '{raw}'. Use HH:MM:SS or MM:SS.")
        try:
            nums = [float(p) for p in parts]
        except ValueError as exc:
            raise ValueError(f"Invalid timestamp '{raw}'. Use numbers like 01:15:00.") from exc
        if any(n < 0 for n in nums):
            raise ValueError("Timestamps cannot be negative.")
        if len(nums) == 3:
            return nums[0] * 3600 + nums[1] * 60 + nums[2]
        return nums[0] * 60 + nums[1]
    try:
        secs = float(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid timestamp '{raw}'. Use HH:MM:SS, MM:SS, or seconds.") from exc
    if secs < 0:
        raise ValueError("Timestamps cannot be negative.")
    return secs
