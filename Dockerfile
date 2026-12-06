FROM denoland/deno:bin AS deno-bin

FROM python:3.13-slim-bookworm

LABEL org.opencontainers.image.source="https://github.com/yeronymus/downloader" \
      org.opencontainers.image.description="Hybrid Telegram media downloader bot (aiogram 3 + yt-dlp + gallery-dl + deno)"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HOME=/tmp \
    XDG_CACHE_HOME=/tmp/.cache \
    XDG_CONFIG_HOME=/tmp/.config \
    DENO_DIR=/tmp/.deno

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=deno-bin /deno /usr/local/bin/deno

RUN groupadd --gid 1000 botuser \
    && useradd --uid 1000 --gid 1000 --home-dir /tmp --no-create-home --shell /usr/sbin/nologin botuser

WORKDIR /app
COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY bot/ ./bot/

USER 1000:1000
CMD ["python", "-m", "bot.main"]
