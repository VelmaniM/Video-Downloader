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

## Deploy Live (Docker / Render / Railway)

Because this app requires a Python backend with `yt-dlp` and `ffmpeg`, GitHub Pages (static-only) cannot run it. Use a container host such as **Render**, **Railway**, or **Fly.io** with the included `Dockerfile` and `render.yaml`:

### Render (Blueprint)
1. Sign in at [render.com](https://render.com) with GitHub.
2. Click **New + → Blueprint** and select `VelmaniM/Video-Downloader`.
3. Click **Apply** — Render builds the included `Dockerfile` and gives you a live HTTPS URL.

### Docker
```bash
docker build -t omnidl .
docker run -p 8765:8765 omnidl
```

## License

© Velmani M. All rights reserved.
