FROM debian:bookworm-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates chromium ffmpeg fonts-liberation fonts-noto-color-emoji \
    novnc openbox pulseaudio pulseaudio-utils python3 python3-venv x11vnc xauth xvfb \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home --shell /usr/sbin/nologin doomtogether

WORKDIR /app
COPY requirements.txt .
RUN python3 -m venv /opt/doomtogether \
    && /opt/doomtogether/bin/pip install --no-cache-dir -r requirements.txt
COPY entrypoint.sh app.py feeds.py media.py room.py ./
COPY static ./static

ENV PYTHONUNBUFFERED=1
CMD ["/bin/sh", "/app/entrypoint.sh"]
