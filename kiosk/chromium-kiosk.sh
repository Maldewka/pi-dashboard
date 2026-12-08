#!/bin/bash
# Launch Chromium/Chrome full-screen against the local dashboard.
set -euo pipefail

APPDIR="${APPDIR:-$(cd "$(dirname "$0")/.." && pwd)}"
CONFIG="${CONFIG:-$APPDIR/config.json}"
PORT="${PORT:-}"
URL="${URL:-}"

if [[ -z "$PORT" && -f "$CONFIG" ]]; then
  PORT="$(python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get('port',8080))" "$CONFIG" 2>/dev/null || true)"
fi
PORT="${PORT:-8080}"
URL="${URL:-http://127.0.0.1:${PORT}/}"

for i in $(seq 1 90); do
  if python3 -c "import urllib.request; urllib.request.urlopen('${URL}api/health', timeout=2)" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

BROWSER=""
for candidate in chromium chromium-browser google-chrome google-chrome-stable; do
  if command -v "$candidate" >/dev/null 2>&1; then
    BROWSER="$candidate"
    break
  fi
done
if [[ -z "$BROWSER" ]]; then
  echo "No Chromium/Chrome binary found. Install with: sudo apt install chromium" >&2
  exit 1
fi

# Avoid the "restore pages" / crashed-session bubble after a power cut.
for pref in "$HOME/.config/chromium/Default/Preferences" "$HOME/.config/chromium/Preferences" \
            "$HOME/.config/google-chrome/Default/Preferences"; do
  if [[ -f "$pref" ]]; then
    sed -i 's/"exited_cleanly":false/"exited_cleanly":true/' "$pref" || true
    sed -i 's/"exit_type":"Crashed"/"exit_type":"Normal"/' "$pref" || true
  fi
done

# Hide the cursor on X11; under Wayland the page itself hides it after idle.
if command -v unclutter >/dev/null 2>&1 && [[ -n "${DISPLAY:-}" ]]; then
  unclutter -idle 0.5 -root >/dev/null 2>&1 &
fi

exec "$BROWSER" \
  --kiosk \
  --noerrdialogs \
  --disable-infobars \
  --disable-session-crashed-bubble \
  --disable-restore-session-state \
  --disable-features=Translate,TranslateUI,MediaRouter \
  --no-first-run \
  --no-default-browser-check \
  --start-maximized \
  --start-fullscreen \
  --check-for-update-interval=31536000 \
  --enable-features=OverlayScrollbar \
  --autoplay-policy=no-user-gesture-required \
  --disable-pinch \
  --overscroll-history-navigation=0 \
  --password-store=basic \
  --user-data-dir="${HOME}/.config/pi-dashboard-chromium" \
  "$URL"
