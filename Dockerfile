FROM python:3.12-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8765 \
    MALLOC_ARENA_MAX=2

# Install ffmpeg (media merging) and quickjs (lightweight ~15MB RAM JS runtime for yt-dlp EJS)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    quickjs \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY static ./static

RUN mkdir -p /app/downloads

EXPOSE 8765

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8765} --log-level info"]
