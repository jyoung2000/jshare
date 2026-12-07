FROM python:3.12-slim-trixie

LABEL org.opencontainers.image.source="https://github.com/jyoung2000/jshare" \
      org.opencontainers.image.title="jShare" \
      org.opencontainers.image.description="Share NAS media as links that play inline in Discord and iMessage"

# Intel iGPU (VAAPI) drivers for hardware H.264 encoding. Set to false for a smaller image.
ARG INTEL_DRIVERS=true
# Japanese/Chinese/Korean fonts so anime titles render on poster cards and burned-in subs (~60 MB).
ARG CJK_FONTS=true

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MEDIA_DIR=/media \
    DATA_DIR=/data \
    CACHE_DIR=/cache

RUN set -eux; \
    extra=""; \
    if [ "$CJK_FONTS" = "true" ]; then extra="fonts-noto-cjk"; fi; \
    if [ "$INTEL_DRIVERS" = "true" ] && [ "$(dpkg --print-architecture)" = "amd64" ]; then \
      sed -i 's/^Components: main$/Components: main non-free non-free-firmware/' /etc/apt/sources.list.d/debian.sources; \
      extra="$extra intel-media-va-driver-non-free i965-va-driver vainfo"; \
    fi; \
    apt-get update; \
    apt-get install -y --no-install-recommends ffmpeg fontconfig fonts-dejavu-core tini; \
    if [ -n "$extra" ]; then \
      apt-get install -y --no-install-recommends $extra || echo "WARN: optional packages (VAAPI drivers / CJK fonts) not installed"; \
    fi; \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app

EXPOSE 8780 8781
VOLUME ["/data", "/cache"]

HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PUBLIC_PORT','8780'), timeout=4)" || exit 1

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "app.main"]
