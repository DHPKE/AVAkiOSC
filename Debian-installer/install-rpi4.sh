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
#   --appimage-url URL  Install from a specific AppImage URL instead of latest release
#   --appimage-file PATH Install from a local AppImage file on the Pi instead of downloading
#   --desktop-bg HEX    Desktop background color (default: #000000)
#   --no-autostart      Skip XDG autostart entry
#   --no-slim           Leave the packages and services of the system as they are
#   --no-dsi            Switch off a display on the DSI connector, for a kiosk on HDMI only
#   --help              Show this help
#
# What this script does:
#   1. Downloads the latest arm64 AppImage from GitHub (or uses a provided AppImage URL/file)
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
GITHUB_REPO="DHPKE/AVAkiOSC"
INSTALL_DIR="/opt/AVAkiOSC"
BINARY="avakiosc"
KIOSK_URL="https://example.com"
RESOLUTION=""
AUTOSTART=true
SLIM=true
DSI=true
APPIMAGE_URL_OVERRIDE=""
APPIMAGE_FILE_OVERRIDE=""
DESKTOP_BG="#000000"
APPIMAGE_SOURCE=""
TMPDIR_WORK="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_WORK"' EXIT

# ── Argument parsing ───────────────────────────────────────────────────────────
while [[ $# -gt 0 ]]; do
  case "$1" in
    --url)         KIOSK_URL="$2"; shift 2 ;;
    --resolution)  RESOLUTION="$2"; shift 2 ;;
    --appimage-url) APPIMAGE_URL_OVERRIDE="$2"; shift 2 ;;
    --appimage-file) APPIMAGE_FILE_OVERRIDE="$2"; shift 2 ;;
    --desktop-bg)  DESKTOP_BG="$2"; shift 2 ;;
    --no-autostart) AUTOSTART=false; shift ;;
    --no-slim)     SLIM=false; shift ;;
    --no-dsi)      DSI=false; shift ;;
    --help)
      sed -n '/^# /s/^# //p' "$0" | head -28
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

if [[ ! "$DESKTOP_BG" =~ ^#?[0-9A-Fa-f]{6}$ ]]; then
  echo "ERROR: --desktop-bg must be a 6-digit hex color (example: #000000)." >&2
  exit 1
fi

if [[ "$DESKTOP_BG" != \#* ]]; then
  DESKTOP_BG="#${DESKTOP_BG}"
fi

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
  echo "Fetching latest release info from GitHub..."
  RELEASE_JSON="$(curl -fsSL "https://api.github.com/repos/${GITHUB_REPO}/releases/latest")"
  APPIMAGE_URL="$(echo "$RELEASE_JSON" | grep -o '"browser_download_url": *"[^"]*arm64\.AppImage"' | grep -o 'https://[^"]*')"
  VERSION="$(echo "$RELEASE_JSON" | grep -o '"tag_name": *"[^"]*"' | grep -o 'v[^"]*')"

  if [[ -z "$APPIMAGE_URL" ]]; then
    echo "ERROR: Could not find arm64 AppImage in latest release." >&2
    echo "Check https://github.com/${GITHUB_REPO}/releases" >&2
    exit 1
  fi

  APPIMAGE_SOURCE="latest-release:$APPIMAGE_URL"
  echo "Downloading AVAkiOSC ${VERSION} (arm64)..."
  curl -fL --progress-bar "$APPIMAGE_URL" -o "$APPIMAGE_FILE"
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

# ── Install to /opt/AVAkiOSC ──────────────────────────────────────────────
echo "Installing to ${INSTALL_DIR}..."
sudo mkdir -p "$INSTALL_DIR"
# --remove-destination: replaces the program of a running AVAkiOSC too ("Text file busy" otherwise)
sudo cp -r --remove-destination "$TMPDIR_WORK/squashfs-root/." "$INSTALL_DIR/"
sudo chmod +x "${INSTALL_DIR}/${BINARY}"

# Fix permissions — resources/ is copied as root but must be world-readable
sudo chmod -R a+rX "${INSTALL_DIR}/resources/"
sudo chmod -R a+rX "${INSTALL_DIR}/locales/" 2>/dev/null || true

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
  cat > "$CONFIG_FILE" <<YAML
start_url: "${KIOSK_URL}"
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
test_mode: false
YAML
  chmod 600 "$CONFIG_FILE"
  echo "Config written: ${CONFIG_FILE}"
  echo "  --> Edit web_pass before exposing port 8080 to the network!"
else
  echo "Config already exists, skipping: ${CONFIG_FILE}"
fi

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
  polkitd dbus-user-session shared-mime-info adwaita-icon-theme cloud-init rpi-eeprom raspi-config ca-certificates
  systemd-timesyncd labwc lightdm rpd-common rpd-wayland-core pcmanfm kanshi xwayland network-manager netplan.io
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
    libs="$( (ldd "$INSTALL_DIR/$BINARY" "$INSTALL_DIR"/*.so* || true) 2>/dev/null | awk '/=> \//{ print $3 }' | sort -u \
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

# ── Done ──────────────────────────────────────────────────────────────────────
echo ""
echo "AVAkiOSC ${VERSION} installed successfully."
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
echo "To update later, re-run this script."
