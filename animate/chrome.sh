#!/bin/sh
# Headless Chrome for animation skills (see Dockerfile).
bin=$(ls -d /opt/chrome/chromium_headless_shell-*/chrome-*/chrome-headless-shell /opt/chrome/chromium-*/chrome-linux*/chrome 2>/dev/null | head -n 1)
[ -n "$bin" ] || { echo "chrome not installed" >&2; exit 1; }
exec "$bin" --no-sandbox --disable-dev-shm-usage --disable-gpu-sandbox --disable-gpu-watchdog \
  --disable-renderer-backgrounding --disable-background-timer-throttling "$@" \
  --use-angle=swiftshader --enable-unsafe-swiftshader
