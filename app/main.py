from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

import httpx
import yt_dlp
from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import (
    ALLOWED_ORIGINS,
    ALLOWED_ORIGIN_REGEX,
    COOKIES_DIR,
    DEFAULT_SPEED_PROFILE,
    DOWNLOADS_DIR,
    FFMPEG_PATH,
    FILE_RETENTION_SECONDS,
    IS_CLOUD_MODE,
    JS_RUNTIMES,
    POT_SERVER_URL,
    PROXY_URL,
    SPEED_PROFILES,
    STATIC_DIR,
    SUPPORTED_BROWSERS,
    format_bytes,
    get_cookie_diagnostics,
    get_default_cookiefile,
    get_disk_status,
    get_js_runtime_status,
    get_pot_status,
    is_safe_http_url,
)
from .downloader import _extract_youtube_id, _is_youtube_url, manager


UID_COOKIE_NAME = "omnidl_uid"
UID_HEADER_NAME = "X-OmniDL-Client-Id"


def _sanitize_uid(raw: Optional[str]) -> Optional[str]:
    uid = (raw or "").strip()
    if uid and uid.isalnum() and 8 <= len(uid) <= 64:
        return uid
    return None


async def _cleanup_loop() -> None:
    """Periodically sweep expired downloads & temp dirs in cloud mode."""
    while True:
        await asyncio.sleep(300)
        try:
            await asyncio.to_thread(manager.cleanup_expired, FILE_RETENTION_SECONDS)
        except Exception:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    manager.attach_loop(asyncio.get_running_loop())
    cleanup_task = asyncio.create_task(_cleanup_loop()) if IS_CLOUD_MODE else None
    try:
        yield
    finally:
        if cleanup_task is not None:
            cleanup_task.cancel()


app = FastAPI(title="Omni Video Downloader", version="1.0.0", lifespan=lifespan)


def _get_owner_id(request: Request) -> Optional[str]:
    if not IS_CLOUD_MODE:
        return None
    for candidate in (
        request.headers.get(UID_HEADER_NAME),
        request.query_params.get("uid"),
        request.cookies.get(UID_COOKIE_NAME),
    ):
        uid = _sanitize_uid(candidate)
        if uid:
            return uid
    return getattr(request.state, "omnidl_uid", None)


@app.middleware("http")
async def ensure_session_cookie(request: Request, call_next):
    valid = (
        _sanitize_uid(request.headers.get(UID_HEADER_NAME))
        or _sanitize_uid(request.query_params.get("uid"))
        or _sanitize_uid(request.cookies.get(UID_COOKIE_NAME))
    )
    new_uid = None
    if valid:
        request.state.omnidl_uid = valid
    else:
        new_uid = uuid.uuid4().hex
        request.state.omnidl_uid = new_uid
    response = await call_next(request)
    if new_uid and not request.url.path.startswith("/static/") and request.method != "OPTIONS":
        response.set_cookie(
            key=UID_COOKIE_NAME,
            value=new_uid,
            max_age=60 * 60 * 24 * 90,
            httponly=True,
            samesite="none" if IS_CLOUD_MODE else "lax",
            secure=IS_CLOUD_MODE,
        )
    return response


# Register CORS outermost so preflight OPTIONS and error responses include CORS headers
import inspect as _inspect

_cors_kwargs = dict(
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=ALLOWED_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "Content-Length", "Content-Range", "Accept-Ranges"],
)
if "allow_private_network" in _inspect.signature(CORSMiddleware.__init__).parameters:
    _cors_kwargs["allow_private_network"] = True
app.add_middleware(CORSMiddleware, **_cors_kwargs)


@app.middleware("http")
async def allow_private_network_access(request: Request, call_next):
    """Allow HTTPS Vercel/Render frontend to seamlessly connect to local 127.0.0.1 OmniDL in Chrome/Edge."""
    response = await call_next(request)
    if request.headers.get("access-control-request-private-network") == "true":
        response.headers["Access-Control-Allow-Private-Network"] = "true"
    if request.url.path in ("/", "/static/app.js", "/static/config.js", "/static/style.css"):
        response.headers["Cache-Control"] = "no-cache, max-age=0, must-revalidate"
    return response


class InspectRequest(BaseModel):
    url: str = Field(..., min_length=4, max_length=2048)
    cookies_browser: Optional[str] = None
    cookies_file_id: Optional[str] = None
    speed_profile: str = DEFAULT_SPEED_PROFILE
    debug: bool = False
    client_strategy: Optional[str] = None


class DownloadRequest(BaseModel):
    url: str = Field(..., min_length=4, max_length=2048)
    quality_id: str = "best_4k60"
    title: Optional[str] = None
    thumbnail: Optional[str] = None
    uploader: Optional[str] = None
    extractor: Optional[str] = None
    duration: Optional[float] = None
    embed_subtitles: bool = False
    subtitle_lang: str = "en"
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    cookies_browser: Optional[str] = None
    cookies_file_id: Optional[str] = None
    speed_profile: str = DEFAULT_SPEED_PROFILE
    client_strategy: Optional[str] = None


class BatchDownloadRequest(BaseModel):
    items: list[DownloadRequest] = Field(..., min_length=1, max_length=25)


@app.api_route("/api/health", methods=["GET", "HEAD"])
def health():
    disk = get_disk_status()
    return {
        "ok": True,
        "python": sys.version.split()[0],
        "yt_dlp": yt_dlp.version.__version__,
        "ffmpeg": bool(FFMPEG_PATH),
        "js_runtimes": list(JS_RUNTIMES.keys()),
        "js_runtime_details": get_js_runtime_status(),
        "downloads_dir": str(DOWNLOADS_DIR),
        "disk": disk,
        "free_human": format_bytes(disk["free_bytes"]),
        "supported_browsers": sorted(SUPPORTED_BROWSERS),
        "speed_profiles": SPEED_PROFILES,
        "default_speed_profile": DEFAULT_SPEED_PROFILE,
        "cookies_configured": get_default_cookiefile() is not None,
        "cookie_diagnostics": get_cookie_diagnostics(),
        "pot_provider": get_pot_status(),
        "proxy_configured": bool(PROXY_URL),
        "cloud_mode": IS_CLOUD_MODE,
    }


@app.post("/api/preview")
async def instant_preview(req: InspectRequest):
    """Ultra-fast metadata preview (~200ms) via oEmbed while full format extraction loads."""
    ok, clean_url_or_err = is_safe_http_url(req.url)
    if not ok:
        raise HTTPException(status_code=400, detail=clean_url_or_err)

    if _is_youtube_url(clean_url_or_err):
        vid = _extract_youtube_id(clean_url_or_err)
        if not vid:
            return {"ok": False}
        watch_url = f"https://www.youtube.com/watch?v={vid}"
        try:
            async with httpx.AsyncClient(timeout=4.0, follow_redirects=True) as client:
                resp = await client.get(
                    "https://www.youtube.com/oembed",
                    params={"url": watch_url, "format": "json"},
                )
            if resp.status_code == 200:
                d = resp.json()
                return {
                    "ok": True,
                    "id": vid,
                    "title": d.get("title") or "YouTube Video",
                    "uploader": d.get("author_name") or "YouTube Creator",
                    "extractor": "YouTube",
                    "thumbnail": d.get("thumbnail_url") or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                    "webpage_url": watch_url,
                }
        except Exception:
            pass
        return {
            "ok": True,
            "id": vid,
            "title": "Loading video details…",
            "uploader": "YouTube",
            "extractor": "YouTube",
            "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            "webpage_url": watch_url,
        }
    return {"ok": False}


@app.post("/api/inspect")
async def inspect_url(req: InspectRequest):
    ok, clean_url_or_err = is_safe_http_url(req.url)
    if not ok:
        raise HTTPException(status_code=400, detail=clean_url_or_err)

    try:
        data = await asyncio.to_thread(
            manager.inspect_url,
            clean_url_or_err,
            None if IS_CLOUD_MODE else req.cookies_browser,
            req.cookies_file_id,
            req.debug,
        )
        return data
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Unexpected error: {exc}") from exc


@app.post("/api/download")
def start_download(req: DownloadRequest, request: Request):
    ok, clean_url_or_err = is_safe_http_url(req.url)
    if not ok:
        raise HTTPException(status_code=400, detail=clean_url_or_err)

    try:
        job = manager.enqueue(
            url=clean_url_or_err,
            quality_id=req.quality_id,
            title=req.title,
            thumbnail=req.thumbnail,
            uploader=req.uploader,
            extractor=req.extractor,
            duration=req.duration,
            embed_subtitles=req.embed_subtitles,
            subtitle_lang=req.subtitle_lang,
            start_time=req.start_time,
            end_time=req.end_time,
            cookies_browser=None if IS_CLOUD_MODE else req.cookies_browser,
            cookies_file_id=req.cookies_file_id,
            speed_profile=req.speed_profile,
            client_strategy=req.client_strategy,
            owner_id=_get_owner_id(request),
        )
        return {"job": job}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/download/batch")
def start_batch_download(req: BatchDownloadRequest, request: Request):
    owner_id = _get_owner_id(request)
    created = []
    errors = []
    for item in req.items:
        ok, clean_url_or_err = is_safe_http_url(item.url)
        if not ok:
            errors.append({"url": item.url, "error": clean_url_or_err})
            continue
        try:
            job = manager.enqueue(
                url=clean_url_or_err,
                quality_id=item.quality_id,
                title=item.title,
                thumbnail=item.thumbnail,
                uploader=item.uploader,
                extractor=item.extractor,
                duration=item.duration,
                embed_subtitles=item.embed_subtitles,
                subtitle_lang=item.subtitle_lang,
                start_time=item.start_time,
                end_time=item.end_time,
                cookies_browser=None if IS_CLOUD_MODE else item.cookies_browser,
                cookies_file_id=item.cookies_file_id,
                speed_profile=item.speed_profile,
                owner_id=owner_id,
            )
            created.append(job)
        except ValueError as exc:
            errors.append({"url": item.url, "error": str(exc)})
    return {"jobs": created, "errors": errors}


@app.get("/api/jobs")
def list_jobs(request: Request):
    return {"jobs": manager.list_jobs(owner_id=_get_owner_id(request)), "disk": get_disk_status()}


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str, request: Request):
    try:
        return {"job": manager.cancel_job(job_id, owner_id=_get_owner_id(request))}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found.") from exc


@app.post("/api/jobs/{job_id}/retry")
def retry_job(job_id: str, request: Request):
    try:
        return {"job": manager.retry_job(job_id, owner_id=_get_owner_id(request))}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: str, request: Request, delete_file: bool = Query(default=False)):
    try:
        manager.delete_job(job_id, delete_file=delete_file, owner_id=_get_owner_id(request))
        return {"ok": True}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found.") from exc


@app.post("/api/jobs/clear-finished")
def clear_finished(request: Request):
    removed = manager.clear_finished(owner_id=_get_owner_id(request))
    return {"ok": True, "removed": removed}


@app.get("/api/files/{job_id}")
def serve_file(job_id: str, request: Request):
    """Stream completed video/audio straight from disk with HTTP Range support (handles 5hr+ files cleanly)."""
    job = manager.get_job(job_id, owner_id=_get_owner_id(request))
    if not job or not job.get("filename"):
        raise HTTPException(status_code=404, detail="File not found.")

    safe_name = Path(job["filename"]).name
    file_path = (DOWNLOADS_DIR / safe_name).resolve()
    if file_path.parent != DOWNLOADS_DIR.resolve() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="File no longer exists on disk.")

    return FileResponse(
        path=str(file_path),
        filename=safe_name,
        media_type="application/octet-stream",
        headers={"Cache-Control": "private, no-store"},
    )


@app.post("/api/files/{job_id}/reveal")
def reveal_file(job_id: str, request: Request):
    """Reveal the downloaded file in macOS Finder (local mode only)."""
    if IS_CLOUD_MODE:
        raise HTTPException(status_code=403, detail="Opening server folder is disabled in web mode.")
    job = manager.get_job(job_id, owner_id=_get_owner_id(request))
    if not job or not job.get("filename"):
        raise HTTPException(status_code=404, detail="File not found.")

    safe_name = Path(job["filename"]).name
    file_path = (DOWNLOADS_DIR / safe_name).resolve()
    if file_path.parent != DOWNLOADS_DIR.resolve() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="File no longer exists on disk.")

    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(file_path)])
        elif sys.platform.startswith("linux"):
            subprocess.Popen(["xdg-open", str(file_path.parent)])
        elif sys.platform == "win32":
            subprocess.Popen(["explorer", "/select,", str(file_path)])
        return {"ok": True}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Could not open folder: {exc}") from exc


@app.post("/api/open-downloads")
def open_downloads_folder():
    if IS_CLOUD_MODE:
        raise HTTPException(status_code=403, detail="Opening server folder is disabled in web mode.")
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(DOWNLOADS_DIR)])
        elif sys.platform.startswith("linux"):
            subprocess.Popen(["xdg-open", str(DOWNLOADS_DIR)])
        elif sys.platform == "win32":
            subprocess.Popen(["explorer", str(DOWNLOADS_DIR)])
        return {"ok": True, "path": str(DOWNLOADS_DIR)}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/cookies/upload")
async def upload_cookies(file: UploadFile = File(...)):
    """Upload a Netscape cookies.txt file for authenticated access to supported platforms."""
    if IS_CLOUD_MODE:
        raise HTTPException(status_code=403, detail="Cookie uploads are disabled in web mode.")
    content = await file.read(2 * 1024 * 1024 + 1)
    if not content:
        raise HTTPException(status_code=400, detail="Cookies file is empty.")
    if len(content) > 2 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Cookies file is too large (max 2 MB).")
    if b"\x00" in content[:4096]:
        raise HTTPException(status_code=400, detail="Please upload a plain-text Netscape cookies.txt file.")
    text_sample = content.decode("utf-8", errors="ignore")
    if "\t" not in text_sample and "netscape" not in text_sample.lower():
        raise HTTPException(
            status_code=400,
            detail="File doesn't look like a Netscape cookies.txt export.",
        )
    cookie_id = f"cookies_{uuid.uuid4().hex[:10]}.txt"
    dest = COOKIES_DIR / cookie_id
    dest.write_bytes(content)
    try:
        os.chmod(dest, 0o600)
    except OSError:
        pass
    return {"ok": True, "cookies_file_id": cookie_id, "name": file.filename or "cookies.txt"}


@app.delete("/api/cookies/{cookies_file_id}")
def delete_cookies(cookies_file_id: str):
    """Delete a previously uploaded cookies file from the server."""
    if IS_CLOUD_MODE:
        raise HTTPException(status_code=403, detail="Cookie management is disabled in web mode.")
    safe_name = Path(cookies_file_id).name
    if not safe_name.startswith("cookies_") or not safe_name.endswith(".txt"):
        raise HTTPException(status_code=400, detail="Invalid cookies file ID.")
    target = (COOKIES_DIR / safe_name).resolve()
    if target.parent != COOKIES_DIR.resolve():
        raise HTTPException(status_code=400, detail="Invalid cookies file ID.")
    if target.is_file():
        target.unlink()
    return {"ok": True}


@app.get("/api/thumbnail")
async def proxy_thumbnail(url: str = Query(..., max_length=2048)):
    """Proxy external social media thumbnails so hotlink-protected CDNs render cleanly."""
    ok, clean_url = is_safe_http_url(url)
    if not ok:
        raise HTTPException(status_code=400, detail="Invalid thumbnail URL.")

    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=10.0) as client:
            resp = await client.get(
                clean_url,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
                    )
                },
            )
            if resp.status_code >= 400:
                raise HTTPException(status_code=404, detail="Thumbnail unavailable.")
            ctype = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()
            if not ctype.startswith("image/"):
                raise HTTPException(status_code=400, detail="Not an image.")
            if len(resp.content) > 8 * 1024 * 1024:
                raise HTTPException(status_code=413, detail="Thumbnail too large.")
            return Response(
                content=resp.content,
                media_type=ctype,
                headers={"Cache-Control": "public, max-age=3600"},
            )
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=404, detail="Could not load thumbnail.")


@app.get("/api/events")
async def sse_events(request: Request):
    """Real-time Server-Sent Events stream scoped to the current user session."""
    owner_id = _get_owner_id(request)
    queue = manager.subscribe(owner_id=owner_id)

    async def event_stream():
        try:
            init_payload = json.dumps(
                {"type": "init", "jobs": manager.list_jobs(owner_id=owner_id), "disk": get_disk_status()},
                ensure_ascii=False,
            )
            yield f"data: {init_payload}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"data: {msg}\n\n"
                except asyncio.TimeoutError:
                    # Keepalive heartbeat
                    yield ": ping\n\n"
        finally:
            manager.unsubscribe(queue)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# Mount static frontend cleanly at root
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.api_route("/", methods=["GET", "HEAD"])
def serve_index():
    return FileResponse(str(STATIC_DIR / "index.html"))
