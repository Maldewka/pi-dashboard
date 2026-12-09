#!/bin/bash
# Install Pi Dashboard as a systemd service and autostart Chromium in kiosk mode.
# Run from the project directory, on the Raspberry Pi, as the user who will
# sit at the desktop (sudo is used only where needed).
set -euo pipefail

APPDIR="$(cd "$(dirname "$0")" && pwd)"
USER_NAME="${SUDO_USER:-$USER}"
if [[ -z "$USER_NAME" || "$USER_NAME" == "root" ]]; then
  USER_NAME="$(id -un)"
fi
if [[ "$USER_NAME" == "root" ]]; then
  echo "Please run this script as the desktop user (or via sudo from that user)," >&2
  echo "not as a raw root login. Raspberry Pi OS no longer has a default 'pi' user." >&2
  exit 1
fi
HOME_DIR="$(getent passwd "$USER_NAME" | cut -d: -f6)"
GROUP_NAME="$(id -gn "$USER_NAME")"
PYTHON="$(command -v python3)"
SERVICE_SRC="$APPDIR/systemd/pi-dashboard.service"
SERVICE_DST="/etc/systemd/system/pi-dashboard.service"

usage() {
  cat <<EOF
Usage: $0 [--no-kiosk] [--no-service] [--uninstall]

Installs the dashboard server as a systemd service and (unless --no-kiosk)
configures the desktop to open Chromium full-screen on boot.

Also installs the one-click updater used by the Settings page ("Check for
updates"): a root-owned helper, a sudoers drop-in that allows exactly three
helper commands, and an on-demand update unit. Nothing updates by itself.

Also installs a weekday 9:30 AM America/New_York greenline-trigger timer,
but does not enable it. The trigger stays off until you add
/etc/greenline/secret, set greenline_trigger.enabled in config or Settings,
and run: sudo systemctl enable --now greenline-trigger.timer

Options:
  --no-kiosk     Only install the systemd service (and the disabled trigger units)
  --no-service   Only configure kiosk autostart (you will start the server yourself)
  --uninstall    Remove the service, trigger units, and autostart lines this script added
EOF
}

DO_KIOSK=1
DO_SERVICE=1
UNINSTALL=0
for arg in "$@"; do
  case "$arg" in
    --no-kiosk) DO_KIOSK=0 ;;
    --no-service) DO_SERVICE=0 ;;
    --uninstall) UNINSTALL=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $arg" >&2; usage; exit 1 ;;
  esac
done

need_sudo() {
  if [[ "$(id -u)" -eq 0 ]]; then
    "$@"
  else
    sudo "$@"
  fi
}

HELPER_DST="/usr/local/sbin/pi-dashboard-update-helper"
SUDOERS_DST="/etc/sudoers.d/pi-dashboard-update"
UPDATER_CONF_DIR="/etc/pi-dashboard"

install_updater() {
  echo "Installing the one-click updater helper…"
  if [[ ! "$APPDIR" =~ ^/[A-Za-z0-9_./+-]+$ || ! "$USER_NAME" =~ ^[a-z_][a-z0-9_-]*$ || ! "$PYTHON" =~ ^/[A-Za-z0-9_./+-]+$ ]]; then
    echo "Skipping the updater: the app path, user name or python path has characters the helper does not accept."
    return 0
  fi
  if ! command -v visudo >/dev/null 2>&1; then
    echo "Skipping the updater: visudo is not available to validate the sudoers rule."
    return 0
  fi
  local conf sudoers unit tmp_unit
  conf="$(mktemp)"
  printf 'APPDIR=%s\nUSER=%s\nGROUP=%s\nPYTHON=%s\n' "$APPDIR" "$USER_NAME" "$GROUP_NAME" "$PYTHON" > "$conf"
  need_sudo install -d -m 755 -o root -g root "$UPDATER_CONF_DIR"
  need_sudo install -m 644 -o root -g root "$conf" "$UPDATER_CONF_DIR/updater.conf"
  rm -f "$conf"
  # A root-owned copy, not a symlink into the user-writable app folder.
  need_sudo install -m 755 -o root -g root "$APPDIR/bin/pi-dashboard-update-helper" "$HELPER_DST"
  unit=pi-dashboard-update.service
  tmp_unit="$(mktemp)"
  sed \
    -e "s|__USER__|$USER_NAME|g" \
    -e "s|__GROUP__|$GROUP_NAME|g" \
    -e "s|__APPDIR__|$APPDIR|g" \
    -e "s|__PYTHON__|$PYTHON|g" \
    "$APPDIR/systemd/$unit" > "$tmp_unit"
  need_sudo install -m 644 -o root -g root "$tmp_unit" "/etc/systemd/system/$unit"
  rm -f "$tmp_unit"
  need_sudo systemctl daemon-reload
  # Exactly three command lines, no wildcards, no general sudo.
  sudoers="$(mktemp)"
  {
    echo "# Pi Dashboard one-click updates: these three helper commands only."
    echo "$USER_NAME ALL=(root) NOPASSWD: $HELPER_DST start-update, $HELPER_DST restart, $HELPER_DST refresh-units"
  } > "$sudoers"
  if need_sudo visudo -cf "$sudoers" >/dev/null; then
    need_sudo install -m 440 -o root -g root "$sudoers" "$SUDOERS_DST"
    echo "Updater ready: Settings → Software update → Check for updates."
  else
    echo "The generated sudoers rule failed validation; one-click updates are NOT enabled." >&2
  fi
  rm -f "$sudoers"
}

uninstall() {
  echo "Removing Pi Dashboard autostart and service…"
  need_sudo systemctl disable --now greenline-trigger.timer 2>/dev/null || true
  need_sudo systemctl disable --now greenline-trigger.service 2>/dev/null || true
  need_sudo rm -f /etc/systemd/system/greenline-trigger.timer /etc/systemd/system/greenline-trigger.service
  need_sudo rm -f /usr/local/sbin/greenline-trigger
  need_sudo systemctl stop pi-dashboard-update.service 2>/dev/null || true
  need_sudo rm -f /etc/systemd/system/pi-dashboard-update.service
  need_sudo rm -f /etc/sudoers.d/pi-dashboard-update /usr/local/sbin/pi-dashboard-update-helper
  need_sudo rm -rf /etc/pi-dashboard
  if [[ -f "$SERVICE_DST" ]]; then
    need_sudo systemctl disable --now pi-dashboard.service 2>/dev/null || true
    need_sudo rm -f "$SERVICE_DST"
  fi
  need_sudo systemctl daemon-reload
  local labwc="$HOME_DIR/.config/labwc/autostart"
  if [[ -f "$labwc" ]]; then
    # shellcheck disable=SC2016
    sed -i '\|/kiosk/chromium-kiosk.sh|d' "$labwc" || true
  fi
  local wf="$HOME_DIR/.config/wayfire.ini"
  if [[ -f "$wf" ]]; then
    sed -i '/^pi_dashboard/d' "$wf" || true
  fi
  for auto in \
      "$HOME_DIR/.config/lxsession/LXDE-pi/autostart" \
      "$HOME_DIR/.config/lxsession/LXDE/autostart" \
      "$HOME_DIR/.config/autostart/pi-dashboard-kiosk.desktop"
  do
    if [[ -f "$auto" ]]; then
      if [[ "$auto" == *.desktop ]]; then
        rm -f "$auto"
      else
        sed -i '\|/kiosk/chromium-kiosk.sh|d' "$auto" || true
        sed -i '\|unclutter -idle|d' "$auto" || true
      fi
    fi
  done
  echo "Uninstall complete. Project files in $APPDIR were left in place."
  exit 0
}

if [[ "$UNINSTALL" -eq 1 ]]; then
  uninstall
fi

chmod +x "$APPDIR/server.py" "$APPDIR/updater.py" "$APPDIR/kiosk/chromium-kiosk.sh" "$APPDIR/install.sh" \
  "$APPDIR/bin/greenline-trigger" "$APPDIR/bin/pi-dashboard-update-helper"

# A fresh install (for example from a release zip) has no config.json yet.
if [[ ! -f "$APPDIR/config.json" && -f "$APPDIR/config.example.json" ]]; then
  cp "$APPDIR/config.example.json" "$APPDIR/config.json"
  chown "$USER_NAME:$GROUP_NAME" "$APPDIR/config.json" 2>/dev/null || true
  echo "Created config.json from config.example.json"
fi

if [[ "$DO_SERVICE" -eq 1 ]]; then
  echo "Installing systemd service as $USER_NAME (app dir: $APPDIR)…"
  tmp="$(mktemp)"
  sed \
    -e "s|__USER__|$USER_NAME|g" \
    -e "s|__GROUP__|$GROUP_NAME|g" \
    -e "s|__APPDIR__|$APPDIR|g" \
    -e "s|__PYTHON__|$PYTHON|g" \
    "$SERVICE_SRC" > "$tmp"
  need_sudo mv "$tmp" "$SERVICE_DST"
  need_sudo chmod 644 "$SERVICE_DST"
  need_sudo systemctl daemon-reload
  need_sudo systemctl enable --now pi-dashboard.service
  echo "Service enabled. Check with: systemctl status pi-dashboard"

  echo "Installing greenline-trigger units (timer left disabled)…"
  for unit in greenline-trigger.service greenline-trigger.timer; do
    tmp_unit="$(mktemp)"
    sed \
      -e "s|__USER__|$USER_NAME|g" \
      -e "s|__GROUP__|$GROUP_NAME|g" \
      -e "s|__APPDIR__|$APPDIR|g" \
      -e "s|__PYTHON__|$PYTHON|g" \
      "$APPDIR/systemd/$unit" > "$tmp_unit"
    need_sudo mv "$tmp_unit" "/etc/systemd/system/$unit"
    need_sudo chmod 644 "/etc/systemd/system/$unit"
  done
  # The trigger runs as root, so it runs from a root-owned COPY, never from
  # the user-writable app folder (which the updater can rewrite).
  need_sudo install -m 755 -o root -g root "$APPDIR/bin/greenline-trigger" /usr/local/sbin/greenline-trigger
  need_sudo systemctl daemon-reload
  # Intentionally not enabled: sudo systemctl enable --now greenline-trigger.timer
  echo "Trigger units installed but not enabled."

  install_updater
fi

comment_swayidle() {
  local file="$1"
  if [[ -f "$file" ]] && grep -qE '^[[:space:]]*swayidle' "$file"; then
    echo "Commenting swayidle in $file (prevents screen blanking)…"
    if [[ -w "$file" ]]; then
      sed -i -E 's/^[[:space:]]*swayidle/# &/' "$file"
    else
      need_sudo sed -i -E 's/^[[:space:]]*swayidle/# &/' "$file"
    fi
  fi
}

ensure_labwc_autostart() {
  local dir="$HOME_DIR/.config/labwc"
  local file="$dir/autostart"
  mkdir -p "$dir"
  touch "$file"
  chown -R "$USER_NAME:$GROUP_NAME" "$dir"
  comment_swayidle "$file"
  comment_swayidle /etc/xdg/labwc/autostart
  if ! grep -q 'kiosk/chromium-kiosk.sh' "$file"; then
    {
      echo ""
      echo "# Pi Dashboard kiosk"
      echo "$APPDIR/kiosk/chromium-kiosk.sh &"
    } >> "$file"
  fi
  echo "labwc autostart: $file"
}

ensure_wayfire() {
  local file="$HOME_DIR/.config/wayfire.ini"
  mkdir -p "$(dirname "$file")"
  if [[ ! -f "$file" ]]; then
    # Don't create a full wayfire.ini from scratch; only write one if the
    # compositor is actually present, otherwise leave a snippet the user can merge.
    if ! command -v wayfire >/dev/null 2>&1; then
      return 0
    fi
    touch "$file"
    chown "$USER_NAME:$GROUP_NAME" "$file"
  fi
  if ! grep -q '^\[idle\]' "$file" 2>/dev/null; then
    printf '\n[idle]\ndpms_timeout = -1\n' >> "$file"
  else
    if grep -q '^dpms_timeout' "$file"; then
      sed -i 's/^dpms_timeout.*/dpms_timeout = -1/' "$file"
    else
      sed -i '/^\[idle\]/a dpms_timeout = -1' "$file"
    fi
  fi
  if ! grep -q '^\[autostart\]' "$file"; then
    printf '\n[autostart]\npi_dashboard = %s/kiosk/chromium-kiosk.sh\n' "$APPDIR" >> "$file"
  elif ! grep -q '^pi_dashboard' "$file"; then
    sed -i "/^\[autostart\]/a pi_dashboard = $APPDIR/kiosk/chromium-kiosk.sh" "$file"
  fi
  echo "wayfire config updated: $file"
}

ensure_x11() {
  local dir="$HOME_DIR/.config/lxsession/LXDE-pi"
  local alt="$HOME_DIR/.config/lxsession/LXDE"
  local file=""
  if [[ -d "$dir" || -d /etc/xdg/lxsession/LXDE-pi ]]; then
    mkdir -p "$dir"
    file="$dir/autostart"
  elif [[ -d "$alt" || -d /etc/xdg/lxsession/LXDE ]]; then
    mkdir -p "$alt"
    file="$alt/autostart"
  fi
  # Always also drop a freedesktop autostart entry — works on Openbox/LXDE/XFCE.
  local desk_dir="$HOME_DIR/.config/autostart"
  mkdir -p "$desk_dir"
  cat > "$desk_dir/pi-dashboard-kiosk.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Pi Dashboard Kiosk
Comment=Full-screen dashboard in Chromium
Exec=$APPDIR/kiosk/chromium-kiosk.sh
X-GNOME-Autostart-enabled=true
OnlyShowIn=LXDE;LXQt;XFCE;Openbox;GNOME;X-Cinnamon;
EOF
  chown -R "$USER_NAME:$GROUP_NAME" "$desk_dir"
  if [[ -n "$file" ]]; then
    touch "$file"
    if ! grep -q 'kiosk/chromium-kiosk.sh' "$file"; then
      sed "s|__APPDIR__|$APPDIR|g" "$APPDIR/kiosk/x11-autostart" >> "$file"
    fi
    chown -R "$USER_NAME:$GROUP_NAME" "$(dirname "$file")"
    echo "X11/LXDE autostart: $file"
  fi
}

disable_blanking() {
  if command -v raspi-config >/dev/null 2>&1; then
    # 1 = Screen Blanking No (disabled), on current raspi-config builds.
    if need_sudo raspi-config nonint do_blanking 1 2>/dev/null; then
      echo "Disabled screen blanking via raspi-config."
    else
      echo "Note: could not run 'raspi-config nonint do_blanking 1'."
      echo "Disable it manually: sudo raspi-config → Display Options → Screen Blanking → No"
    fi
  fi
}

ensure_time_sync() {
  # The 9:30 AM ET trigger is minute-sensitive, so the Pi must keep NTP time.
  if command -v systemctl >/dev/null 2>&1; then
    if systemctl is-active --quiet chrony 2>/dev/null || systemctl is-active --quiet chronyd 2>/dev/null; then
      echo "Time sync: chrony is already active."
      return 0
    fi
    if systemctl list-unit-files systemd-timesyncd.service >/dev/null 2>&1; then
      if need_sudo systemctl enable --now systemd-timesyncd.service 2>/dev/null; then
        echo "Time sync: enabled systemd-timesyncd."
        return 0
      fi
    fi
  fi
  if command -v timedatectl >/dev/null 2>&1; then
    if need_sudo timedatectl set-ntp true 2>/dev/null; then
      echo "Time sync: enabled NTP via timedatectl."
      return 0
    fi
  fi
  echo "Note: could not enable systemd-timesyncd or NTP automatically."
  echo "Install systemd-timesyncd or chrony so the 9:30 AM ET trigger fires on time."
}

chromium_present() {
  command -v chromium >/dev/null 2>&1 || command -v chromium-browser >/dev/null 2>&1 \
    || command -v google-chrome >/dev/null 2>&1 || command -v google-chrome-stable >/dev/null 2>&1
}

ensure_chromium() {
  if chromium_present; then
    echo "Chromium is installed."
    return 0
  fi
  echo
  echo "Chromium is not installed, so the full-screen kiosk cannot open."
  if ! command -v apt-get >/dev/null 2>&1; then
    echo "Install it with your package manager, then reboot."
    return 0
  fi
  echo "Installing Chromium with apt (this can take a few minutes)…"
  need_sudo apt-get update -qq 2>/dev/null || true
  local pkg
  for pkg in chromium chromium-browser; do
    if need_sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y "$pkg"; then
      hash -r 2>/dev/null || true
      if chromium_present; then
        echo "Installed $pkg."
        return 0
      fi
    fi
    echo "Could not install the '$pkg' package; trying the next one…"
  done
  echo
  echo "Chromium could not be installed automatically. Install it by hand, then reboot:"
  echo "  sudo apt update && sudo apt install -y chromium"
  echo "(On older Raspberry Pi OS the package is named chromium-browser.)"
}

ensure_time_sync

if [[ "$DO_KIOSK" -eq 1 ]]; then
  echo "Configuring kiosk autostart for $USER_NAME…"
  if command -v raspi-config >/dev/null 2>&1; then
    # B4 = Desktop autologin, when the helper exists.
    need_sudo raspi-config nonint do_boot_behaviour B4 2>/dev/null || \
      echo "Set desktop auto-login in raspi-config: System Options → Boot / Auto Login → Desktop autologin"
  fi
  disable_blanking
  ensure_labwc_autostart
  ensure_wayfire
  ensure_x11
  ensure_chromium
  if ! command -v unclutter >/dev/null 2>&1; then
    echo "Optional (X11 cursor hiding only): sudo apt install -y unclutter"
    echo "Under Wayland/labwc, the dashboard page hides the cursor itself."
  fi
  echo
  echo "Kiosk setup is ready. Reboot to start the full-screen display:"
  echo "  sudo reboot"
fi

echo
echo "Dashboard files: $APPDIR"
echo "Edit config:     $APPDIR/config.json"
echo "Then restart:    sudo systemctl restart pi-dashboard"
echo "Open locally:    http://127.0.0.1:$(python3 -c "import json; print(json.load(open('$APPDIR/config.json')).get('port',8080))" 2>/dev/null || echo 8080)/"
echo
echo "Market-open trigger: installed, DISABLED by default."
echo "  1. Create the secret later (installer does not do this):"
echo "       sudo install -d -m 700 /etc/greenline"
echo "       sudo install -m 600 /dev/null /etc/greenline/secret"
echo "       sudo nano /etc/greenline/secret   # one line, then save"
echo "  2. Turn on the config flag in Settings, or set greenline_trigger.enabled=true"
echo "  3. Enable the timer: sudo systemctl enable --now greenline-trigger.timer"
echo "  4. Test (no trade):  sudo greenline-trigger --test"
echo "  The endpoint may 404 until it is built; that is expected."
