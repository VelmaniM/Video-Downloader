FROM python:3.12-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8765 \
    MALLOC_ARENA_MAX=2 \
    POT_SERVER_URL=http://127.0.0.1:4416

# Install ffmpeg (media merging), quickjs (~15MB RAM JS runtime for yt-dlp EJS), and unzip
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    quickjs \
    curl \
    ca-certificates \
    unzip \
    && rm -rf /var/lib/apt/lists/*

# Install lightweight Rust bgutil-pot PO Token provider (~15MB RAM) to help YouTube extraction
ARG BGUTIL_VERSION=v0.8.1
RUN curl -fsSL "https://github.com/jim60105/bgutil-ytdlp-pot-provider-rs/releases/download/${BGUTIL_VERSION}/bgutil-pot-linux-x86_64" \
    -o /usr/local/bin/bgutil-pot \
    && chmod +x /usr/local/bin/bgutil-pot

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Install matching bgutil-ytdlp-pot-provider-rs Python plugin directly into site-packages
RUN curl -fsSL "https://github.com/jim60105/bgutil-ytdlp-pot-provider-rs/releases/download/${BGUTIL_VERSION}/bgutil-ytdlp-pot-provider-rs.zip" \
    -o /tmp/bgutil_plugin.zip \
    && SITE_DIR="$(python -c 'import site; print(site.getsitepackages()[0])')" \
    && unzip -o /tmp/bgutil_plugin.zip -d "${SITE_DIR}" \
    && rm -f /tmp/bgutil_plugin.zip \
    && python -c "import yt_dlp_plugins.extractor.getpot_bgutil_http; print('OK bgutil plugin installed')"

COPY app ./app
COPY static ./static
COPY start_cloud.sh ./start_cloud.sh
RUN chmod +x /app/start_cloud.sh && mkdir -p /app/downloads

EXPOSE 8765

CMD ["/app/start_cloud.sh"]
