#!/bin/sh
set -eu

if [ -z "${VNC_PASSWORD:-}" ]; then
    echo "VNC_PASSWORD is required: noVNC gives full control of the browser" >&2
    exit 1
fi

# Stale lock files from an unclean shutdown keep Xvfb and Chromium from starting.
rm -f /tmp/.X99-lock /data/profile/SingletonLock /data/profile/SingletonSocket /data/profile/SingletonCookie

Xvfb :99 -screen 0 "$SCREEN_SIZE" -nolisten tcp &
for _ in $(seq 50); do
    [ -e /tmp/.X11-unix/X99 ] && break
    sleep 0.2
done

mkdir -p "$HOME/.vnc"
x11vnc -storepasswd "$VNC_PASSWORD" "$HOME/.vnc/passwd" >/dev/null
x11vnc -display :99 -rfbauth "$HOME/.vnc/passwd" -rfbport 5900 -localhost \
    -forever -shared -quiet -noxdamage &

websockify --web /usr/share/novnc 6080 localhost:5900 &

# Chromium only listens for DevTools on loopback; expose it to the bot's network.
socat TCP-LISTEN:9223,fork,reuseaddr TCP:127.0.0.1:9222 &

# No window manager, so size the window to the screen instead of maximizing.
WIDTH=$(echo "$SCREEN_SIZE" | cut -dx -f1)
HEIGHT=$(echo "$SCREEN_SIZE" | cut -dx -f2)

# Restart Chromium if someone closes its window over noVNC.
while true; do
    chromium \
        --no-sandbox \
        --no-first-run \
        --no-default-browser-check \
        --disable-dev-shm-usage \
        --password-store=basic \
        --disable-backgrounding-occluded-windows \
        --disable-renderer-backgrounding \
        --disable-background-timer-throttling \
        --hide-crash-restore-bubble \
        --user-data-dir=/data/profile \
        --remote-debugging-port=9222 \
        --window-position=0,0 \
        --window-size="$WIDTH,$HEIGHT" \
        --lang=ru-RU \
        "$START_URL" || true
    sleep 2
done
