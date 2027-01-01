#!/usr/bin/env bash
# install-rpi4.sh — AVAkiOSC installer for Raspberry Pi 4 (Raspberry Pi OS 64-bit)
#
# Run as the desktop user (not root). Uses sudo internally where required.
# Usage:
#   bash install-rpi4.sh [OPTIONS]
#
# Options:
#   --url URL           Kiosk start URL (default: https://example.com)
#   --resolution WxH    Force display resolution, e.g. 1920x1200 or 1920x1080
#                       Appends video=HDMI-A-1:WxH_MR@60 to /boot/firmware/cmdline.txt
#                       (reduced-blanking CVT timing — required for most non-TV monitors)
#   --appimage-url URL  Install from a specific AppImage URL instead of the newest published version
#   --appimage-sha256 H With --appimage-url: refuse a download with another SHA-256
#   --appimage-file PATH Install from a local AppImage file on the Pi instead of downloading
#   --desktop-bg HEX    Desktop background color (default: #000000)
#   --no-autostart      Skip XDG autostart entry
#   --no-slim           Leave the packages and services of the system as they are
#   --no-dsi            Switch off a display on the DSI connector, for a kiosk on HDMI only
#   --direct-video PKG  Smooth 1080p60 videos and streams: a kiosk with a Chromium that gives the picture of the
#                       hardware decoder straight to the screen, instead of the desktop app. PKG: path or URL of
#                       the package. Takes over the settings and apps of the desktop app, which stays installed
#   --no-direct-video   Back to the desktop app. Apps uploaded and settings changed since then are lost
#   --help              Show this help
#
# What this script does:
#   1. Downloads the newest published arm64 AppImage and checks it (or uses a provided AppImage URL/file)
#   2. Extracts and installs to /opt/AVAkiOSC/
#   3. Creates a .desktop launcher
#   4. Creates an XDG autostart entry so the app launches at login
#   5. Optionally sets the display resolution in /boot/firmware/cmdline.txt
#   6. Writes a starter config.yaml if none exists
#   7. Sets a non-default desktop background color for pcmanfm (user profile)
#   8. Hides Raspberry Pi OS panel/taskbar desktop chrome in labwc session
#   9. Disables Raspberry Pi boot splash welcome screen (plymouth) and the boot text
#  10. Removes what a kiosk does not need: office, camera, printer, developer and VNC programs. Stays: compiler and
#      git (Node.js apps can need them), Wi-Fi, Bluetooth, sound. The list is in /var/lib/avakiosc-slim/removed-packages

set -euo pipefail

# ── Defaults ──────────────────────────────────────────────────────────────────
INSTALL_DIR="/opt/AVAkiOSC"
BINARY="avakiosc"
KIOSK_URL="https://example.com"
RESOLUTION=""
AUTOSTART=true
SLIM=true
DSI=true
DIRECT_VIDEO=""
LEAVE_DIRECT_VIDEO=false
URL_GIVEN=false
DIRECT_VIDEO_DIR="/opt/avakiosc-video"
KIOSK_RECORD="/var/lib/avakiosc-install"   # of setup-avakiosc.sh
REPO_RAW="${AVK_REPO_RAW:-}"   # for tests and the old way; else the files beside this script
SOURCE="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.."
APPIMAGE_URL_OVERRIDE=""
APPIMAGE_SHA256=""
APPIMAGE_FILE_OVERRIDE=""
DESKTOP_BG="#000000"
APPIMAGE_SOURCE=""
TMPDIR_WORK="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_WORK"' EXIT

# ── Argument parsing ───────────────────────────────────────────────────────────
while [[ $# -gt 0 ]]; do
  case "$1" in
    --url)         KIOSK_URL="$2"; URL_GIVEN=true; shift 2 ;;
    --resolution)  RESOLUTION="$2"; shift 2 ;;
    --appimage-url) APPIMAGE_URL_OVERRIDE="$2"; shift 2 ;;
    --appimage-sha256) APPIMAGE_SHA256="$2"; shift 2 ;;
    --appimage-file) APPIMAGE_FILE_OVERRIDE="$2"; shift 2 ;;
    --desktop-bg)  DESKTOP_BG="$2"; shift 2 ;;
    --no-autostart) AUTOSTART=false; shift ;;
    --no-slim)     SLIM=false; shift ;;
    --no-dsi)      DSI=false; shift ;;
    --direct-video) DIRECT_VIDEO="$2"; shift 2 ;;
    --no-direct-video) LEAVE_DIRECT_VIDEO=true; shift ;;
    --help)
      sed -n '/^# /s/^# //p' "$0" | head -34
      exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
done

# ── Sanity checks ─────────────────────────────────────────────────────────────
ARCH="$(uname -m)"
if [[ "$ARCH" != "aarch64" ]]; then
  echo "ERROR: This script is for aarch64 (Raspberry Pi OS 64-bit). Detected: $ARCH" >&2
  exit 1
fi

if [[ "$EUID" -eq 0 ]]; then
  echo "ERROR: Run as your desktop user, not root. sudo will be called automatically." >&2
  exit 1
fi

if ! command -v curl >/dev/null 2>&1; then
  echo "Installing curl..."
  sudo apt-get install -y curl
fi

if [[ -n "$APPIMAGE_URL_OVERRIDE" && -n "$APPIMAGE_FILE_OVERRIDE" ]]; then
  echo "ERROR: Use only one of --appimage-url or --appimage-file." >&2
  exit 1
fi

# get-avakiosc.sh hands over the AppImage of its version
if [[ -z "$APPIMAGE_URL_OVERRIDE$APPIMAGE_FILE_OVERRIDE" && -n "${AVK_APPIMAGE_URL:-}" ]]; then
  APPIMAGE_URL_OVERRIDE="$AVK_APPIMAGE_URL"
  APPIMAGE_SHA256="${AVK_APPIMAGE_SHA256:?AVK_APPIMAGE_URL needs AVK_APPIMAGE_SHA256}"
fi

if [[ ! "$DESKTOP_BG" =~ ^#?[0-9A-Fa-f]{6}$ ]]; then
  echo "ERROR: --desktop-bg must be a 6-digit hex color (example: #000000)." >&2
  exit 1
fi

if [[ "$DESKTOP_BG" != \#* ]]; then
  DESKTOP_BG="#${DESKTOP_BG}"
fi

if [[ -n "$DIRECT_VIDEO" && "$LEAVE_DIRECT_VIDEO" == "true" ]]; then
  echo "ERROR: Use only one of --direct-video or --no-direct-video." >&2
  exit 1
fi

find_setup() {  # sets SETUP: setup-avakiosc.sh next to this script, or the latest one. $1 = saved: the copy that
  SETUP="$(dirname "$(readlink -f "$0")")/setup-avakiosc.sh"   # the installation kept comes before a download
  if [[ ! -s "$SETUP" ]]; then
    SETUP="$TMPDIR_WORK/setup-avakiosc.sh"
    if [[ "${1:-}" == saved ]] && sudo test -s "$KIOSK_RECORD/setup-avakiosc.sh"; then
      # shellcheck disable=SC2024  # the file is the one of this user
      sudo cat "$KIOSK_RECORD/setup-avakiosc.sh" > "$SETUP"
    elif [[ -n "$REPO_RAW" ]]; then
      curl -fsSL "$REPO_RAW/Debian-installer/setup-avakiosc.sh" -o "$SETUP"
    else
      echo "ERROR: setup-avakiosc.sh is not beside this script. Use get-avakiosc.sh --pi" >&2
      exit 1
    fi
  fi
}

# After a power cut while a program was replaced: before anything looks for the programs or needs the network
recover_program() {
  if [[ ! -d "$INSTALL_DIR" && -d "$INSTALL_DIR.old" ]]; then sudo mv "$INSTALL_DIR.old" "$INSTALL_DIR"; fi
}

# DIR.old is there only while a replacement of the browser is not confirmed, and it is always complete
restore_browser() {
  local old="$DIRECT_VIDEO_DIR.old"
  [[ -d "$old" ]] || return 0
  echo "A replacement of the browser was interrupted: putting the old one back."
  sudo rm -rf "$DIRECT_VIDEO_DIR"
  sudo mv "$old" "$DIRECT_VIDEO_DIR"
  sync
  sudo systemctl restart getty@tty1.service avakiosc.service || true
}
recover_program
restore_browser

# The record belongs to root and nobody else can look into it
has_kiosk() { sudo test -f "$KIOSK_RECORD/complete"; }
has_direct_video() { has_kiosk && sudo grep -q "$DIRECT_VIDEO_DIR/" /etc/avakiosc/config.yaml; }

if has_kiosk && ! has_direct_video && [[ -n "$DIRECT_VIDEO" || "$LEAVE_DIRECT_VIDEO" == "true" ]]; then
  echo "ERROR: this Pi has the kiosk of setup-avakiosc.sh with another browser. Remove that one first:" >&2
  echo "  sudo $KIOSK_RECORD/setup-avakiosc.sh --uninstall" >&2
  exit 1
fi

DESKTOP_APP=true   # install or update it
if [[ "$LEAVE_DIRECT_VIDEO" == "true" ]]; then
  if sudo test -d "$KIOSK_RECORD"; then   # also one that was interrupted
    echo "Removing the kiosk with direct video output..."
    find_setup saved
    sudo bash "$SETUP" --uninstall
  fi
  sudo rm -rf "$DIRECT_VIDEO_DIR.new" "$DIRECT_VIDEO_DIR.old" "$DIRECT_VIDEO_DIR.gone"
  sudo systemctl enable lightdm.service >/dev/null 2>&1
  echo "  --> The desktop app starts again after a restart"
  if [[ -x "$INSTALL_DIR/$BINARY" && -z "$APPIMAGE_URL_OVERRIDE$APPIMAGE_FILE_OVERRIDE" ]]; then DESKTOP_APP=false; fi
elif [[ -z "$DIRECT_VIDEO" ]]; then
  if has_direct_video; then
    DIRECT_VIDEO=installed   # run again without options: an update of what is there
  elif [[ -d "$DIRECT_VIDEO_DIR" ]]; then
    echo "ERROR: the kiosk with direct video output was not installed completely." >&2
    echo "Run get-avakiosc.sh --pi again, with --direct-video and the package, or with --no-direct-video to go back to the desktop app." >&2
    exit 1
  fi
fi
if [[ -n "$DIRECT_VIDEO" ]]; then DESKTOP_APP=false; fi

if [[ -n "$DIRECT_VIDEO" && -z "${SSH_CONNECTION:-}" && -n "${WAYLAND_DISPLAY:-}${DISPLAY:-}" ]]; then
  echo "ERROR: the desktop ends during this installation, and this window with it. Run it over SSH." >&2
  exit 1
fi

if [[ -n "$DIRECT_VIDEO" && "$DIRECT_VIDEO" != installed ]]; then   # before anything is changed
  if ! tr -d '\0' </proc/device-tree/model | grep "Raspberry Pi 4\|Compute Module 4\|Raspberry Pi 400" >/dev/null; then
    echo "ERROR: --direct-video is for the Raspberry Pi 4." >&2
    exit 1
  fi
  if [[ "$DIRECT_VIDEO" =~ ^https?:// ]]; then
    echo "Downloading the browser with direct video output..."
    curl -fL --progress-bar "$DIRECT_VIDEO" -o "$TMPDIR_WORK/direct-video.tar.zst"
    DIRECT_VIDEO="$TMPDIR_WORK/direct-video.tar.zst"
  fi
  command -v zstd >/dev/null 2>&1 || sudo apt-get install -y zstd
  DIRECT_VIDEO_LIST="$(tar --zstd -tf "$DIRECT_VIDEO")"
  for part in chromium/chrome lib/libwlroots-0.20.so; do
    if ! grep -qx "$part" <<<"$DIRECT_VIDEO_LIST"; then
      echo "ERROR: $DIRECT_VIDEO is not the package of the browser: $part is missing" >&2
      exit 1
    fi
  done
  DIRECT_VIDEO="$(readlink -f "$DIRECT_VIDEO")"
fi

CONFIG_FILE="$HOME/.config/avakiosc/config.yaml"
if [[ "$DESKTOP_APP" == "true" ]]; then   # up to its config.yaml
# ── Download latest arm64 AppImage ────────────────────────────────────────────
APPIMAGE_FILE="$TMPDIR_WORK/AVAkiOSC-arm64.AppImage"
VERSION="custom"

if [[ -n "$APPIMAGE_FILE_OVERRIDE" ]]; then
  if [[ ! -f "$APPIMAGE_FILE_OVERRIDE" ]]; then
    echo "ERROR: AppImage file not found: $APPIMAGE_FILE_OVERRIDE" >&2
    exit 1
  fi
  VERSION="$(basename "$APPIMAGE_FILE_OVERRIDE")"
  APPIMAGE_SOURCE="file:$APPIMAGE_FILE_OVERRIDE"
  echo "Using local AppImage: $APPIMAGE_FILE_OVERRIDE"
  cp "$APPIMAGE_FILE_OVERRIDE" "$APPIMAGE_FILE"
elif [[ -n "$APPIMAGE_URL_OVERRIDE" ]]; then
  VERSION="$(basename "$APPIMAGE_URL_OVERRIDE")"
  APPIMAGE_SOURCE="url:$APPIMAGE_URL_OVERRIDE"
  echo "Downloading AVAkiOSC from explicit URL..."
  curl -fL --progress-bar "$APPIMAGE_URL_OVERRIDE" -o "$APPIMAGE_FILE"
else
  # the signed list of the newest version, as the Update button reads it
  TOOL="$SOURCE/app/update-tool.py"
  [[ -f "$TOOL" ]] || TOOL=/usr/local/sbin/avakiosc-update
  if [[ ! -f "$TOOL" ]]; then
    echo "ERROR: run this with get-avakiosc.sh --pi, or give --appimage-file or --appimage-url." >&2
    exit 1
  fi
  APPIMAGE_SOURCE="newest published version"
  echo "Downloading AVAkiOSC (arm64)..."
  python3 -I "$TOOL" fetch-file appimage-arm64 "$APPIMAGE_FILE"
fi

if [[ -n "$APPIMAGE_SHA256" ]] && ! echo "$APPIMAGE_SHA256  $APPIMAGE_FILE" | sha256sum -c --status; then
  echo "ERROR: the AppImage is not the file that was published. Nothing was changed." >&2
  exit 1
fi

chmod +x "$APPIMAGE_FILE"

# ── Extract AppImage ───────────────────────────────────────────────────────────
echo "Extracting..."
cd "$TMPDIR_WORK"
# The AppImage asks for libz.so, which only the developer package of zlib has. libz.so.1 is the same and always there
LIBZ="$(/sbin/ldconfig -p | awk '/libz\.so\.1 .*AArch64/{ print $NF; exit }')"
if [[ -n "$LIBZ" ]]; then ln -s "$LIBZ" "$TMPDIR_WORK/libz.so"; fi
LD_LIBRARY_PATH="$TMPDIR_WORK" "$APPIMAGE_FILE" --appimage-extract >/dev/null
cd - >/dev/null
# the version that is in the package, whatever its file is called
APP_VERSION="$(cat "$TMPDIR_WORK"/squashfs-root/*.desktop 2>/dev/null | sed -n 's/^X-AppImage-Version=//p' | head -n 1 || true)"

# ── Install to /opt/AVAkiOSC ──────────────────────────────────────────────
# The new program is written beside the old one and takes its place only when it is complete on the card: a power
# cut must not leave half of it. This also replaces the program of a running AVAkiOSC.
install_program() {  # $1 = unpacked AppImage
  local new="$INSTALL_DIR.new" old="$INSTALL_DIR.old"
  recover_program
  sudo rm -rf "$new" "$old"
  sudo mkdir -p "$new"
  sudo cp -r "$1/." "$new/"
  sudo chmod +x "$new/$BINARY"
  # tells the app that it was unpacked by this script, so that its Update button replaces this folder
  sudo mkdir -p "$new/resources/update"
  sudo touch "$new/resources/update/unpacked"
  if [[ -f "$new/resources/update/avakiosc-update" ]]; then sudo chmod 755 "$new/resources/update/avakiosc-update"; fi
  sudo chmod -R a+rX,go-w "$new"   # copied as root, everybody must be able to read it and nobody else to change it
  sync
  if [[ -d "$INSTALL_DIR" ]]; then sudo mv "$INSTALL_DIR" "$old"; fi
  sudo mv "$new" "$INSTALL_DIR"
  sync
  sudo rm -rf "$old"
}
# A power cut between the two renames of a replacement (also by the Update button) leaves no program, and nothing
# in the program folder could repair that
RECOVER=avakiosc-desktop-recover.service
sudo tee "/etc/systemd/system/$RECOVER" >/dev/null <<UNIT
[Unit]
Description=Put AVAkiOSC back after an update that was cut off
ConditionPathExists=!${INSTALL_DIR}
ConditionPathIsDirectory=${INSTALL_DIR}.old
Before=display-manager.service getty@tty1.service

[Service]
Type=oneshot
ExecStart=/bin/mv ${INSTALL_DIR}.old ${INSTALL_DIR}

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload || true
sudo systemctl enable "$RECOVER" >/dev/null 2>&1 || echo "WARNING: $RECOVER is not enabled" >&2

echo "Installing to ${INSTALL_DIR}..."
install_program "$TMPDIR_WORK/squashfs-root"

# The Update button of the app asks polkit for its helper in resources/update (0.3.1 and newer)
POLICY="$INSTALL_DIR/resources/update/com.dhpke.avakiosc.update.policy"
if [[ -f "$POLICY" ]]; then
  sudo mkdir -p /usr/share/polkit-1/actions
  sudo install -m 0644 "$POLICY" /usr/share/polkit-1/actions/
  command -v pkexec >/dev/null 2>&1 || sudo apt-get install -y pkexec || \
    echo "WARNING: pkexec could not be installed: the Update button of AVAkiOSC cannot work." >&2
fi

# ── Write .desktop file ───────────────────────────────────────────────────────
DESKTOP_CONTENT="[Desktop Entry]
Name=AVAkiOSC
Exec=env LD_LIBRARY_PATH=${INSTALL_DIR} ${INSTALL_DIR}/${BINARY} --no-sandbox %U
Terminal=false
Type=Application
Icon=avakiosc
StartupWMClass=AVAkiOSC
Comment=OSC/UDP-controlled browser kiosk
Categories=Utility;"

echo "$DESKTOP_CONTENT" | sudo tee "${INSTALL_DIR}/avakiosc.desktop" >/dev/null
sudo mkdir -p /usr/share/applications
echo "$DESKTOP_CONTENT" | sudo tee /usr/share/applications/avakiosc.desktop >/dev/null
echo "Desktop file written."

# ── XDG autostart ─────────────────────────────────────────────────────────────
if [[ "$AUTOSTART" == "true" ]]; then
  AUTOSTART_DIR="$HOME/.config/autostart"
  mkdir -p "$AUTOSTART_DIR"
  # Starts AVAkiOSC again when it ends. pgrep: AVAkiOSC also restarts itself.
  # A file name of its own: the app removes avakiosc.desktop unless launch_at_login is set.
  cat > "$AUTOSTART_DIR/avakiosc-kiosk.desktop" <<DESKTOP
[Desktop Entry]
Name=AVAkiOSC
Exec=sh -c "while true; do pgrep -x ${BINARY} >/dev/null || env LD_LIBRARY_PATH=${INSTALL_DIR} ${INSTALL_DIR}/${BINARY} --no-sandbox; sleep 2; done"
Terminal=false
Type=Application
DESKTOP
  rm -f "$AUTOSTART_DIR/avakiosc.desktop"   # entry of earlier versions of this script
  echo "Autostart entry created: ${AUTOSTART_DIR}/avakiosc-kiosk.desktop"
fi

# ── labwc kiosk shell cleanup (remove panel/taskbar) ─────────────────────────
# labwc runs the autostart file of the system AND the one of the user ("labwc -m"). A copy for the user would start
# everything twice, AVAkiOSC too. So only the file of the system is changed.
LABWC_USER_AUTOSTART="$HOME/.config/labwc/autostart"
LABWC_SYSTEM_AUTOSTART="/etc/xdg/labwc/autostart"
OLD_USER_AUTOSTART='/usr/bin/lwrespawn /usr/bin/pcmanfm-pi &
/usr/bin/kanshi &
/usr/bin/lxsession-xdg-autostart'
if [[ -f "$LABWC_SYSTEM_AUTOSTART" ]]; then
  # written by earlier versions of this script
  if [[ -f "$LABWC_USER_AUTOSTART" && "$(cat "$LABWC_USER_AUTOSTART")" == "$OLD_USER_AUTOSTART" ]]; then
    rm -f "$LABWC_USER_AUTOSTART"
  fi
  sudo sed -i 's|^/usr/bin/lwrespawn /usr/bin/wf-panel-pi &$|# disabled by AVAkiOSC: &|' "$LABWC_SYSTEM_AUTOSTART"
  if [[ "$SLIM" == "true" ]]; then   # the desktop with its icons; without it the screen is black
    sudo sed -i 's|^/usr/bin/lwrespawn /usr/bin/pcmanfm-pi &$|# disabled by AVAkiOSC: &|' "$LABWC_SYSTEM_AUTOSTART"
  fi
else
  mkdir -p "$(dirname "$LABWC_USER_AUTOSTART")"
  echo "$OLD_USER_AUTOSTART" > "$LABWC_USER_AUTOSTART"
fi

if pgrep -x wf-panel-pi >/dev/null 2>&1; then
  # Stop panel now; user/system autostart overrides keep it off after login/reboot.
  pkill -x wf-panel-pi || true
fi
if pgrep -f '/usr/bin/lwrespawn /usr/bin/wf-panel-pi' >/dev/null 2>&1; then
  pkill -f '/usr/bin/lwrespawn /usr/bin/wf-panel-pi' || true
fi
echo "Desktop shell set to kiosk mode: panel/taskbar disabled."

# ── Desktop background (pcmanfm user profile) ─────────────────────────────────
PCMANFM_USER_DIR="$HOME/.config/pcmanfm/default"
PCMANFM_USER_CONF="${PCMANFM_USER_DIR}/desktop-items-0.conf"
PCMANFM_SYSTEM_CONF="/etc/xdg/pcmanfm/default/desktop-items-0.conf"
mkdir -p "$PCMANFM_USER_DIR"

if [[ ! -f "$PCMANFM_USER_CONF" && -f "$PCMANFM_SYSTEM_CONF" ]]; then
  cp "$PCMANFM_SYSTEM_CONF" "$PCMANFM_USER_CONF"
fi

touch "$PCMANFM_USER_CONF"

RGB_HEX="${DESKTOP_BG#\#}"
R="${RGB_HEX:0:2}"
G="${RGB_HEX:2:2}"
B="${RGB_HEX:4:2}"
PCMANFM_BG="#${R}${R}${G}${G}${B}${B}"

if grep -q '^wallpaper_mode=' "$PCMANFM_USER_CONF"; then
  sed -i 's/^wallpaper_mode=.*/wallpaper_mode=color/' "$PCMANFM_USER_CONF"
else
  printf 'wallpaper_mode=color\n' >> "$PCMANFM_USER_CONF"
fi

if grep -q '^wallpaper_common=' "$PCMANFM_USER_CONF"; then
  sed -i 's/^wallpaper_common=.*/wallpaper_common=1/' "$PCMANFM_USER_CONF"
else
  printf 'wallpaper_common=1\n' >> "$PCMANFM_USER_CONF"
fi

if grep -q '^wallpaper=' "$PCMANFM_USER_CONF"; then
  sed -i 's#^wallpaper=.*#wallpaper=#' "$PCMANFM_USER_CONF"
else
  printf 'wallpaper=\n' >> "$PCMANFM_USER_CONF"
fi

if grep -q '^desktop_bg=' "$PCMANFM_USER_CONF"; then
  sed -i "s/^desktop_bg=.*/desktop_bg=${PCMANFM_BG}/" "$PCMANFM_USER_CONF"
else
  printf 'desktop_bg=%s\n' "$PCMANFM_BG" >> "$PCMANFM_USER_CONF"
fi

if grep -q '^show_wm_menu=' "$PCMANFM_USER_CONF"; then
  sed -i 's/^show_wm_menu=.*/show_wm_menu=0/' "$PCMANFM_USER_CONF"
else
  printf 'show_wm_menu=0\n' >> "$PCMANFM_USER_CONF"
fi

if grep -q '^show_documents=' "$PCMANFM_USER_CONF"; then
  sed -i 's/^show_documents=.*/show_documents=0/' "$PCMANFM_USER_CONF"
else
  printf 'show_documents=0\n' >> "$PCMANFM_USER_CONF"
fi

if grep -q '^show_trash=' "$PCMANFM_USER_CONF"; then
  sed -i 's/^show_trash=.*/show_trash=0/' "$PCMANFM_USER_CONF"
else
  printf 'show_trash=0\n' >> "$PCMANFM_USER_CONF"
fi

if grep -q '^show_mounts=' "$PCMANFM_USER_CONF"; then
  sed -i 's/^show_mounts=.*/show_mounts=0/' "$PCMANFM_USER_CONF"
else
  printf 'show_mounts=0\n' >> "$PCMANFM_USER_CONF"
fi

if pgrep -x pcmanfm >/dev/null 2>&1; then
  # Reconfigure live desktop process so wallpaper change applies without reboot.
  pcmanfm --reconfigure >/dev/null 2>&1 || true
fi
echo "Desktop background set: ${DESKTOP_BG}"

# ── Starter config.yaml ───────────────────────────────────────────────────────
CONFIG_DIR="$HOME/.config/avakiosc"
CONFIG_FILE="$CONFIG_DIR/config.yaml"
if [[ ! -f "$CONFIG_FILE" ]]; then
  mkdir -p "$CONFIG_DIR"
  URL_YAML="${KIOSK_URL//\\/\\\\}"
  URL_YAML="${URL_YAML//\"/\\\"}"
  cat > "$CONFIG_FILE" <<YAML
start_mode: "website"
start_url: "${URL_YAML}"
start_app: ""
mdns_name: ""
osc_bind: "0.0.0.0"
osc_port: 9000
udp_text_bind: "0.0.0.0"
udp_text_port: 9100
web_bind: "0.0.0.0"
web_port: 8080
web_user: "admin"
web_pass: "changeme"
reset_time: 3600
hmac_secret: ""
allowed_ips: []
kiosk: true
autostart: true
hide_cursor: false
disable_touch: false
disable_keyboard: false
test_mode: false
always_on_top: false
launch_at_login: false
watchdog: true
screensaver_enabled: false
screensaver_timeout: 120
screensaver_interval: 60
suppress_dialogs: true
allowed_permissions: []
ntp_server: ""
reload_schedules: []
node_apps_enabled: false
YAML
  chmod 600 "$CONFIG_FILE"
  echo "Config written: ${CONFIG_FILE}"
  echo "  --> Edit web_pass before exposing port 8080 to the network!"
else
  echo "Config already exists, skipping: ${CONFIG_FILE}"
fi
fi   # the desktop app

# ── Display resolution ─────────────────────────────────────────────────────────
if [[ -n "$RESOLUTION" ]]; then
  # Locate cmdline.txt (Raspberry Pi OS >= bookworm uses /boot/firmware/)
  if [[ -f /boot/firmware/cmdline.txt ]]; then
    CMDLINE=/boot/firmware/cmdline.txt
  elif [[ -f /boot/cmdline.txt ]]; then
    CMDLINE=/boot/cmdline.txt
  else
    echo "WARNING: Could not find cmdline.txt — skipping resolution change." >&2
    CMDLINE=""
  fi

  if [[ -n "$CMDLINE" ]]; then
    CURRENT="$(cat "$CMDLINE")"
    # Remove any existing video= parameter
    CLEANED="$(echo "$CURRENT" | sed 's/ *video=[^ ]*//g' | tr -s ' ')"
    NEW_LINE="${CLEANED} video=HDMI-A-1:${RESOLUTION}MR@60"
    echo "$NEW_LINE" | sudo tee "$CMDLINE" >/dev/null
    echo "Resolution set: video=HDMI-A-1:${RESOLUTION}MR@60"
    echo "  --> cmdline.txt updated. Changes take effect after reboot."
    echo "  --> If the display shows 'Signal error fD:', the pixel clock is still"
    echo "      too high for your monitor — try a lower resolution or use"
    echo "      config.txt hdmi_group/hdmi_mode settings instead."
  fi
fi

# ── Boot splash (disable Raspberry Pi welcome splash) ─────────────────────────
if [[ -f /boot/firmware/cmdline.txt ]]; then
  CMDLINE=/boot/firmware/cmdline.txt
elif [[ -f /boot/cmdline.txt ]]; then
  CMDLINE=/boot/cmdline.txt
else
  CMDLINE=""
fi

if [[ -n "$CMDLINE" ]]; then
  BEFORE_CMDLINE="$(cat "$CMDLINE")"
  sudo sed -i -E 's/(^| )splash( |$)/ /g; s/(^| )plymouth\.ignore-serial-consoles( |$)/ /g; s/ +/ /g; s/^ //; s/ $//' "$CMDLINE"
  if ! grep -q 'plymouth.enable=0' "$CMDLINE"; then
    sudo sed -i -e 's|$| plymouth.enable=0|' "$CMDLINE"
  fi
  for arg in logo.nologo loglevel=0 vt.global_cursor_default=0 systemd.show_status=false; do
    grep -qw -- "$arg" "$CMDLINE" || sudo sed -i -e "s|\$| $arg|" "$CMDLINE"
  done
  sudo sed -i 's/console=tty1/console=tty3/' "$CMDLINE"   # nobody sees that one
  CONFIG_TXT="$(dirname "$CMDLINE")/config.txt"
  if [[ -f "$CONFIG_TXT" ]] && ! grep -q '^disable_splash=1' "$CONFIG_TXT"; then
    printf '\n[all]\n# AVAkiOSC: no rainbow picture\ndisable_splash=1\n' | sudo tee -a "$CONFIG_TXT" >/dev/null
  fi
  if [[ "$DSI" == "false" && -f "$CONFIG_TXT" ]]; then
    sudo sed -i -E 's/^(dtoverlay=vc4-kms-dsi-.*)$/# disabled by AVAkiOSC: \1/; s/^display_auto_detect=1/display_auto_detect=0/' "$CONFIG_TXT"
    echo "Display on the DSI connector: off after the next restart"
  fi
  AFTER_CMDLINE="$(cat "$CMDLINE")"
  if [[ "$BEFORE_CMDLINE" != "$AFTER_CMDLINE" ]]; then
    echo "Boot splash disabled (plymouth disabled + kernel logo hidden)."
    echo "  --> Reboot required for boot-screen change to take effect."
  fi
fi

# ── Slim down ─────────────────────────────────────────────────────────────────
# All of it was tried on a Raspberry Pi 4 with Raspberry Pi OS (Debian 13, desktop image).
SLIM_REMOVE="
  agnostics apt-listchanges browser-choice cifs-utils cups cups-browsed cups-daemon cups-pk-helper eom evince
  ffmpeg firmware-atheros firmware-libertas firmware-mediatek firmware-realtek galculator gdb geany
  gstreamer1.0-libav gstreamer1.0-plugins-bad gstreamer1.0-x gui-screenshot libwidevinecdm0 linux-headers-rpi-2712
  linux-headers-rpi-v8 lxpanel-pi lxtask man-db manpages-dev merp mesa-vulkan-drivers meson mkvtoolnix mousepad
  openocd p7zip-full piclone pi-package pipanel pi-printer-support pished piwiz python3-mypy python3-opengl
  python3-pgzero python3-picamera2 python3-pygame python3-pyqt5 raindrop rasputin rc-gui realvnc-vnc-server rp-
  bookshelf rpcc rpd-applications rpd-developer rpd-graphics rpd-preferences rpd-utilities rpd-wallpaper rpd-
  wallpaper-trixie rpd-wayland-extras rpd-x-core rpd-x-extras rpicam-apps rpicam-apps-lite rpi-chromium-mods rpi-
  connect rpi-firefox-mods rpi-imager rpinters rpi-usb-gadget rpi-userguide rp-prefapps scrot sense-hat
  squeekboard strace thonny vlc vulkan-tools wayvnc xarchiver
"
SLIM_KEEP="
  wlr-randr grim pipewire pipewire-pulse wireplumber alsa-utils libspa-0.2-bluetooth libnss-mdns libegl1 libegl-
  mesa0 libgles2 libgbm1 libva2 libva-drm2 mesa-va-drivers libpulse0 libnotify4 libsecret-1-0 libxss1 libxtst6
  xdg-utils xdg-user-dirs v4l-utils build-essential gcc g++ make git python3 python3-venv curl wget unzip rsync
  polkitd pkexec dbus-user-session shared-mime-info adwaita-icon-theme cloud-init rpi-eeprom raspi-config ca-certificates
  systemd-timesyncd cage zstd python3-yaml python3-flask python3-requests python3-websocket python3-click labwc lightdm rpd-common rpd-wayland-core pcmanfm kanshi xwayland network-manager netplan.io
  wpasupplicant avahi-daemon libgl1-mesa-dri
"
# The system or the kiosk would not work without these. Nothing is removed if apt wants to take one along
SLIM_PROTECTED='^(systemd.*|udev|dbus.*|openssh-server|sudo|network-manager|netplan.*|wpasupplicant|firmware-brcm80211|bluez-firmware|linux-image.*|raspi-(firmware|config|utils.*)|raspberrypi-(sys-mods|net-mods)|initramfs-tools|labwc|lightdm|pi-greeter.*|rpd-(common|wayland-core)|kanshi|xwayland|libgl1-mesa-dri|mesa-libgallium|libgtk-3-0t64|libnss3|python3|avahi-daemon|build-essential|git)$'

installed_of() { dpkg-query -W -f='${db:Status-Status} ${Package}\n' "$@" 2>/dev/null | awk '/^installed/{ print $2 }' | sort -u; }

slim_down() {
  local libs keep remove marks removed hit unit name
  # shellcheck disable=SC2086
  remove="$(installed_of $SLIM_REMOVE || true)"
  if [[ -n "$remove" ]]; then
    libs="$( (ldd "$INSTALL_DIR/$BINARY" "$INSTALL_DIR"/*.so* "$DIRECT_VIDEO_DIR/chromium/chrome" "$DIRECT_VIDEO_DIR"/lib/*.so || true) 2>/dev/null | awk '/=> \//{ print $3 }' | sort -u \
      | xargs -r -n1 readlink -f | sort -u | (xargs -r dpkg -S 2>/dev/null || true) | cut -d: -f1 | sort -u)"
    # shellcheck disable=SC2086
    keep="$(installed_of $libs $SLIM_KEEP 'fonts-*' || true)"
    # First on a copy of the marks of apt, without changing anything
    marks="$TMPDIR_WORK/extended_states"
    cp /var/lib/apt/extended_states "$marks"
    # shellcheck disable=SC2086
    apt-mark -o Dir::State::extended_states="$marks" manual $keep >/dev/null
    # shellcheck disable=SC2086
    removed="$(apt-get -o Dir::State::extended_states="$marks" -s purge --autoremove $remove 2>/dev/null | awk '/^(Purg|Remv) /{ print $2 }' | sort -u)"
    hit="$( (grep -E "$SLIM_PROTECTED" <<<"$removed"; comm -12 <(echo "$keep") <(echo "$removed")) | sort -u | tr '\n' ' ')"
    if [[ -n "$hit" || -z "$removed" ]]; then
      echo "WARNING: no packages removed, apt would also remove: ${hit:-(no answer from apt)}" >&2
    else
      echo "Removing $(wc -l <<<"$removed") packages that a kiosk does not need. This takes some minutes..."
      sudo mkdir -p /var/lib/avakiosc-slim
      echo "$removed" | sudo tee -a /var/lib/avakiosc-slim/removed-packages >/dev/null
      # shellcheck disable=SC2086
      sudo apt-mark manual $keep >/dev/null
      # shellcheck disable=SC2086
      if ! sudo env DEBIAN_FRONTEND=noninteractive apt-get purge -y --autoremove $remove </dev/null >"$TMPDIR_WORK/apt.log" 2>&1; then
        tail -n 20 "$TMPDIR_WORK/apt.log" >&2
        echo "WARNING: apt could not remove the packages" >&2
      fi
      sudo apt-get clean
    fi
  fi

  for unit in NetworkManager-wait-online.service nfs-blkmap.service rpcbind.socket rpcbind.service nfs-client.target e2scrub_all.timer e2scrub_reap.service; do
    if systemctl cat "$unit" >/dev/null 2>&1; then sudo systemctl disable --now "$unit" >/dev/null 2>&1 || true; fi
  done
  # It only sets the Pi up at the very first start
  if [[ -d /etc/cloud ]]; then sudo touch /etc/cloud/cloud-init.disabled; fi
  # In memory, because the SD card wears out
  sudo mkdir -p /etc/systemd/journald.conf.d
  printf '# AVAkiOSC: in memory, because the SD card wears out\n[Journal]\nStorage=volatile\nRuntimeMaxUse=32M\n' | sudo tee /etc/systemd/journald.conf.d/zz-avakiosc.conf >/dev/null

  # Windows for passwords and permissions, which nobody can answer at a kiosk
  mkdir -p "$HOME/.config/autostart" "$HOME/.config/systemd/user"
  for name in gnome-keyring-pkcs11 gnome-keyring-secrets gnome-keyring-ssh lxpolkit polkit-mate-authentication-agent-1 pprompt; do
    printf '[Desktop Entry]\nType=Application\nName=%s\nHidden=true\n' "$name" > "$HOME/.config/autostart/$name.desktop"
  done
  for unit in xdg-desktop-portal xdg-desktop-portal-gtk xdg-desktop-portal-wlr xdg-document-portal mpris-proxy; do
    ln -sfn /dev/null "$HOME/.config/systemd/user/$unit.service"
  done
  echo "Slimmed down. Effective after the next restart."
}

if [[ "$SLIM" == "true" ]]; then slim_down; fi

if [[ "$LEAVE_DIRECT_VIDEO" == "true" && "$DESKTOP_APP" == "false" ]]; then
  echo ""
  echo "Back to the desktop app, which was still installed. Restart the Raspberry Pi now: sudo reboot"
  exit 0
fi

# ── Kiosk with direct video output ────────────────────────────────────────────
# The graphics chip of the Pi 4 is too slow to paint a 1080p60 video: about 45 pictures a second arrive on the screen.
# Its display can show the picture of the decoder directly, next to the page. That takes a Chromium and a wlroots with
# the patches of https://github.com/hbofz/tenfoot, and cage: under labwc the picture is still painted.
take_over_settings() {  # $1 = config.yaml of the desktop app, if there is one
  sudo python3 - "$1" /etc/avakiosc/config.yaml "$URL_GIVEN" <<'PY'
import os, re, sys, yaml
BOOLEANS = 'hide_cursor disable_touch disable_keyboard test_mode watchdog node_apps_enabled screensaver_enabled suppress_dialogs'.split()
NUMBERS = 'osc_port udp_text_port web_port reset_time screensaver_timeout screensaver_interval'.split()
OTHERS = ('osc_bind udp_text_bind web_bind web_user web_pass hmac_secret allowed_ips start_mode start_app mdns_name '
          'ntp_server reload_schedules start_url').split()
new = yaml.safe_load(open(sys.argv[2]))
old = (yaml.safe_load(open(sys.argv[1])) or {}) if os.path.exists(sys.argv[1]) else {}
new['screensaver_enabled'] = False   # off in the desktop app unless it was switched on: it would cover a video

def is_on(value):   # as in app/nodeapps.py, which root does not run: the kiosk user can change it
    if isinstance(value, (bool, int, float)):
        return value != 0
    text = str(value).strip().lower()
    try:
        return float(text) != 0
    except ValueError:
        return text in ('true', 'on', 'yes')

for name in BOOLEANS + NUMBERS + OTHERS:
    value = old.get(name)
    if value is None:
        continue
    if name in BOOLEANS:   # the desktop app also takes values that were written by hand
        value = is_on(value)
    elif name in NUMBERS:
        try:
            value = int(value)
        except ValueError:
            continue
    elif name == 'allowed_ips' and not isinstance(value, list):
        value = [ip for ip in re.split(r'[\s,;]+', str(value)) if ip]
    if sys.argv[3] == 'true' and name in ('start_url', 'start_mode'):
        continue
    new[name] = value
with open(sys.argv[2] + '.new', 'w') as f:
    yaml.safe_dump(new, f, sort_keys=False, allow_unicode=True)
was = os.stat(sys.argv[2])
os.chown(f.name, was.st_uid, was.st_gid)
os.chmod(f.name, 0o600)
os.replace(f.name, sys.argv[2])
PY
  local ntp
  ntp="$(sudo python3 -c "import yaml; print(yaml.safe_load(open('/etc/avakiosc/config.yaml')).get('ntp_server') or '')")"
  if [[ -n "$ntp" ]]; then sudo /usr/local/sbin/avakiosc-ntp set "$ntp" || echo "WARNING: time server $ntp not set" >&2; fi
}

take_over_apps() {  # $1 = apps folder of the desktop app. Both keep the same description of an app (spec.json)
  local group
  for group in dialout gpio i2c spi; do   # for apps that use the connectors of the Pi
    if id -nG | grep -w "$group" >/dev/null; then sudo usermod -aG "$group" kiosk; fi
  done
  sudo systemctl restart "user@$(id -u kiosk).service"   # knows the new groups only then
  sudo rm -rf /opt/avakiosc/move   # of an earlier try
  sudo mkdir /opt/avakiosc/move
  sudo cp -a "$1/." /opt/avakiosc/move/
  sudo chown -R kiosk:kiosk /opt/avakiosc/move
  sudo chmod 700 /opt/avakiosc/move
  sudo -u kiosk -H env XDG_RUNTIME_DIR="/run/user/$(id -u kiosk)" PYTHONPATH=/opt/avakiosc/app \
    /opt/avakiosc/venv/bin/python - <<'PY' || echo "WARNING: not all apps could be taken over, upload them again in the web admin" >&2
import glob, json, os, shutil, sys
import yaml, nodeapps as n
config = yaml.safe_load(open('/etc/avakiosc/config.yaml'))
n.configure(lambda: bool(config.get('node_apps_enabled')), lambda: set())
failed = False
for path in sorted(glob.glob('/opt/avakiosc/move/state/*.json')):
    name = os.path.basename(path)[:-5]
    if not n.NAME_RE.match(name):
        continue   # .inputs.json, .run.json, .launch.json
    try:
        old = json.load(open(path))
        version = f"/opt/avakiosc/move/versions/{old['current']}"
        if os.path.exists(os.path.join(n.APPS_DIR, name)):
            continue
        spec = json.load(open(version + '/spec.json'))
        os.makedirs(n._work_dir(name), exist_ok=True)
        shutil.copy(version + '/spec.json', n._work_dir(name))
        if os.path.exists(path[:-5] + '.inputs.json'):
            shutil.copy(path[:-5] + '.inputs.json', n._state_file(name, '.inputs.json'))
        os.rename(version + '/app', os.path.join(n.APPS_DIR, name))
        meta = {'port': old['port'], 'autostart': old.get('autostart', True), 'status': 'ready', 'error': None,
                'npm_install': not spec.get('prebuilt'), 'uploaded': old.get('uploaded', '')}
        if old.get('page'):
            meta['page'] = old['page']
        n._write_meta(name, meta)
        n._write_env(name, meta['port'])
        n.set_autostart(name, meta['autostart'])
        if meta['autostart'] and n.may_run(name):
            n.start(name)
        print(f'  App taken over: {name}')
    except Exception as e:
        failed = True
        print(f'  {name}: {e}', file=sys.stderr)
sys.exit(failed)
PY
  sudo rm -rf /opt/avakiosc/move
}

drop_old_browser() {  # renamed first: a power cut while it is deleted must not leave half of a DIR.old
  sudo mv "$DIRECT_VIDEO_DIR.old" "$DIRECT_VIDEO_DIR.gone"
  sudo rm -rf "$DIRECT_VIDEO_DIR.gone"
}

replace_browser() {
  local new="$DIRECT_VIDEO_DIR.new" old="$DIRECT_VIDEO_DIR.old" i
  echo "Replacing the browser..."
  sudo rm -rf "$new" "$DIRECT_VIDEO_DIR.gone"
  sudo mkdir "$new"
  sudo tar --zstd --no-same-owner -xf "$DIRECT_VIDEO" -C "$new"
  sudo chmod -R a+rX,go-w "$new"
  if ldd "$new/chromium/chrome" "$new"/lib/*.so | grep "not found" ||
     ! LD_LIBRARY_PATH="$new/lib" ldd "$(command -v cage)" | grep "$new/lib/" >/dev/null; then
    sudo rm -rf "$new"
    echo "ERROR: this browser does not fit the system. Nothing was changed." >&2
    exit 1
  fi
  sync
  sudo systemctl stop avakiosc.service
  if [[ -d "$DIRECT_VIDEO_DIR" ]]; then sudo mv "$DIRECT_VIDEO_DIR" "$old"; fi
  sudo mv "$new" "$DIRECT_VIDEO_DIR"
  sync
  sudo systemctl restart getty@tty1.service avakiosc.service
  for ((i = 0; i < 90; i++)); do
    if curl -fs -m 2 http://127.0.0.1:9222/json/version >/dev/null; then
      if [[ -d "$old" ]]; then drop_old_browser; fi
      return 0
    fi
    sleep 1
  done
  sudo systemctl stop avakiosc.service
  sudo rm -rf "$DIRECT_VIDEO_DIR"
  sudo mv "$old" "$DIRECT_VIDEO_DIR"
  sudo systemctl restart getty@tty1.service avakiosc.service
  echo "ERROR: the new browser does not start. The old one is back." >&2
  exit 1
}

bring_desktop_back() {
  rm -rf "$TMPDIR_WORK"
  echo "ERROR: the kiosk with direct video output could not be installed. The desktop is back." >&2
  sudo systemctl start lightdm.service || true
}

install_direct_video() {
  find_setup
  if has_kiosk; then
    if [[ "$DIRECT_VIDEO" != installed ]]; then replace_browser; fi
    sudo env AVK_REPO_RAW="$REPO_RAW" bash "$SETUP" --update
  else
    echo "The desktop makes room for the kiosk..."
    # It stays enabled until the kiosk runs, so that it is there again after a power cut
    trap bring_desktop_back EXIT
    sudo systemctl stop lightdm.service || true
    sudo chvt 1 || true
    sudo env AVK_REPO_RAW="$REPO_RAW" KIOSK_USER=kiosk KIOSK_URL="$KIOSK_URL" BROWSER_ENGINE=cage \
      DIRECT_VIDEO_FILE="$DIRECT_VIDEO" bash "$SETUP" --appliance --yes
    sudo systemctl disable lightdm.service >/dev/null 2>&1 || true
    trap 'rm -rf "$TMPDIR_WORK"' EXIT
  fi
  # Has a mark of its own: if it was interrupted, the next run does it
  if ! sudo test -f "$KIOSK_RECORD/taken-over"; then
    echo "Taking over the settings and apps of the desktop app..."
    take_over_settings "$CONFIG_FILE"
    if [[ -d "$HOME/.config/avakiosc/apps/state" ]]; then take_over_apps "$HOME/.config/avakiosc/apps"; fi
    if [[ -d "$HOME/.config/avakiosc/screensaver" ]]; then   # own logo and backgrounds, kept the same way
      sudo mkdir -p /opt/avakiosc/screensaver
      sudo cp -r "$HOME/.config/avakiosc/screensaver/." /opt/avakiosc/screensaver/
      sudo chown -R kiosk:kiosk /opt/avakiosc/screensaver
    fi
    sudo touch "$KIOSK_RECORD/taken-over"
    sudo systemctl restart avakiosc-webadmin.service avakiosc.service
  fi
}

if [[ -n "$DIRECT_VIDEO" ]]; then
  install_direct_video
  echo ""
  echo "AVAkiOSC with direct video output installed successfully."
  echo "  Web admin   : http://$(hostname -I | awk '{print $1}'):$(sudo sed -n 's/^web_port: *//p' /etc/avakiosc/config.yaml)"
  echo "  Config      : /etc/avakiosc/config.yaml"
  echo "  Way back    : bash get-avakiosc.sh --pi --no-direct-video"
  exit 0
fi

# ── Done ──────────────────────────────────────────────────────────────────────
echo ""
echo "AVAkiOSC ${APP_VERSION:-$VERSION} installed successfully."
if pgrep -x "$BINARY" >/dev/null 2>&1; then echo "The AVAkiOSC that runs now is still the old one: restart the Raspberry Pi (sudo reboot)."; fi
echo ""
echo "  Install dir : ${INSTALL_DIR}"
echo "  Config      : ${CONFIG_FILE}"
echo "  Source      : ${APPIMAGE_SOURCE}"
echo "  Desktop BG  : ${DESKTOP_BG}"
echo "  Web admin   : http://$(hostname -I | awk '{print $1}'):8080"
[[ "$AUTOSTART" == "true" ]] && echo "  Autostart   : enabled (launches at next desktop login)"
[[ -n "$RESOLUTION" ]] && echo "  Resolution  : ${RESOLUTION} (effective after reboot)"
echo ""
echo "To start now (without rebooting):"
echo "  LD_LIBRARY_PATH=${INSTALL_DIR} ${INSTALL_DIR}/${BINARY} --no-sandbox &"
echo ""
echo "To update later, press Update in the web admin, or run get-avakiosc.sh --pi again."
