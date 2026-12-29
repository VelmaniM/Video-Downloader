# OmniDL — 4K 60fps Social Video Downloader

A clean FastAPI + `yt-dlp` web app for downloading videos and audio from YouTube, Instagram, TikTok, X/Twitter, Facebook, Reddit, Twitch, Vimeo, and 1,000+ supported sites.

## Features

- Modern web UI with real-time Server-Sent Events (SSE) progress updates
- Video & audio format picker (up to 4K 60fps Enhanced, 1080p, 720p, M4A, MP3 320k)
- Playlist preview & batch download support
- Speed profiles (`Turbo`, `Max Fiber`, `Balanced`, `Gentle`)
- Auto-reconnect & resume for long videos and post-live streams
- Automatic `ffmpeg` & JS runtime detection for `yt-dlp`

## Run Locally

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
./start.sh
```

Then open `http://127.0.0.1:8765`.

## Live Deployment (Vercel Frontend + Render Backend)

- **Frontend (Vercel):** https://omnidl-video-downloader.vercel.app
- **Backend (Render Docker API):** `https://omnidl-video-downloader.onrender.com` (health check: `/api/health`)

### Deploy Backend on Render (One-Click Blueprint)
1. Open: https://render.com/deploy?repo=https://github.com/VelmaniM/Video-Downloader
2. Click **Apply** — Render builds the included `Dockerfile` (`python:3.12-slim-trixie` + `ffmpeg` + `quickjs`) using `render.yaml`.
3. Once live, verify `https://omnidl-video-downloader.onrender.com/api/health` returns `{"ok": true, ...}`.
   - If Render assigns a different URL, update `static/config.js` with that URL and push to `main` (Vercel auto-redeploys).

### Docker
```bash
docker build -t omnidl .
docker run -p 8765:8765 omnidl
```

## License

© Velmani M. All rights reserved.
