# Headful Chromium for manual captcha solving.
#   6080 - noVNC web client (open it from the phone, password = VNC_PASSWORD)
#   9223 - Chrome DevTools Protocol for the bot (keep it on the internal network)
FROM debian:bookworm-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        chromium \
        xvfb \
        x11vnc \
        novnc \
        websockify \
        socat \
        fonts-liberation \
        fonts-dejavu-core \
        fonts-noto-color-emoji \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 1000 browser \
    && mkdir -p /data && chown browser:browser /data

COPY --chmod=755 entrypoint.sh /entrypoint.sh

USER browser
ENV DISPLAY=:99 \
    SCREEN_SIZE=1280x900x24 \
    START_URL=about:blank

VOLUME /data
EXPOSE 6080 9223

ENTRYPOINT ["/entrypoint.sh"]
