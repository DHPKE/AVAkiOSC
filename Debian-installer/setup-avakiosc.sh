#!/usr/bin/env bash
# setup-avakiosc.sh
# Run as root on Debian 12/13 (or Debian-derived) to install AVAkiOSC.
# Usage: sudo ./setup-avakiosc.sh [options]
#   (no option)    install: checks the hardware, asks once, then installs
#   --yes          do not ask
#   --appliance    leave time zone, locale, time sync and automatic updates alone and install
#                  only what the chosen browser needs (devices like the AMX Enzo)
#   --detect-only  only print the hardware check and browser choice
#   --update       replace the app and service files with those beside this script (a package of AVAkiOSC or
#                  its source), or with the newest published ones; settings are kept
#   --uninstall    remove everything the install added and restore everything it changed
# An install that fails part-way undoes itself.
set -euo pipefail

# Configurable defaults (can be overridden via env or edited after install)
KIOSK_USER_GIVEN="${KIOSK_USER:-}"   # --update and --uninstall look it up when it is not given
KIOSK_USER="${KIOSK_USER:-kiosk}"
KIOSK_URL="${KIOSK_URL:-https://example.com}"
SYSTEM_TIMEZONE="${SYSTEM_TIMEZONE:-Europe/Vienna}"
SYSTEM_LOCALE="${SYSTEM_LOCALE:-de_AT.UTF-8}"
OSC_BIND="${OSC_BIND:-0.0.0.0}"
OSC_PORT="${OSC_PORT:-9000}"
UDP_TEXT_PORT="${UDP_TEXT_PORT:-9100}"
WEBADMIN_BIND="${WEBADMIN_BIND:-0.0.0.0}"
WEBADMIN_PORT="${WEBADMIN_PORT:-8080}"
WEBADMIN_USER="${WEBADMIN_USER:-admin}"
WEBADMIN_PASS="${WEBADMIN_PASS:-changeme}"
# Node.js runtime (node + npm) for uploading Node.js apps via the WebAdmin. Set to "no" to skip;
# it can still be installed later from the WebAdmin. NODE_MAJOR overrides the LTS line (24, or 22 on armv7).
INSTALL_NODEJS="${INSTALL_NODEJS:-yes}"
NODE_MAJOR="${NODE_MAJOR:-}"
# Browser engine: auto (pick from the hardware check below), cage, chromium (on X11), chrome or wpe
BROWSER_ENGINE="${BROWSER_ENGINE:-auto}"
# Install even when no display output is detected (e.g. a monitor-less build box)
FORCE_INSTALL="${FORCE_INSTALL:-no}"
# On-screen keyboard (onboard, over 100 MB of memory): auto installs it only for a touchscreen
TOUCH_KEYBOARD="${TOUCH_KEYBOARD:-auto}"
# Only with BROWSER_ENGINE=cage on a Raspberry Pi 4: a package with a Chromium and a wlroots that show
# videos without the graphics chip (see INSTALL.md). install-rpi4.sh --direct-video sets it.
DIRECT_VIDEO_FILE="${DIRECT_VIDEO_FILE:-}"
DIRECT_VIDEO_DIR=/opt/avakiosc-video
CHROME_DEB_URL="https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb"
VENV_DIR="/opt/avakiosc/venv"
SERVICE_USER="${KIOSK_USER}"
CONFIG_FILE="/etc/avakiosc/config.yaml"
APP_VERSION_FILE=/opt/avakiosc/app/nodeapps.py

# ── Display & browser capability detection ────────────────────────────────────
# Decides, from plain sysfs/procfs facts, whether this machine can show a browser-rendered
# page and which browser engine runs best on it. Deterministic: same hardware, same answer.
#
#   chromium  Chromium on X11 (full feature set: CDP control, on-screen keyboard, xrandr)
#             - "gpu" profile when a 3D-capable GPU driver is present, "software" otherwise
#             - "+lowmem" flags below LOW_MEM_MB of RAM
#   chrome    Google Chrome .deb on X11 (amd64 only, used when Chromium is not installable)
#   cage      Chromium on Cage, a Wayland compositor that shows one program full screen, without
#             X server and on-screen keyboard. Only with BROWSER_ENGINE=cage: measured on a Tinker
#             Board (RK3288, panfrost), X with Openbox was as smooth and needed less CPU.
#   wpe       WPE WebKit (cog) drawing straight to DRM/KMS, no X server at all. Much lighter;
#             preferred on 32-bit ARM SoCs and low-RAM boards that have a GPU (i.MX6, RPi 3...).
#             No on-screen keyboard (onboard needs X11).
#
# AVK_SYS, AVK_DEV, AVK_ARCH, AVK_MEM_MB, AVK_CORES, AVK_APT_CHROMIUM, AVK_APT_COG only exist
# to test this logic against other hardware; leave them unset.
SYS_ROOT="${AVK_SYS:-/sys}"
DEV_ROOT="${AVK_DEV:-/dev}"
LOW_MEM_MB=1536
# DRM drivers whose render node gives working 3D acceleration through Mesa
ACCEL_DRIVERS=" i915 xe amdgpu radeon nouveau vc4 v3d etnaviv lima panfrost panthor msm virtio_gpu vmwgfx "
# ...of those, the ones where Chromium's GPU blocklist is needlessly cautious; force GPU raster there
CHROMIUM_FORCE_GPU_DRIVERS=" i915 xe amdgpu v3d vc4 panfrost "
CHROMIUM_BASE_FLAGS="--no-first-run --disable-infobars --noerrdialogs --disable-session-crashed-bubble --kiosk --start-maximized --force-renderer-accessibility --remote-debugging-port={debug}"
CHROMIUM_LOWMEM_FLAGS="--renderer-process-limit=2 --disable-site-isolation-trials --disk-cache-size=52428800 --disable-features=Translate,MediaRouter"
CAGE_PACKAGES="cage wlr-randr dbus-user-session libgl1-mesa-dri libegl-mesa0 libgbm1"
# What the Chromium of DIRECT_VIDEO_FILE needs: it has no package of its own that would bring it along
DIRECT_VIDEO_PACKAGES="zstd libasound2t64 libatk-bridge2.0-0t64 libatk1.0-0t64 libatomic1 libatspi2.0-0t64 libcairo2 libcups2t64 libdbus-1-3 libdrm2 libegl1 libexpat1 libfontconfig1 libgbm1 libgles2 libglib2.0-0t64 libgtk-3-0t64 libnspr4 libnss3 libpango-1.0-0 libpulse0 libudev1 libx11-6 libxcb1 libxcomposite1 libxdamage1 libxext6 libxfixes3 libxkbcommon0 libxrandr2"
# The decoder writes into memory that the display reads directly; the page lies on a layer of its own
DIRECT_VIDEO_FLAGS="--use-angle=gles --disable-dev-shm-usage --enable-features=WaylandOverlayDelegation --disable-gpu-memory-buffer-video-frames --password-store=basic"
WPE_PACKAGES="cog dbus-user-session libgl1-mesa-dri libegl-mesa0 libgbm1 gstreamer1.0-plugins-base gstreamer1.0-plugins-good gstreamer1.0-plugins-bad gstreamer1.0-libav"

driver_of() {  # driver name behind a /sys/class/drm entry, or nothing
  local link
  link="$(readlink -f "$1/device/driver" 2>/dev/null || true)"
  if [ -n "$link" ]; then basename "$link"; fi
}

probe_hardware() {
  HW_ARCH="${AVK_ARCH:-$(dpkg --print-architecture 2>/dev/null || uname -m)}"
  HW_MEM_MB="${AVK_MEM_MB:-$(( $(awk '/^MemTotal:/{print $2}' /proc/meminfo) / 1024 ))}"
  HW_CORES="${AVK_CORES:-$(nproc)}"
  HW_CONNECTORS=0
  HW_CONNECTED=0
  HW_OUTPUTS=""
  local status name entry drv
  for status in "$SYS_ROOT"/class/drm/card*-*/status; do
    [ -e "$status" ] || continue
    HW_CONNECTORS=$((HW_CONNECTORS + 1))
    if [ "$(cat "$status" 2>/dev/null)" = "connected" ]; then
      HW_CONNECTED=$((HW_CONNECTED + 1))
      name="$(basename "$(dirname "$status")")"
      HW_OUTPUTS="${HW_OUTPUTS:+$HW_OUTPUTS }${name#card*-}"
    fi
  done
  HW_FRAMEBUFFER=no
  if [ -e "$DEV_ROOT/fb0" ]; then HW_FRAMEBUFFER=yes; fi
  HW_DRM_DRIVERS=""
  for entry in "$SYS_ROOT"/class/drm/card[0-9]*; do
    case "$(basename "$entry")" in *-*) continue ;; esac
    [ -e "$entry" ] || continue
    drv="$(driver_of "$entry")"
    case " $HW_DRM_DRIVERS " in *" ${drv:-?} "*) ;; *) HW_DRM_DRIVERS="${HW_DRM_DRIVERS:+$HW_DRM_DRIVERS }${drv:-?}" ;; esac
  done
  HW_GPU_DRIVER=""
  for entry in "$SYS_ROOT"/class/drm/renderD*; do
    [ -e "$entry" ] || continue
    drv="$(driver_of "$entry")"
    case "$ACCEL_DRIVERS" in *" $drv "*) HW_GPU_DRIVER="$drv"; break ;; esac
  done
  HW_GPU_ACCEL=no
  if [ -n "$HW_GPU_DRIVER" ]; then HW_GPU_ACCEL=yes; fi

  HW_TOUCH=no
  if [ -n "${AVK_TOUCH:-}" ]; then
    HW_TOUCH="$AVK_TOUCH"
  elif udevadm info --export-db 2>/dev/null | awk '/^E: ID_INPUT_TOUCHSCREEN=1$/ { found = 1 } END { exit !found }'; then
    HW_TOUCH=yes
  fi

  if [ "$TOUCH_KEYBOARD" = auto ]; then TOUCH_KEYBOARD="$HW_TOUCH"; fi

  if [ "$HW_CONNECTED" -gt 0 ]; then
    HW_DISPLAY=connected
  elif [ "$HW_CONNECTORS" -gt 0 ]; then
    HW_DISPLAY=no-monitor
  elif [ "$HW_FRAMEBUFFER" = yes ]; then
    HW_DISPLAY=framebuffer-only
  else
    HW_DISPLAY=none
  fi
}

apt_has() {  # package has an install candidate for this machine's architecture
  local candidate
  candidate="$(apt-cache policy "$1" 2>/dev/null | awk '/Candidate:/{print $2; exit}')"
  [ -n "$candidate" ] && [ "$candidate" != "(none)" ]
}

can_chromium() { if [ -n "${AVK_APT_CHROMIUM:-}" ]; then [ "$AVK_APT_CHROMIUM" = yes ]; else apt_has chromium; fi; }
can_chrome()   { [ "$HW_ARCH" = amd64 ]; }
can_wpe() {      # cog needs real DRM/KMS outputs and an EGL-capable GPU
  [ "$HW_CONNECTORS" -gt 0 ] && [ "$HW_GPU_ACCEL" = yes ] || return 1
  if [ -n "${AVK_APT_COG:-}" ]; then [ "$AVK_APT_COG" = yes ]; else apt_has cog; fi
}

add_engine() {
  case " $ENGINE_CANDIDATES " in *" $1 "*) ;; *) ENGINE_CANDIDATES="${ENGINE_CANDIDATES:+$ENGINE_CANDIDATES }$1" ;; esac
}

choose_engine() {  # sets ENGINE_CANDIDATES (best first) and ENGINE_REASON
  ENGINE_CANDIDATES=""
  ENGINE_REASON=""
  if [ "$BROWSER_ENGINE" != auto ]; then
    add_engine "$BROWSER_ENGINE"
    ENGINE_REASON="BROWSER_ENGINE=${BROWSER_ENGINE} was set explicitly"
    return 0
  fi
  if can_wpe; then
    case "$HW_ARCH" in
      armhf|armel)
        add_engine wpe
        ENGINE_REASON="32-bit ARM SoC (GPU driver ${HW_GPU_DRIVER}): WPE WebKit on DRM/KMS (no X server) is far lighter than Chromium" ;;
    esac
    if [ -z "$ENGINE_CANDIDATES" ] && [ "$HW_MEM_MB" -lt "$LOW_MEM_MB" ]; then
      add_engine wpe
      ENGINE_REASON="only ${HW_MEM_MB} MB RAM (GPU driver ${HW_GPU_DRIVER}): WPE WebKit needs a fraction of Chromium's memory"
    fi
  fi
  if can_chromium; then
    add_engine chromium
    if [ -z "$ENGINE_REASON" ]; then
      if [ "$HW_GPU_ACCEL" = yes ]; then
        ENGINE_REASON="Chromium with GPU acceleration (${HW_GPU_DRIVER})"
      else
        ENGINE_REASON="no 3D-capable GPU driver found: Chromium with software rendering"
      fi
      if [ "$HW_MEM_MB" -lt "$LOW_MEM_MB" ]; then ENGINE_REASON="${ENGINE_REASON}, low-memory settings (${HW_MEM_MB} MB RAM)"; fi
    fi
  fi
  if can_chrome; then
    add_engine chrome
    if [ -z "$ENGINE_REASON" ]; then ENGINE_REASON="Chromium is not installable here: Google Chrome (amd64)"; fi
  fi
  if can_wpe; then
    add_engine wpe
    if [ -z "$ENGINE_REASON" ]; then ENGINE_REASON="Chromium is not available for ${HW_ARCH}: WPE WebKit"; fi
  fi
  if [ -z "$ENGINE_CANDIDATES" ]; then
    ENGINE_REASON="no browser engine is available for ${HW_ARCH} on this hardware"
  fi
}

chromium_profile() {  # sets BROWSER_PROFILE and CHROMIUM_FLAGS for this hardware
  CHROMIUM_FLAGS="$CHROMIUM_BASE_FLAGS"
  if [ "$HW_GPU_ACCEL" = yes ]; then
    BROWSER_PROFILE=gpu
    case "$CHROMIUM_FORCE_GPU_DRIVERS" in
      *" $HW_GPU_DRIVER "*) CHROMIUM_FLAGS="$CHROMIUM_FLAGS --ignore-gpu-blocklist --enable-gpu-rasterization" ;;
    esac
  else
    BROWSER_PROFILE=software
    CHROMIUM_FLAGS="$CHROMIUM_FLAGS --disable-gpu"
  fi
  # without a limit the cache takes a share of the disk
  [ "$HW_MEM_MB" -lt "$LOW_MEM_MB" ] || CHROMIUM_FLAGS="$CHROMIUM_FLAGS --disk-cache-size=104857600"
  if [ "$HW_MEM_MB" -lt "$LOW_MEM_MB" ]; then
    BROWSER_PROFILE="${BROWSER_PROFILE}+lowmem"
    CHROMIUM_FLAGS="$CHROMIUM_FLAGS $CHROMIUM_LOWMEM_FLAGS"
  fi
  if [ "$BROWSER_BIN" = "$DIRECT_VIDEO_DIR/chromium/chrome" ]; then
    BROWSER_PROFILE="${BROWSER_PROFILE}+direct-video"
    CHROMIUM_FLAGS="$CHROMIUM_FLAGS $DIRECT_VIDEO_FLAGS"
  fi
}

print_hardware_report() {
  echo "Hardware check"
  echo "  Architecture : ${HW_ARCH} (${HW_CORES} cores, ${HW_MEM_MB} MB RAM)"
  echo "  Display      : ${HW_DISPLAY} (${HW_CONNECTED}/${HW_CONNECTORS} outputs connected${HW_OUTPUTS:+: $HW_OUTPUTS}, framebuffer: ${HW_FRAMEBUFFER})"
  echo "  DRM drivers  : ${HW_DRM_DRIVERS:-none}"
  echo "  Touchscreen  : ${HW_TOUCH} (on-screen keyboard: ${TOUCH_KEYBOARD})"
  echo "  GPU 3D accel : ${HW_GPU_ACCEL}${HW_GPU_DRIVER:+ ($HW_GPU_DRIVER)}"
  echo "  Browser      : ${ENGINE_CANDIDATES:-none} (first that installs and passes the render test wins)"
  echo "  Why          : ${ENGINE_REASON}"
}

check_display_or_exit() {
  case "$HW_DISPLAY" in
    none)
      echo "ERROR: this machine has no display output (no DRM/KMS connectors, no /dev/fb0)," >&2
      echo "so a kiosk browser cannot show anything here. Set FORCE_INSTALL=yes to install anyway." >&2
      [ "$FORCE_INSTALL" = yes ] || exit 2 ;;
    no-monitor)
      echo "NOTE: display outputs exist but no monitor is connected right now; connect one before rebooting." ;;
    framebuffer-only)
      echo "NOTE: only a legacy framebuffer (/dev/fb0), no DRM/KMS: Xorg's fbdev driver with software rendering will be used." ;;
  esac
  if [ -z "$ENGINE_CANDIDATES" ]; then
    echo "ERROR: ${ENGINE_REASON}." >&2
    exit 2
  fi
}

unpack_direct_video() {
  log_step "Browser with direct video output"
  # shellcheck disable=SC2086
  apt_install ${CAGE_PACKAGES} ${DIRECT_VIDEO_PACKAGES} || return 1
  tmkdir "$DIRECT_VIDEO_DIR" || return 1
  tar --zstd --no-same-owner -xf "$DIRECT_VIDEO_FILE" -C "$DIRECT_VIDEO_DIR" || return 1
  chown -R root:root "$DIRECT_VIDEO_DIR"
  chmod -R a+rX,go-w "$DIRECT_VIDEO_DIR"
  if ldd "$DIRECT_VIDEO_DIR/chromium/chrome" "$DIRECT_VIDEO_DIR"/lib/*.so | grep "not found"; then return 1; fi
  # Without this one, cage would start with the library of the system and the video would stutter as before
  if ! LD_LIBRARY_PATH="$DIRECT_VIDEO_DIR/lib" ldd "$(command -v cage)" | grep "$DIRECT_VIDEO_DIR/lib/" >/dev/null; then
    echo "The cage of this system needs another version of wlroots than the one in ${DIRECT_VIDEO_FILE}" >&2
    return 1
  fi
}

install_engine() {  # $1 = cage|chromium|chrome|wpe; sets BROWSER_BIN
  case "$1" in
    cage)
      if [ -n "$DIRECT_VIDEO_FILE" ]; then
        unpack_direct_video || return 1
        BROWSER_BIN="$DIRECT_VIDEO_DIR/chromium/chrome"
        return 0
      fi
      # shellcheck disable=SC2086
      apt_install chromium ${CAGE_PACKAGES} || return 1
      BROWSER_BIN=chromium ;;
    chromium)
      DEBIAN_FRONTEND=noninteractive apt install -y --no-install-recommends chromium || return 1
      BROWSER_BIN=chromium ;;
    chrome)
      can_chrome || { echo "Google Chrome is only available for amd64." >&2; return 1; }
      local tmpdeb
      tmpdeb="$(mktemp --suffix=.deb)"
      if ! wget --no-hsts -O "${tmpdeb}" "${CHROME_DEB_URL}" || ! DEBIAN_FRONTEND=noninteractive apt install -y "${tmpdeb}"; then
        rm -f "${tmpdeb}"
        return 1
      fi
      rm -f "${tmpdeb}"
      BROWSER_BIN=google-chrome-stable ;;
    wpe)
      # shellcheck disable=SC2086
      DEBIAN_FRONTEND=noninteractive apt install -y --no-install-recommends ${WPE_PACKAGES} || return 1
      BROWSER_BIN=cog ;;
    *)
      echo "Unknown browser engine: $1 (use auto, cage, chromium, chrome or wpe)" >&2
      return 1 ;;
  esac
}

render_test() {  # $1 = engine: really render a page with the installed browser, as the kiosk user
  local dir rc page bin
  dir="$(mktemp -d)"
  chown "${KIOSK_USER}:" "$dir"
  page='data:text/html,<body style="background:%23128FCF;color:white"><h1>AVAkiOSC render test</h1></body>'
  echo "Render test: $1 ..."
  if [ "$1" = wpe ]; then
    # Headless WPE renders through EGL like the real DRM session; a crash or missing GPU
    # userspace makes cog exit early, while a working engine keeps running until the timeout.
    rc=0
    timeout 20 sudo -u "${KIOSK_USER}" -H "$(command -v dbus-run-session || echo dbus-run-session)" -- \
      "$(command -v cog || echo cog)" --platform=headless "$page" >"$dir/log" 2>&1 || rc=$?
    if [ "$rc" -eq 124 ]; then rm -rf "$dir"; echo "Render test passed (cog kept rendering for 20 s)."; return 0; fi
  else
    bin="$(command -v "${BROWSER_BIN}" || echo "${BROWSER_BIN}")"
    if timeout 120 sudo -u "${KIOSK_USER}" -H "$bin" --headless=new --disable-gpu --no-first-run \
         --user-data-dir="$dir/profile" --window-size=800,600 --screenshot="$dir/shot.png" "$page" >"$dir/log" 2>&1 \
       && [ -s "$dir/shot.png" ] && head -c 8 "$dir/shot.png" | grep -q PNG; then
      rm -rf "$dir"
      echo "Render test passed (page rendered to a screenshot)."
      return 0
    fi
  fi
  echo "Render test FAILED for $1. Last output:" >&2
  tail -n 15 "$dir/log" >&2 || true
  rm -rf "$dir"
  return 1
}

# ── Install record (exact uninstall) ──────────────────────────────────────────
# Before the installer adds or changes anything, it writes it down in STATE_DIR:
#   created / created-dirs    paths that did not exist: removed again (parent dirs only when empty)
#   modified + backup/        paths that existed: put back from the backup
#   pkgs-before, auto-before  installed packages and their auto/manual marks before the install
#   users-before, groups-before  accounts, to drop the ones package scripts add
#   fs-before.*               file list and /etc checksums, for the leftover check after an uninstall
# --uninstall (and a failed install) undo everything from this record.
STATE_DIR="${AVK_STATE_DIR:-/var/lib/avakiosc-install}"
# Where the files of AVAkiOSC come from: AVK_REPO_RAW (an address or a folder; for tests and the old way), else
# the package or source folder that this script is in. Empty for a copy of this script on its own.
source_folder() {  # $1 = this script
  local dir
  dir="$(dirname "$(readlink -f "$1")")/.."
  [ -f "$dir/app/nodeapps.py" ] && [ -f "$dir/app/avakiosc.py" ] && readlink -f "$dir"
}
REPO_RAW="${AVK_REPO_RAW:-$(source_folder "${BASH_SOURCE[0]}" || true)}"
UPDATE_TOOL=/usr/local/sbin/avakiosc-update
GET_SCRIPT=https://github.com/DHPKE/AVAkiOSC/releases/latest/download/get-avakiosc.sh
UNIT_SRC="Debian-installer"
INSTALLER_SRC="Debian-installer/setup-avakiosc.sh"
# nodeapps.py first: an older avakiosc.py starts with a newer one, not the other way round (power cut in an update)
APP_FILES="app/nodeapps.py app/avakiosc.py app/webadmin.py app/screensaver.html player/player.html player/hls.min.js player/hls.LICENSE video/video-decoder.so app/install-node.sh electron/webadmin/pke-logo.svg nodeapps/app-tool.js nodeapps/app-source.js nodeapps/app-flows.js nodeapps/app-data.js nodeapps/app-install.js nodeapps/app-launcher.js nodeapps/app-roomwire.js nodeapps/unzip.js nodeapps/unpack-folder.js"
BASE_PACKAGES="ca-certificates wget curl sudo dbus fonts-dejavu-core python3 python3-venv python3-yaml python3-flask python3-requests python3-websocket python3-click"
# Chromium/Chrome need an X session; WPE does not
X_PACKAGES="xserver-xorg xserver-xorg-legacy xinit openbox x11-xserver-utils unclutter xdotool x11-utils xinput xprintidle dbus-x11"
KEYBOARD_PACKAGES="onboard at-spi2-core dconf-cli"
# Compiler and git for Node.js apps: npm builds native addons (node-gyp) and fetches git dependencies
NODE_PACKAGES="make gcc g++ git"
# System-wide extras of a dedicated kiosk PC; left out with --appliance
SYSTEM_PACKAGES="build-essential unattended-upgrades"
# Paths that change on any running system (package lists, logs, caches): not part of the leftover check
SNAPSHOT_PRUNE='^/(proc|sys|dev|run|tmp|var/tmp|mnt|media|lost\+found)(/|$)|^/var/(log|cache/apt|cache/debconf|cache/ldconfig|lib/apt|lib/dpkg|lib/ucf|lib/systemd|backups)(/|$)'
VERIFY_TIMEOUT="${VERIFY_TIMEOUT:-150}"

log_step() { echo; echo "==> $*"; }

installed_pkgs() {
  dpkg-query -W -f='${db:Status-Status} ${Package}\n' 2>/dev/null | awk '$1 == "installed" { print $2 }' | LC_ALL=C sort -u
}

fs_snapshot() {  # $1 = file prefix: list of paths on the root filesystem, checksums of /etc
  find / -xdev \( -path /proc -o -path /sys -o -path /dev -o -path /run -o -path /tmp \) -prune -o -print 2>/dev/null \
    | grep -v -E "$SNAPSHOT_PRUNE" | grep -v -E "^${STATE_DIR}(/|\$)" | LC_ALL=C sort > "$1.paths"
  find /etc -xdev -type f -print0 2>/dev/null | LC_ALL=C sort -z | xargs -0 md5sum 2>/dev/null > "$1.etc"
}

record_begin() {
  mkdir -p "$STATE_DIR/backup"
  chmod 700 "$STATE_DIR"
  echo "$KIOSK_USER" > "$STATE_DIR/kiosk-user"
  : > "$STATE_DIR/created"; : > "$STATE_DIR/created-dirs"; : > "$STATE_DIR/modified"
  installed_pkgs > "$STATE_DIR/pkgs-before"
  apt-mark showauto 2>/dev/null | LC_ALL=C sort -u > "$STATE_DIR/auto-before"
  cut -d: -f1 /etc/passwd | LC_ALL=C sort > "$STATE_DIR/users-before"
  cut -d: -f1 /etc/group | LC_ALL=C sort > "$STATE_DIR/groups-before"
  echo "${APPLIANCE}" > "$STATE_DIR/appliance"
  # ucf (config files of some packages) keeps rotating backups of its registry
  for f in /var/lib/ucf/hashfile.{1..6} /var/lib/ucf/registry.{1..6}; do track "$f"; done
  fs_snapshot "$STATE_DIR/fs-before"
}

tracked() { grep -qxF "$1" "$STATE_DIR/created" "$STATE_DIR/created-dirs" "$STATE_DIR/modified" 2>/dev/null; }

track() {  # $1 = path about to be created or changed
  local p="$1" parent
  case "$p" in /?*) ;; *) echo "track: not an absolute path: $p" >&2; return 1 ;; esac
  if [ ! -d "$STATE_DIR" ] || tracked "$p"; then return 0; fi
  if [ -e "$p" ] || [ -L "$p" ]; then
    mkdir -p "$STATE_DIR/backup$(dirname "$p")"
    cp -a "$p" "$STATE_DIR/backup$p"
    echo "$p" >> "$STATE_DIR/modified"
  else
    parent="$(dirname "$p")"
    track_parent "$parent"
    echo "$p" >> "$STATE_DIR/created"
  fi
}

track_parent() {  # missing parent dirs are recorded outermost first and only removed when empty
  local d="$1"
  if [ -e "$d" ] || tracked "$d"; then return 0; fi
  track_parent "$(dirname "$d")"
  echo "$d" >> "$STATE_DIR/created-dirs"
}

put() {  # put PATH MODE [OWNER] < content
  local tmp
  track "$1"
  mkdir -p "$(dirname "$1")"
  # in one step: no half file after a power cut, and nothing is written through a link
  tmp="$(mktemp "$(dirname "$1")/.avk-XXXXXX")"
  if ! { cat > "$tmp" && chmod "$2" "$tmp" && { [ -z "${3:-}" ] || chown "$3" "$tmp"; } && sync "$tmp" && mv -fT "$tmp" "$1"; }; then
    rm -f "$tmp"
    return 1
  fi
}

# A file in the home of the kiosk user is written by that user: the pages and apps of that user can put
# links there, and root would follow them.
put_home() {  # put_home PATH MODE < content
  track "$1"
  as_kiosk sh -c 'mkdir -p "${1%/*}" && t=$(mktemp "$1.XXXXXX") && cat > "$t" && chmod "$2" "$t" && sync "$t" && mv -fT "$t" "$1"' sh "$1" "$2" \
    || echo "WARNING: $1 could not be written" >&2
}

installed_user() {  # the user of the installation that is there
  local user="$KIOSK_USER_GIVEN"
  [ -n "$user" ] || user="$(cat "$STATE_DIR/kiosk-user" 2>/dev/null || true)"
  if [ -z "$user" ]; then   # older installers did not write it down: the settings belong to that user
    user="$(stat -c %U "$CONFIG_FILE" 2>/dev/null || true)"
    case "$user" in root|UNKNOWN) user="" ;; esac
  fi
  echo "${user:-kiosk}"
}

use_installed_user() {
  KIOSK_USER="$(installed_user)"
  SERVICE_USER="$KIOSK_USER"
}

unit_for_user() {  # the units name the user "kiosk"; $1 = downloaded unit
  sed -i "s/^User=.*/User=${KIOSK_USER}/; s/^Group=.*/Group=$(id -gn "$KIOSK_USER")/" "$1"
}

tmkdir() {  # a directory of our own (removed with its content on uninstall)
  if [ -d "$1" ]; then return 0; fi
  track "$1"
  mkdir -p "$1"
}

fetch() {  # fetch REPO_PATH DEST
  if [ -d "$REPO_RAW" ]; then cp "$REPO_RAW/$1" "$2"; return; fi
  wget -q --no-hsts --tries=3 --timeout=60 -O "$2" "${REPO_RAW}/$1"
}

# The installed one belongs to the kiosk user: a pipe or a device in its place must not hang root
version_in() {  # $1 = a nodeapps.py
  [ -f "$1" ] || return 0
  timeout 10 sed -n "s/^VERSION = '\([0-9][0-9.]*\)'.*/\1/p" "$1" 2>/dev/null | head -n 1 || true
}

record_version() {  # $1 = version. Root's own note: /opt/avakiosc belongs to the kiosk user
  local file="$STATE_DIR/version"
  if [ ! -d "$STATE_DIR" ] || [ -z "$1" ]; then return 0; fi
  # in one step and on the disk: an empty or half record would let any older version be installed
  echo "$1" > "$file.new" && sync "$file.new" && mv -f "$file.new" "$file" && sync "$STATE_DIR"
}

is_older() {  # $1 = a version, $2 = another one
  [ -n "$1" ] && [ -n "$2" ] && [ "$1" != "$2" ] && [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | head -n 1)" = "$1" ]
}

# The version that runs, as a package: the way back when a new one does not start. Not during an update of
# avakiosc-update: it keeps the old package until the new version has shown that it runs.
save_package() {  # $1 = version
  local dir top part dest="$STATE_DIR/package.tar.gz"
  if [ ! -d "$STATE_DIR" ] || [ -n "${AVK_BY_UPDATE:-}" ]; then return 0; fi
  # downloaded file by file, or no version: an old package would not be the version that runs
  if [ ! -d "$REPO_RAW" ] || [ -z "$1" ]; then rm -f "$dest"; return 0; fi
  dir="$(mktemp -d)"
  top="$dir/avakiosc-kiosk-$1"
  mkdir -p "$top/electron"
  for part in scripts app player video nodeapps packaging Debian-installer config electron/webadmin; do
    if [ -e "$REPO_RAW/$part" ]; then cp -r "$REPO_RAW/$part" "$top/$part"; fi
  done
  find "$dir" -name __pycache__ -prune -exec rm -rf {} +
  echo "$1" > "$top/PACKAGE"
  if tar -czf "$dest.new" --owner=0 --group=0 -C "$dir" "${top##*/}" && sync "$dest.new"; then
    mv -f "$dest.new" "$dest"
  else
    rm -f "$dest.new" "$dest"
    echo "WARNING: no copy of this version was kept: an update from here has no way back." >&2
  fi
  rm -rf "$dir"
}

apt_install() {
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "$@" 9>&-   # see lock_update
}

purge_added() {  # $1 = file of package names: purge those still installed that nothing else needs
  local list remove keep units
  list="$(installed_pkgs | LC_ALL=C comm -12 - <(LC_ALL=C sort -u "$1"))"
  if [ -z "$list" ]; then return 0; fi
  # shellcheck disable=SC2086
  apt-mark auto $list >/dev/null
  # Only hard dependencies count: a package that something merely recommends is removed too
  # (minimal systems such as the Enzo image install without recommends).
  remove="$(apt-get -s -o APT::AutoRemove::RecommendsImportant=false -o APT::AutoRemove::SuggestsImportant=false \
            autoremove 2>/dev/null | awk '/^Remv /{ print $2 }' | LC_ALL=C sort -u \
            | LC_ALL=C comm -12 - <(echo "$list" | LC_ALL=C sort -u))"
  keep="$(echo "$list" | LC_ALL=C comm -23 - <(echo "$remove" | LC_ALL=C sort -u) | tr '\n' ' ')"
  if [ -n "$remove" ]; then
    # Stop their services first: some packages leave them running from deleted files
    # shellcheck disable=SC2086
    units="$(dpkg -L $remove 2>/dev/null | grep -E '^(/usr)?/lib/systemd/system/[^/]+\.(service|socket|timer)$' | xargs -r -n1 basename | sort -u)"
    # shellcheck disable=SC2086
    if [ -n "$units" ]; then systemctl stop $units 2>/dev/null; fi
    # shellcheck disable=SC2086
    DEBIAN_FRONTEND=noninteractive apt-get purge -y $remove
  fi
  if [ -n "${keep// /}" ]; then
    echo "Kept (other installed software needs them): ${keep}"
  fi
}

# ── Display output check ──────────────────────────────────────────────────────
scanout_owners() {  # names of the processes whose framebuffers are shown on an active display pipe
  local st
  for st in /sys/kernel/debug/dri/*/state; do
    [ -r "$st" ] || continue
    awk '/^plane\[/ { crtc = "" }
         /^[ \t]+crtc=/ { crtc = $0 }
         /allocated by = / { if (crtc != "" && crtc !~ /\(null\)/) { sub(/.*allocated by = /, ""); print } }' "$st"
  done
}

shows_frames_of() {  # $1 = process name
  # Not "scanout_owners | grep -q": grep stops at the first match, awk then fails with a broken
  # pipe, and with pipefail a working display counts as a failure.
  local owners
  owners="$(scanout_owners)"
  grep -qx "$1" <<<"$owners"
}

verify_output() {  # $1 = engine: wait until the browser's own frames are on the HDMI/display output
  local owner=cog mounted=no i pid since=0
  case "$1" in wpe) ;; cage) owner=cage ;; *) owner=Xorg ;; esac
  if [ ! -d /sys/kernel/debug/dri ] && mount -t debugfs debugfs /sys/kernel/debug 2>/dev/null; then mounted=yes; fi
  echo "On-screen check: waiting up to ${VERIFY_TIMEOUT} s for ${owner} frames on ${HW_OUTPUTS:-the display} ..."
  for i in $(seq 1 "$VERIFY_TIMEOUT"); do
    if [ -d /sys/kernel/debug/dri ]; then
      if shows_frames_of "$owner"; then
        sleep 5   # still there a moment later (no crash right after the first frame)
        if shows_frames_of "$owner"; then
          echo "On-screen check passed after ${i} s: the display shows frames from ${owner} ($(scanout_owners | sort -u | tr '\n' ' '))."
          [ "$mounted" = no ] || umount /sys/kernel/debug 2>/dev/null || true
          return 0
        fi
      fi
    else
      # no kernel debugfs: the browser must hold the display device open and keep running for 20 s
      pid="$(pgrep -xo "$owner" || true)"
      if [ -n "$pid" ] && ls -l "/proc/$pid/fd" 2>/dev/null | grep -q '/dev/dri/card'; then
        [ "$since" -gt 0 ] || since=$i
        if [ $((i - since)) -ge 20 ]; then
          echo "On-screen check passed: ${owner} drives the display device (kernel debugfs is not available, so the frames themselves were not inspected)."
          return 0
        fi
      else
        since=0
      fi
    fi
    sleep 1
  done
  [ "$mounted" = no ] || umount /sys/kernel/debug 2>/dev/null || true
  echo "On-screen check FAILED: no ${owner} frames on the display after ${VERIFY_TIMEOUT} s." >&2
  journalctl -u avakiosc.service -n 25 --no-pager 2>/dev/null >&2 || true
  return 1
}

browser_answers() {  # cage shows an empty picture without a browser too, so the check above is not enough for it
  local i
  for i in $(seq 1 90); do
    if curl -fs -m 2 http://127.0.0.1:9222/json/version >/dev/null 2>&1; then return 0; fi
    sleep 1
  done
  echo "The browser does not start." >&2
  return 1
}

# ── Install steps ─────────────────────────────────────────────────────────────
configure_system() {  # time sync, time zone, locale, automatic updates: dedicated kiosk PCs only
  log_step "System settings (time sync, time zone ${SYSTEM_TIMEZONE}, locale ${SYSTEM_LOCALE})"
  # shellcheck disable=SC2086
  apt_install ${SYSTEM_PACKAGES}
  tmkdir /etc/systemd/timesyncd.conf.d
  put /etc/systemd/timesyncd.conf.d/avakiosc.conf 0644 <<'TIMESYNC'
[Time]
NTP=0.debian.pool.ntp.org 1.debian.pool.ntp.org 2.debian.pool.ntp.org 3.debian.pool.ntp.org
FallbackNTP=pool.ntp.org
TIMESYNC
  systemctl restart systemd-timesyncd 2>/dev/null || true
  track /etc/localtime; track /etc/timezone
  timedatectl set-timezone "${SYSTEM_TIMEZONE}" || true
  track /etc/locale.gen; track /etc/default/locale; track /usr/lib/locale/locale-archive
  sed -i "s/^# *${SYSTEM_LOCALE} UTF-8/${SYSTEM_LOCALE} UTF-8/" /etc/locale.gen || true
  grep -q "^${SYSTEM_LOCALE}" /etc/locale.gen || echo "${SYSTEM_LOCALE} UTF-8" >> /etc/locale.gen
  locale-gen || true
  update-locale LANG="${SYSTEM_LOCALE}" LC_TIME="${SYSTEM_LOCALE}" || true
}

setup_user() {
  local grp
  # useradd/usermod rewrite the account files and leave the old ones as *- backups
  for f in /etc/passwd- /etc/group- /etc/shadow- /etc/gshadow- /etc/subuid- /etc/subgid-; do track "$f"; done
  if ! id -u "${KIOSK_USER}" >/dev/null 2>&1; then
    # The password stays locked: tty1 autologin needs none, and nobody can log in as this user.
    useradd -m -s /bin/bash "${KIOSK_USER}"
    echo yes > "$STATE_DIR/user-created"
  fi
  # GPU, display and input devices (WPE on DRM/KMS, its idle detection)
  for grp in video render input; do
    getent group "$grp" >/dev/null || continue
    if id -nG "${KIOSK_USER}" | tr ' ' '\n' | grep -qx "$grp"; then continue; fi
    usermod -aG "$grp" "${KIOSK_USER}"
    echo "$grp" >> "$STATE_DIR/groups-added"
  done
  local dir; dir="$(mktemp -d)"
  fetch app/network-tool.py "$dir/network-tool.py"
  fetch app/update-tool.py "$dir/update-tool.py"
  fetch "${UNIT_SRC}/avakiosc-update-resume.service" "$dir/avakiosc-update-resume.service"
  setup_root_actions "$dir/network-tool.py"
  setup_update "$dir/update-tool.py" "$dir/avakiosc-update-resume.service"
  setup_recovery
  rm -rf "$dir"
}

# The helper behind the Update button of the web admin, and what finishes an update that a power cut stopped.
# Both belong to root. $1 = update-tool.py, $2 = the unit
setup_update() {
  put "$UPDATE_TOOL" 0755 root:root < "$1"
  put /etc/systemd/system/avakiosc-update-resume.service 0644 < "$2"
  track /etc/systemd/system/multi-user.target.wants/avakiosc-update-resume.service
  systemctl daemon-reload
  systemctl enable avakiosc-update-resume.service >/dev/null 2>&1 || echo "WARNING: avakiosc-update-resume.service is not enabled" >&2
}

# The only ones the kiosk user may take: restart the services, set the clock and the IP settings, start an update,
# and what setup_recovery installs.
# Also run by --update. $1 = the downloaded network-tool.py: its copy belongs to root, unlike those in /opt/avakiosc
setup_root_actions() {
  put /usr/local/sbin/avakiosc-network 0755 root:root < "$1"
  put /usr/local/sbin/avakiosc-ntp 0755 root:root <<'NTP'
#!/bin/sh
# From AVAkiOSC: the web admin sets the time server of systemd-timesyncd with it, as root through sudo.
#   avakiosc-ntp set <server>   an empty one brings back the servers of the installation
#   avakiosc-ntp sync           asks the time server now
FILE=/etc/systemd/timesyncd.conf.d/zz-avakiosc-webadmin.conf
if ! systemctl cat systemd-timesyncd.service >/dev/null 2>&1; then
  echo "This device does not use systemd-timesyncd, so its time server cannot be set here" >&2
  exit 1
fi
case "$1" in
  sync) ;;
  set)
    case "$2" in
      '') rm -f "$FILE" ;;
      -*|*[!A-Za-z0-9.:-]*) echo "Not the name of a time server" >&2; exit 1 ;;
      *) mkdir -p "${FILE%/*}"
         # the empty line drops the servers of the other files
         printf '[Time]\nNTP=\nNTP=%s\n' "$2" > "$FILE" && chmod 644 "$FILE" ;;
    esac ;;
  *) echo "Usage: avakiosc-ntp set <server> | sync" >&2; exit 1 ;;
esac
exec systemctl restart systemd-timesyncd.service
NTP
  track /etc/systemd/timesyncd.conf.d/zz-avakiosc-webadmin.conf
  put "/etc/sudoers.d/${KIOSK_USER}-limited" 0440 root:root <<SUDO
${KIOSK_USER} ALL=(root) NOPASSWD: /usr/bin/systemctl restart avakiosc.service, /usr/bin/systemctl restart avakiosc-webadmin.service, /bin/systemctl restart avakiosc.service, /bin/systemctl restart avakiosc-webadmin.service, /usr/local/sbin/avakiosc-ntp, /usr/local/sbin/avakiosc-network, /usr/local/sbin/avakiosc-update start, /usr/local/sbin/avakiosc-recover screen, /usr/local/sbin/avakiosc-recover reboot, /usr/local/sbin/avakiosc-recover done
SUDO
  visudo -cf "/etc/sudoers.d/${KIOSK_USER}-limited" >/dev/null
}

# The helper for a browser that does not start any more, and what brings back a device that froze. Also run by --update.
setup_recovery() {
  put /usr/local/sbin/avakiosc-recover 0755 root:root <<'RECOVER'
#!/bin/sh
# From AVAkiOSC: what it does as root, through sudo, when the browser does not start any more.
#   avakiosc-recover screen   starts the screen session (X or Cage) again
#   avakiosc-recover reboot   restarts the device: at most once in 6 hours, and twice until the browser runs again
#   avakiosc-recover done     the browser runs again
PATH=/usr/sbin:/usr/bin:/sbin:/bin
STATE_DIR=/var/lib/avakiosc-install
NOTE=$STATE_DIR/recovery-reboot   # when the last one was, and how many there were without a browser since
PAUSE=21600
MOST=2
refuse() { echo "$*" >&2; exit 1; }
locked() {  # a lock of the kind that apt uses, which flock does not see
  inode=$(stat -c %i "$1" 2>/dev/null) && grep -q ":$inode " /proc/locks
}
last=0 count=0
if [ -f "$NOTE" ]; then read -r last count < "$NOTE"; fi
case "$last" in ''|*[!0-9]*) last=0 ;; esac
case "$count" in ''|*[!0-9]*) count=0 ;; esac
note() { { echo "$1 $2" > "$NOTE" && sync "$NOTE"; } 2>/dev/null; }   # TIME COUNT
if [ "$1" = done ]; then
  [ "$count" -eq 0 ] || note "$last" 0
  exit
fi
if [ -e "$STATE_DIR/update/lock" ] && ! flock -n "$STATE_DIR/update/lock" true; then
  refuse "Not during an update of AVAkiOSC"
fi
case "$1" in
  screen)
    exec systemctl --no-block restart getty@tty1.service ;;
  reboot)
    if locked /var/lib/dpkg/lock-frontend || locked /var/lib/dpkg/lock; then refuse "Not while packages are being installed"; fi
    read -r up _ < /proc/uptime
    [ "${up%%.*}" -ge 600 ] || refuse "The device has only just started"
    [ "$count" -lt "$MOST" ] || refuse "The device was restarted $count times because of this, and that did not help"
    now=$(date +%s)
    # a note from the future: a board without a clock started with an old time. Then the time since its start counts
    since=$((now - last))
    if [ "$since" -lt 0 ]; then since=${up%%.*}; fi
    [ "$since" -ge "$PAUSE" ] || refuse "The device was restarted because of this less than 6 hours ago"
    # without the note there is no limit, so no restart either
    note "$now" $((count + 1)) || refuse "The restart cannot be noted in $STATE_DIR"
    exec systemctl --no-block reboot ;;
  *) refuse "Usage: avakiosc-recover screen | reboot | done" ;;
esac
RECOVER

  # Kernels that give up after a hang stand still for ever by default
  local now ours=/etc/sysctl.d/zz-avakiosc.conf
  now="$(cat "${AVK_PROC:-/proc}/sys/kernel/panic" 2>/dev/null || true)"
  if [ "$now" = 0 ] || [ -f "$ours" ]; then
    put "$ours" 0644 <<'PANIC'
# From AVAkiOSC: restart the device 10 seconds after its kernel has stopped
kernel.panic = 10
PANIC
    sysctl -q -p "$ours" >/dev/null 2>&1 || echo "NOTE: $ours counts from the next start on" >&2
  fi
  # A small board has a watchdog of its own, which restarts it when nothing runs any more. Only when nobody uses it yet
  ours=/etc/systemd/system.conf.d/zz-avakiosc.conf
  if [ -e "${AVK_PROC:-/proc}/device-tree/model" ] && [ -e "${AVK_DEV:-/dev}/watchdog0" ] \
    && { [ -f "$ours" ] || [ "$(systemctl show -p RuntimeWatchdogUSec --value 2>/dev/null)" = 0 ]; }; then
    put "$ours" 0644 <<'WATCHDOG'
# From AVAkiOSC: the built-in watchdog restarts the board when systemd does not run any more
[Manager]
RuntimeWatchdogSec=1min
RebootWatchdogSec=2min
WATCHDOG
  fi
  systemctl daemon-reload
}

setup_mdns() {  # the kiosk by its name (name.local), and its OSC port for apps that search the network; also run by --update
  local f
  if ! command -v avahi-daemon >/dev/null 2>&1; then
    log_step "mDNS (avahi-daemon)"
    installed_pkgs > "$STATE_DIR/pkgs-mdns-before" 2>/dev/null || true
    [ -n "$(find /var/lib/apt/lists -maxdepth 1 -name '*Packages*' 2>/dev/null | head -n 1)" ] || apt-get update -qq || true
    if ! apt_install avahi-daemon; then
      echo "WARNING: avahi-daemon could not be installed: the network does not see the name of this kiosk." >&2
    elif [ -f "$STATE_DIR/pkgs-added" ]; then
      installed_pkgs | LC_ALL=C comm -13 "$STATE_DIR/pkgs-mdns-before" - >> "$STATE_DIR/pkgs-added"
    fi
    rm -f "$STATE_DIR/pkgs-mdns-before"
  fi
  # The web admin writes the name and ports into these
  for f in osc admin; do
    if [ -f "/etc/avahi/services/avakiosc-$f.service" ]; then continue; fi
    put "/etc/avahi/services/avakiosc-$f.service" 0644 "${KIOSK_USER}:${KIOSK_USER}" <<MDNS
<?xml version="1.0" standalone="no"?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group><name>AVAkiOSC $f</name><service><type>_avakiosc-$f._tcp</type><port>9</port></service></service-group>
MDNS
  done
  systemctl enable --now avahi-daemon.service >/dev/null 2>&1 || true
}

setup_console() {  # nothing but the page on the screen, and the right to silence input devices; also run by --update
  local f home
  home="$(getent passwd "${KIOSK_USER}" | cut -d: -f6)"
  tmkdir /etc/systemd/system/getty@tty1.service.d
  put /etc/systemd/system/getty@tty1.service.d/override.conf 0644 <<GETTY
[Unit]
StartLimitIntervalSec=0
[Service]
RestartSec=2
ExecStart=
ExecStart=-/sbin/agetty --skip-login --nonewline --noissue --autologin ${KIOSK_USER} %I \$TERM
Type=simple
GETTY
  put_home "${home}/.bash_profile" 0644 <<'PROFILE'
# Start the kiosk display on tty1
# A setting from config.yaml, or from the last good copy: this runs before AVAkiOSC has repaired a damaged file
setting() {  # KEY DEFAULT
  /opt/avakiosc/venv/bin/python3 - "$1" "$2" 2>/dev/null <<'PY' || echo "$2"
import sys, yaml
for path in ('/etc/avakiosc/config.yaml', '/etc/avakiosc/config.yaml.last'):
    try:
        with open(path, 'rb') as f:
            value = yaml.safe_load(f).get(sys.argv[1])
    except Exception:
        continue
    if value is not None:
        print(value)
        break
else:
    print(sys.argv[2])
PY
}
if [ -z "$DISPLAY" ] && [ "$(tty)" = "/dev/tty1" ]; then
  ENGINE=$(setting browser_engine chromium)
  if [ "$ENGINE" = "wpe" ]; then
    # WPE draws straight to the screen (DRM/KMS) from avakiosc.service; no X server.
    # Keep tty1 blank and swallow keyboard input so nothing reaches a shell.
    setterm --cursor off --blank 0 --powersave off 2>/dev/null
    clear
    exec sleep infinity
  fi
  SERVER=$(setting display_server x11)
  if [ "$SERVER" = "wayland" ]; then
    # Cage ends with the program it was given: sleep keeps it there while avakiosc.service
    # starts, restarts and stops Chromium in it
    setterm --cursor off --blank 0 --powersave off 2>/dev/null
    clear
    # Raspberry Pi 4 with the browser for direct video output: cage needs the wlroots that came with it
    if [ -d /opt/avakiosc-video/lib ]; then
      export LD_LIBRARY_PATH=/opt/avakiosc-video/lib WLR_DRM_FORCE_LIBLIFTOFF=1
    fi
    exec systemd-cat -t cage cage -d -- sleep infinity
  fi
  # prevent multiple instances
  if ! pgrep -u "$USER" -x Xorg >/dev/null 2>&1; then
    # systemd-cat: X writes its messages to the journal and not on the screen
    exec systemd-cat -t xorg /usr/bin/xinit "$HOME/.xinitrc" -- :0
  fi
fi
PROFILE
  # Openbox only keeps windows full screen: no menus, no shortcuts, no frames
  put_home "${home}/.config/openbox/rc.xml" 0644 <<'OPENBOX'
<?xml version="1.0" encoding="UTF-8"?>
<openbox_config xmlns="http://openbox.org/3.4/rc">
  <focus><focusNew>yes</focusNew></focus>
  <desktops><number>1</number><popupTime>0</popupTime></desktops>
  <keyboard></keyboard>
  <mouse></mouse>
  <menu></menu>
  <applications><application class="*"><decor>no</decor></application></applications>
</openbox_config>
OPENBOX
  put_home "${home}/.hushlogin" 0644 </dev/null   # no greeting on the screen
  # Lets the kiosk user silence touchscreens and keyboards (WebAdmin: Block touch, Block the keyboard)
  put /etc/udev/rules.d/90-avakiosc-input.rules 0644 <<'UDEV'
SUBSYSTEM=="input", KERNEL=="event*", ENV{ID_INPUT_TOUCHSCREEN}=="1", GOTO="avakiosc_input"
SUBSYSTEM=="input", KERNEL=="event*", ENV{ID_INPUT_KEYBOARD}=="1", GOTO="avakiosc_input"
GOTO="avakiosc_end"
LABEL="avakiosc_input"
RUN+="/bin/sh -c 'chgrp input /sys%p/device/inhibited && chmod g+w /sys%p/device/inhibited'"
LABEL="avakiosc_end"
UDEV
  udevadm control --reload 2>/dev/null || true
  udevadm trigger --subsystem-match=input 2>/dev/null || true
  # No other text consoles on the kiosk screen
  for f in 2 3 4 5 6; do
    track "/etc/systemd/system/getty@tty${f}.service"
    systemctl mask "getty@tty${f}.service" >/dev/null 2>&1 || true
  done
}

quiet_policies() {  # $1 = folder of the managed policies; a file of its own, so that --update can add it
  # Everything that would open a window or ask a question is refused without asking. AVAkiOSC still
  # loads the address of a refused window in the kiosk window. To let a page use the camera or
  # microphone, add VideoCaptureAllowedUrls / AudioCaptureAllowedUrls.
  put "$1/avakiosc_quiet.json" 0644 <<'POL'
{
  "DownloadRestrictions": 3,
  "PrintingEnabled": false,
  "AllowFileSelectionDialogs": false,
  "DefaultPopupsSetting": 2,
  "DefaultNotificationsSetting": 2,
  "DefaultGeolocationSetting": 2,
  "DefaultWebUsbGuardSetting": 2,
  "DefaultWebBluetoothGuardSetting": 2,
  "DefaultWebHidGuardSetting": 2,
  "DefaultSerialGuardSetting": 2,
  "AudioCaptureAllowed": false,
  "VideoCaptureAllowed": false,
  "TranslateEnabled": false,
  "AutofillAddressEnabled": false,
  "AutofillCreditCardEnabled": false,
  "BrowserSignin": 0,
  "SyncDisabled": true,
  "PromotionsEnabled": false,
  "MetricsReportingEnabled": false,
  "BackgroundModeEnabled": false,
  "ComponentUpdatesEnabled": false
}
POL
}

setup_app() {
  local f home
  home="$(getent passwd "${KIOSK_USER}" | cut -d: -f6)"
  log_step "AVAkiOSC app files"
  tmkdir /opt/avakiosc
  mkdir -p /opt/avakiosc/app /opt/avakiosc/apps
  for f in ${APP_FILES}; do fetch "$f" "/opt/avakiosc/app/${f##*/}"; done
  chmod 755 /opt/avakiosc/app/avakiosc.py /opt/avakiosc/app/webadmin.py /opt/avakiosc/app/install-node.sh

  log_step "Python environment"
  # Flask, PyYAML, requests, websocket-client and click come from Debian (nothing to compile);
  # only the two small pure-Python packages that Debian lacks come from PyPI.
  python3 -m venv --system-site-packages "${VENV_DIR}"
  "${VENV_DIR}/bin/pip" install --no-cache-dir --disable-pip-version-check -q python-osc pychrome
  chown -R "${SERVICE_USER}:${SERVICE_USER}" /opt/avakiosc

  # Node.js apps run as systemd user services of the kiosk user; lingering keeps that user
  # manager (and its D-Bus session bus, used by WPE) running from boot.
  track "/var/lib/systemd/linger/${KIOSK_USER}"
  loginctl enable-linger "${KIOSK_USER}" || true
  if [ "${INSTALL_NODEJS}" = "yes" ]; then
    log_step "Node.js runtime for Node.js apps"
    # shellcheck disable=SC2086
    apt_install ${NODE_PACKAGES}
    sudo -u "${SERVICE_USER}" -H env NODE_MAJOR="${NODE_MAJOR}" NODE_PREFIX=/opt/avakiosc/node \
      bash /opt/avakiosc/app/install-node.sh \
      || echo "WARNING: Node.js install failed; retry later from the WebAdmin (Apps page)."
  fi
  put /etc/profile.d/avakiosc-node.sh 0644 <<'NODEPATH'
# node / npm / npx from the AVAkiOSC Node.js runtime
if [ -d /opt/avakiosc/node/bin ]; then
  PATH="/opt/avakiosc/node/bin:$PATH"
fi
NODEPATH

  # systemd creates it for avakiosc.service (LogsDirectory=): recorded for the uninstall
  track /var/log/avakiosc

  log_step "Services and console autologin"
  for f in avakiosc.service avakiosc-webadmin.service; do
    track "/etc/systemd/system/$f"
    fetch "${UNIT_SRC}/$f" "/etc/systemd/system/$f"
    unit_for_user "/etc/systemd/system/$f"
  done
  track /etc/systemd/system/multi-user.target.wants/avakiosc.service
  track /etc/systemd/system/multi-user.target.wants/avakiosc-webadmin.service

  setup_console

  put_home "${home}/.xinitrc" 0755 <<'XINIT'
#!/bin/sh
# A setting from config.yaml, or from the last good copy
setting() {  # KEY DEFAULT
  /opt/avakiosc/venv/bin/python3 - "$1" "$2" 2>/dev/null <<'PY' || echo "$2"
import sys, yaml
for path in ('/etc/avakiosc/config.yaml', '/etc/avakiosc/config.yaml.last'):
    try:
        with open(path, 'rb') as f:
            value = yaml.safe_load(f).get(sys.argv[1])
    except Exception:
        continue
    if value is not None:
        print(value)
        break
else:
    print(sys.argv[2])
PY
}

# Disable screen blanking / DPMS
xset s off
xset s noblank
xset -dpms

# Apply screen rotation from config (normal|left|right|inverted)
ROTATION=$(setting screen_rotation normal)
if [ "$ROTATION" != "normal" ]; then
  OUTPUT=$(xrandr --query | awk '/ connected/{print $1; exit}')
  [ -n "$OUTPUT" ] && xrandr --output "$OUTPUT" --rotate "$ROTATION"
fi

# Rotate touch input to match the display rotation
case "$ROTATION" in
  left)     MATRIX="0 -1 1 1 0 0 0 0 1" ;;
  right)    MATRIX="0 1 0 -1 0 1 0 0 1" ;;
  inverted) MATRIX="-1 0 1 0 -1 1 0 0 1" ;;
  *)        MATRIX="1 0 0 0 1 0 0 0 1" ;;
esac
xinput list | awk -F'id=' '/slave  pointer/ && !/XTEST/ && tolower($0) ~ /touch/ {split($2,a," "); print a[1]}' | while read -r devid; do
  xinput set-prop "$devid" "Coordinate Transformation Matrix" $MATRIX 2>/dev/null
done

# Hide cursor
unclutter -idle 0.5 -root &

# Launch the on-screen keyboard (auto-shows only when a text field gains focus, via AT-SPI)
VKBD=$(setting virtual_keyboard True)
case "$VKBD" in
  [Tt]rue) command -v onboard >/dev/null && onboard & ;;
esac

# Disable common key combos via xmodmap
if [ -f "$HOME/.Xmodmap" ]; then
  xmodmap "$HOME/.Xmodmap"
fi

# The AVAkiOSC service runs Chromium; openbox keeps the session alive
openbox-session
XINIT

  put_home "${home}/.Xmodmap" 0644 <<'XMAP'
! Map F1-F12 to no-op (best-effort lock-down of the X session)
keysym F1 = VoidSymbol
keysym F2 = VoidSymbol
keysym F3 = VoidSymbol
keysym F4 = VoidSymbol
keysym F5 = VoidSymbol
keysym F6 = VoidSymbol
keysym F7 = VoidSymbol
keysym F8 = VoidSymbol
keysym F9 = VoidSymbol
keysym F10 = VoidSymbol
keysym F11 = VoidSymbol
keysym F12 = VoidSymbol
XMAP
}

configure_engine() {  # $1 = engine: the X session for Chromium/Chrome, and the browser settings
  if [ "$1" = wpe ]; then
    BROWSER_ENGINE_CFG=wpe
    BROWSER_PROFILE=drm
    CHROME_CMD_TEMPLATE="chromium ${CHROMIUM_BASE_FLAGS} '{url}'"
    # dbus-user-session came with the WPE packages: restart the kiosk user's manager so its
    # session bus (cog registers on it, cogctl talks over it) exists now and not only after a reboot
    systemctl restart "user@$(id -u "${KIOSK_USER}").service" 2>/dev/null || true
    return 0
  fi
  if [ "$1" = cage ]; then
    DISPLAY_SERVER_CFG=wayland
    systemctl restart "user@$(id -u "${KIOSK_USER}").service" 2>/dev/null || true
    configure_chromium "$1"
    return 0
  fi
  DISPLAY_SERVER_CFG=x11
  log_step "X session for ${1}"
  # shellcheck disable=SC2086
  apt_install ${X_PACKAGES} || return 1
  # xserver-xorg-legacy's setuid Xorg.wrap lets the autologin xinit session use the console
  put /etc/X11/Xwrapper.config 0644 <<'XWRAP'
allowed_users=anybody
needs_root_rights=yes
XWRAP
  if [ "$TOUCH_KEYBOARD" = yes ]; then configure_keyboard || return 1; fi
  configure_chromium "$1"
}

configure_keyboard() {
  # shellcheck disable=SC2086
  apt_install ${KEYBOARD_PACKAGES} || return 1
  # The on-screen keyboard auto-shows on focused text fields (AT-SPI). The 'user' profile must
  # chain in the 'local' system database, or a minimal install ignores /etc/dconf/db/local.d.
  put /etc/dconf/profile/user 0644 <<'DPROFILE'
user-db:user
system-db:local
DPROFILE
  put /etc/dconf/db/local.d/01-onboard 0644 <<'DCONF'
[org/onboard/auto-show]
enabled=true

[org/onboard/window]
docking-enabled=true
docking-edge='bottom'
DCONF
  track /etc/dconf/db/local
  dconf update || true
}

configure_chromium() {  # $1 = cage|chromium|chrome: browser policies and command line
  # Managed browser policies: lock the UI, home page = kiosk URL
  local policy dir url
  url="$(python3 -c 'import json, sys; print(json.dumps(sys.argv[1]))' "$KIOSK_URL")"
  policy="$(cat <<POL
{
  "HomepageLocation": ${url},
  "HomepageIsNewTabPage": false,
  "RestoreOnStartup": 4,
  "RestoreOnStartupURLs": [${url}],
  "IncognitoModeAvailability": 1,
  "PasswordManagerEnabled": false,
  "BrowserAddPersonEnabled": false,
  "BrowserGuestModeEnabled": false,
  "DefaultBrowserSettingEnabled": false,
  "DisablePrintPreview": true,
  "PromptForDownload": false
}
POL
)"
  dir=/etc/chromium/policies/managed
  [ "$1" != chrome ] || dir=/etc/opt/chrome/policies/managed
  tmkdir "$dir"
  put "$dir/avakiosc_policies.json" 0644 <<<"$policy"
  quiet_policies "$dir"
  BROWSER_ENGINE_CFG=chromium
  chromium_profile
  # accessibility events are only there for the on-screen keyboard
  if [ "$1" = cage ] || [ "$TOUCH_KEYBOARD" != yes ]; then CHROMIUM_FLAGS="${CHROMIUM_FLAGS/ --force-renderer-accessibility/}"; fi
  CHROME_CMD_TEMPLATE="${BROWSER_BIN} ${CHROMIUM_FLAGS} '{url}'"
}

yaml_string() {  # $1 as a YAML value; through a pipe, so that a password is not in the list of processes
  printf '%s' "$1" | python3 -c 'import sys, yaml; sys.stdout.write(yaml.safe_dump(sys.stdin.buffer.read().decode("utf-8", "replace"), default_style=chr(34), allow_unicode=True, width=1000000))'
}

write_config() {
  local url user pass
  url="$(yaml_string "$KIOSK_URL")"
  user="$(yaml_string "$WEBADMIN_USER")"
  pass="$(yaml_string "$WEBADMIN_PASS")"
  tmkdir /etc/avakiosc
  # the copies of an earlier installation must not come back; recorded first, so that they do for an uninstall
  track "${CONFIG_FILE}.last"
  track "${CONFIG_FILE}.bad"
  put "${CONFIG_FILE}" 0600 "${SERVICE_USER}:${SERVICE_USER}" <<YAML
start_mode: "website"
start_url: ${url}
start_app: ""
mdns_name: ""
debug_port: 9222
autostart: true
osc_bind: "${OSC_BIND}"
osc_port: ${OSC_PORT}
udp_text_bind: "${OSC_BIND}"
udp_text_port: ${UDP_TEXT_PORT}
web_bind: "${WEBADMIN_BIND}"
web_port: ${WEBADMIN_PORT}
web_user: ${user}
web_pass: ${pass}
browser_engine: "${BROWSER_ENGINE_CFG}"
browser_profile: "${BROWSER_PROFILE}"
display_server: "${DISPLAY_SERVER_CFG:-x11}"
chrome_cmd_template: "${CHROME_CMD_TEMPLATE}"
reset_time: 3600
screen_rotation: "normal"
virtual_keyboard: $([ "$TOUCH_KEYBOARD" = yes ] && echo true || echo false)
screensaver_enabled: true
screensaver_timeout: 120
screensaver_interval: 60
hide_cursor: false
disable_touch: false
disable_keyboard: false
test_mode: false
always_on_top: false
watchdog: true
hardware_video: true
suppress_dialogs: true
ntp_server: ""
reload_schedules: []
node_apps_enabled: false
YAML
  rm -f "${CONFIG_FILE}.last"
  chown -R "${SERVICE_USER}:${SERVICE_USER}" /etc/avakiosc
}

start_kiosk() {
  systemctl daemon-reload
  systemctl enable avakiosc.service avakiosc-webadmin.service >/dev/null 2>&1
  systemctl restart avakiosc-webadmin.service
  systemctl reset-failed getty@tty1.service 2>/dev/null || true
  systemctl restart getty@tty1.service   # autologin: X for Chromium, a blank console for WPE
  systemctl restart avakiosc.service
}

app_version() {  # of the installed files
  version_in "$APP_VERSION_FILE"
}

report_version() {  # which version the kiosk runs now
  local unit restarts
  sleep 10   # systemd starts a service that ends at once again: it has counted that by then
  for unit in avakiosc.service avakiosc-webadmin.service; do
    restarts="$(systemctl show -p NRestarts --value "$unit" 2>/dev/null || true)"
    if [ "${restarts:-0}" != 0 ] || ! systemctl is-active --quiet "$unit"; then
      echo "AVAkiOSC $(app_version) is installed, but $unit does not run: sudo journalctl -u $unit"
      return 0
    fi
  done
  echo "AVAkiOSC $(app_version) is running."
}

stage_installer() {  # $1 = file: this script, or the latest one when this is the saved copy
  if [ -f "$0" ] && grep -q "AVAkiOSC" "$0" 2>/dev/null && [ "$(readlink -f "$0")" != "$(readlink -f "$STATE_DIR/setup-avakiosc.sh")" ]; then
    cp "$0" "$1"
  else
    fetch "${INSTALLER_SRC}" "$1" && [ -s "$1" ]
  fi
}

save_installer_copy() {  # $1 = from stage_installer; kept for --uninstall, which then works offline
  local dest="$STATE_DIR/setup-avakiosc.sh"
  install -m 0700 "$1" "$dest.new"
  sync "$dest.new"
  mv -f "$dest.new" "$dest"
}

do_install() {
  local engine copy
  if [ -f "$STATE_DIR/complete" ]; then
    echo "AVAkiOSC is already installed. Use --update for the latest app files, or --uninstall first." >&2
    exit 1
  fi
  if [ -d "$STATE_DIR" ]; then
    echo "An earlier AVAkiOSC installation did not finish; undoing it first."
    # in a shell of its own: it switches "set -e" off, and it is about the user of that installation
    ( KIOSK_USER_GIVEN=""; do_uninstall ) || true
  fi
  if [ -f /etc/systemd/system/avakiosc.service ]; then
    echo "NOTE: AVAkiOSC was installed before by an older installer (no install record);"
    echo "      --uninstall will only remove what this run adds."
  fi

  log_step "Recording the current state (for an exact uninstall)"
  record_begin
  TXN_ACTIVE=1

  log_step "Base packages"
  # shellcheck disable=SC2086
  apt_install ${BASE_PACKAGES}
  if [ "${APPLIANCE}" != yes ]; then configure_system; fi
  setup_user
  setup_mdns
  setup_app

  # Browser: try the candidates from the hardware check in order. With a monitor connected, a
  # candidate only counts when its frames really show up on the display; without one, it has
  # to render a page off-screen. A candidate that fails is removed again.
  SELECTED_ENGINE=""
  for engine in ${ENGINE_CANDIDATES}; do
    log_step "Browser: ${engine}"
    installed_pkgs > "$STATE_DIR/pkgs-engine-before"
    if install_engine "$engine" && configure_engine "$engine"; then
      write_config
      if [ "$HW_DISPLAY" = connected ]; then
        start_kiosk
        if verify_output "$engine" && { [ -z "$DIRECT_VIDEO_FILE" ] || browser_answers; }; then SELECTED_ENGINE="$engine"; break; fi
        systemctl stop avakiosc.service || true
      elif render_test "$engine"; then
        SELECTED_ENGINE="$engine"
        start_kiosk
        echo "NOTE: no monitor is connected, so the on-screen check was skipped."
        break
      fi
    fi
    echo "-> ${engine} does not work on this machine; removing it and trying the next option."
    installed_pkgs | LC_ALL=C comm -13 "$STATE_DIR/pkgs-engine-before" - > "$STATE_DIR/pkgs-engine-new"
    purge_added "$STATE_DIR/pkgs-engine-new" || true
  done
  rm -f "$STATE_DIR/pkgs-engine-before" "$STATE_DIR/pkgs-engine-new"
  if [ -z "${SELECTED_ENGINE}" ]; then
    echo "ERROR: none of [${ENGINE_CANDIDATES}] could show a page on this machine." >&2
    exit 1
  fi

  put /etc/avakiosc/hardware-report.txt 0644 "${SERVICE_USER}:${SERVICE_USER}" <<REPORT
# Written by setup-avakiosc.sh on $(date '+%Y-%m-%d %H:%M')
$(print_hardware_report)
  Installed    : ${SELECTED_ENGINE} (${BROWSER_PROFILE})
REPORT

  # Finish the record: what this install added
  installed_pkgs | LC_ALL=C comm -13 "$STATE_DIR/pkgs-before" - > "$STATE_DIR/pkgs-added"
  cut -d: -f1 /etc/passwd | LC_ALL=C sort | LC_ALL=C comm -13 "$STATE_DIR/users-before" - | grep -vx "${KIOSK_USER}" > "$STATE_DIR/users-added" || true
  cut -d: -f1 /etc/group | LC_ALL=C sort | LC_ALL=C comm -13 "$STATE_DIR/groups-before" - | grep -vx "${KIOSK_USER}" > "$STATE_DIR/groups-new" || true
  copy="$(mktemp)"
  if stage_installer "$copy"; then save_installer_copy "$copy"; else echo "WARNING: no copy of this script was kept for --uninstall: keep the script." >&2; fi
  rm -f "$copy"
  local version
  version="$(app_version)"
  save_package "$version"   # before the record: cut off in between, the record names the older one
  record_version "$version"
  date '+%Y-%m-%d %H:%M:%S' > "$STATE_DIR/complete"
  TXN_ACTIVE=0

  echo
  echo "Installation finished. Browser: ${SELECTED_ENGINE} (${BROWSER_PROFILE}); details in /etc/avakiosc/hardware-report.txt."
  echo "Packages added: $(wc -l < "$STATE_DIR/pkgs-added"); remove everything again with: ${STATE_DIR}/setup-avakiosc.sh --uninstall"
  echo "WebAdmin: http://<this device>:${WEBADMIN_PORT}  (user/pass ${WEBADMIN_USER}/${WEBADMIN_PASS}: change it)"
  echo "OSC on ${OSC_BIND}:${OSC_PORT}; UDP text on ${OSC_BIND}:${UDP_TEXT_PORT}."
  report_version
}

# without the lock of lock_update: a process of the kiosk user must not be able to hold it
as_kiosk() { runuser -u "$KIOSK_USER" -- "$@" 9>&-; }

# /opt/avakiosc belongs to the kiosk user, who can put a link in place of a folder: root does not write there.
# The files arrive on stdin, because the downloads are for root only.
stage_app() {  # $1 = folder with the downloads: each file beside the one it is going to replace
  local f mode
  [ -L /opt/avakiosc/app ] || chown -h "${SERVICE_USER}:" /opt/avakiosc/app
  for f in ${APP_FILES}; do
    case "$f" in app/avakiosc.py|app/webadmin.py|app/install-node.sh) mode=0755 ;; *) mode=0644 ;; esac
    as_kiosk sh -c 'rm -f "$1" && cat > "$1" && chmod "$2" "$1"' sh "/opt/avakiosc/app/${f##*/}.new" "$mode" < "$1/${f##*/}" || return 1
  done
}

download_update() {  # $1 = folder
  local f
  for f in ${APP_FILES} app/network-tool.py app/update-tool.py "${UNIT_SRC}/avakiosc.service" "${UNIT_SRC}/avakiosc-webadmin.service" \
           "${UNIT_SRC}/avakiosc-update-resume.service"; do
    fetch "$f" "$1/${f##*/}" && [ -s "$1/${f##*/}" ] || return 1
  done
  if [ -d "$STATE_DIR" ]; then stage_installer "$1/setup-avakiosc.sh" || return 1; fi
}

update_busy() {  # an update of avakiosc-update is under way, and this is not its own call
  [ -z "${AVK_BY_UPDATE:-}" ] || return 1
  case "$(systemctl show -p ActiveState --value avakiosc-update.service 2>/dev/null || true)" in
    active|activating) echo "An update of AVAkiOSC is running: wait until it has ended." >&2 ;;
    *) return 1 ;;
  esac
}

# The lock of avakiosc-update: while one of the two works, the other one must not. Not during its own call,
# which has it already.
lock_update() {
  if [ -n "${AVK_BY_UPDATE:-}" ] || [ ! -d "$STATE_DIR" ]; then return 0; fi
  ( umask 077; mkdir -p "$STATE_DIR/update" )
  exec 9>>"$STATE_DIR/update/lock"
  if ! flock -n 9; then
    echo "An update of AVAkiOSC is running: wait until it has ended." >&2
    return 1
  fi
}

# This script on its own (the copy kept for --uninstall): the newest published package does the update
update_with_newest() {
  local dir root rc=0 yes=""
  if [ "${ASSUME_YES:-no}" = yes ]; then yes=--yes; fi
  dir="$(mktemp -d)"
  if [ ! -x "$UPDATE_TOOL" ]; then   # the first update from 0.2.5 or older
    if ! wget -q --no-hsts --tries=3 --timeout=60 -O "$dir/get-avakiosc.sh" "$GET_SCRIPT" || [ ! -s "$dir/get-avakiosc.sh" ]; then
      rm -rf "$dir"
      echo "ERROR: the download failed (is there a network?). Nothing was changed." >&2
      return 1
    fi
    bash "$dir/get-avakiosc.sh" --update $yes || rc=$?
    rm -rf "$dir"
    return "$rc"
  fi
  if ! root="$("$UPDATE_TOOL" fetch "$dir")"; then
    rm -rf "$dir"
    echo "ERROR: nothing was changed." >&2
    return 1
  fi
  bash "$root/scripts/setup-avakiosc.sh" --update $yes || rc=$?
  rm -rf "$dir"
  return "$rc"
}

do_update() {
  local tmp f version recorded
  if [ ! -f /etc/systemd/system/avakiosc.service ]; then
    echo "AVAkiOSC is not installed." >&2
    exit 1
  fi
  if update_busy; then exit 1; fi
  if [ -z "$REPO_RAW" ]; then update_with_newest; return; fi   # the script that it starts takes the lock
  if ! lock_update; then exit 1; fi
  use_installed_user
  if ! id -u "$KIOSK_USER" >/dev/null 2>&1; then
    echo "ERROR: there is no user ${KIOSK_USER}. Give the user of the kiosk: sudo KIOSK_USER=name bash $0 --update" >&2
    exit 1
  fi
  tmp="$(mktemp -d)"
  log_step "Downloading the latest AVAkiOSC files"
  if ! download_update "$tmp"; then   # all of it before anything is replaced
    rm -rf "$tmp"
    echo "ERROR: the download failed (is there a network?). Nothing was changed." >&2
    exit 1
  fi
  # a get-avakiosc.sh that was kept from an earlier release: going back is not done by the way
  recorded="$(cat "$STATE_DIR/version" 2>/dev/null || true)"
  version="$(version_in "$tmp/nodeapps.py")"
  if [ -z "${AVK_BY_UPDATE:-}" ] && [ "${ASSUME_YES:-no}" != yes ] && is_older "$version" "$recorded"; then
    rm -rf "$tmp"
    echo "ERROR: AVAkiOSC $recorded is installed, and this would put back the older $version. Nothing was changed." >&2
    echo "If that is what you want, add --yes: --update --yes" >&2
    exit 1
  fi
  if ! stage_app "$tmp"; then
    rm -rf "$tmp"
    echo "ERROR: /opt/avakiosc/app cannot be written (disk full?). AVAkiOSC was not changed." >&2
    exit 1
  fi
  sync   # a full disk or a power cut must not leave half of a file, or of the version
  for f in ${APP_FILES}; do as_kiosk mv -f "/opt/avakiosc/app/${f##*/}.new" "/opt/avakiosc/app/${f##*/}"; done
  [ -e /opt/avakiosc/apps ] || [ -L /opt/avakiosc/apps ] || mkdir -p /opt/avakiosc/apps
  chown -h "${SERVICE_USER}:${SERVICE_USER}" /opt/avakiosc/apps
  # AVAkiOSC replaces the settings in one step and keeps copies next to them: it has to own the folder
  if [ -d "${CONFIG_FILE%/*}" ]; then chown "${SERVICE_USER}:${SERVICE_USER}" "${CONFIG_FILE%/*}"; fi
  for f in avakiosc.service avakiosc-webadmin.service; do
    unit_for_user "$tmp/$f"
    put "/etc/systemd/system/$f" 0644 < "$tmp/$f"
  done
  # new with LogsDirectory= in the unit: ours to remove on uninstall, even if it is there already
  if [ -d "$STATE_DIR" ] && ! tracked /var/log/avakiosc; then echo /var/log/avakiosc >> "$STATE_DIR/created"; fi
  if [ ! -x "${VENV_DIR}/bin/python" ]; then
    echo "WARNING: ${VENV_DIR} is missing; reinstall AVAkiOSC." >&2
  fi
  if [ -d "$STATE_DIR" ]; then
    save_installer_copy "$tmp/setup-avakiosc.sh"
    echo "$KIOSK_USER" > "$STATE_DIR/kiosk-user"
  fi
  setup_root_actions "$tmp/network-tool.py"
  setup_update "$tmp/update-tool.py" "$tmp/avakiosc-update-resume.service"
  setup_recovery
  rm -rf "$tmp"
  setup_mdns
  setup_console
  # the settings belong to the kiosk user: only a real file, and not for ever
  if [ -f "${CONFIG_FILE}" ] && timeout 10 grep -q '^browser_engine: *"\?wpe' "${CONFIG_FILE}" && ! dpkg -s gstreamer1.0-plugins-bad gstreamer1.0-libav >/dev/null 2>&1; then
    log_step "Installing what WPE needs to play videos and streams"
    apt-get update -qq || true
    apt_install gstreamer1.0-plugins-bad gstreamer1.0-libav || echo "NOTE: that did not work. Everything else is updated, but WPE cannot play streams yet." >&2
  fi
  for f in /etc/chromium/policies/managed /etc/opt/chrome/policies/managed; do
    if [ -f "$f/avakiosc_policies.json" ]; then quiet_policies "$f"; fi
  done
  log_step "Restarting AVAkiOSC (settings are kept)"
  systemctl daemon-reload
  systemctl try-restart avakiosc-webadmin.service avakiosc.service || true
  save_package "$version"   # before the record: cut off in between, the record names the older one
  record_version "$version"
  # done by hand: an update that was cut off earlier must not come back
  if [ -z "${AVK_BY_UPDATE:-}" ]; then rm -f "$STATE_DIR/update/pending.json"; fi
  echo "AVAkiOSC updated."
  report_version
}

leftover_report() {
  local new gone changed
  fs_snapshot "$STATE_DIR/fs-after"
  new="$(LC_ALL=C comm -13 "$STATE_DIR/fs-before.paths" "$STATE_DIR/fs-after.paths")"
  gone="$(LC_ALL=C comm -23 "$STATE_DIR/fs-before.paths" "$STATE_DIR/fs-after.paths")"
  changed="$(awk 'NR == FNR { sum[$2] = $1; next } ($2 in sum) && sum[$2] != $1 { print $2 }' \
             "$STATE_DIR/fs-before.etc" "$STATE_DIR/fs-after.etc")"
  log_step "Leftover check (compared with the system before the install)"
  if [ -z "$new$gone$changed" ]; then
    echo "Clean: no file added, removed or changed outside logs and package lists."
    return 0
  fi
  echo "Differences (they may also come from other software changed since the install):"
  if [ -n "$new" ]; then echo "  added:";   echo "$new"     | head -50 | sed 's/^/    /'; fi
  if [ -n "$gone" ]; then echo "  missing:"; echo "$gone"    | head -50 | sed 's/^/    /'; fi
  if [ -n "$changed" ]; then echo "  changed:"; echo "$changed" | head -50 | sed 's/^/    /'; fi
}

# The kiosk user can put a link in place of a folder in its home: what is there is removed and restored as that
# user, so that root does not follow it.
in_kiosk_home() {  # $1 = path; kiosk_home is set by do_uninstall
  [ -n "$kiosk_home" ] || return 1
  case "$1" in "$kiosk_home"/*) return 0 ;; *) return 1 ;; esac
}

remove_recorded() {  # $1 = path
  if in_kiosk_home "$1"; then as_kiosk rm -rf -- "$1" </dev/null; else rm -rf -- "$1"; fi
}

restore_recorded() {  # $1 = path; the backups are for root only, so they arrive on stdin
  remove_recorded "$1"
  if in_kiosk_home "$1"; then
    tar -C "$STATE_DIR/backup${1%/*}" -cf - -- "${1##*/}" | as_kiosk tar -C "${1%/*}" -xpf -
  else
    cp -a "$STATE_DIR/backup$1" "$1"
  fi
}

remove_recorded_dirs() {  # those that are empty
  tac "$STATE_DIR/created-dirs" | while IFS= read -r p; do
    if in_kiosk_home "$p"; then as_kiosk rmdir -- "$p" </dev/null 2>/dev/null; else rmdir -- "$p" 2>/dev/null; fi
  done
}

do_uninstall() {  # undo everything in the install record; keeps going past individual errors
  set +e
  local p uid g restore_locale=no kiosk_home=""
  if [ ! -d "$STATE_DIR" ]; then
    echo "No install record in ${STATE_DIR}: this AVAkiOSC was installed by an older installer." >&2
    return 3
  fi
  use_installed_user
  kiosk_home="$(getent passwd "${KIOSK_USER}" | cut -d: -f6)"
  kiosk_home="${kiosk_home%/}"
  [ -f "$STATE_DIR/pkgs-added" ] || installed_pkgs | LC_ALL=C comm -13 "$STATE_DIR/pkgs-before" - > "$STATE_DIR/pkgs-added"
  [ -f "$STATE_DIR/users-added" ] || cut -d: -f1 /etc/passwd | LC_ALL=C sort | LC_ALL=C comm -13 "$STATE_DIR/users-before" - | grep -vx "${KIOSK_USER}" > "$STATE_DIR/users-added"
  [ -f "$STATE_DIR/groups-new" ] || cut -d: -f1 /etc/group | LC_ALL=C sort | LC_ALL=C comm -13 "$STATE_DIR/groups-before" - | grep -vx "${KIOSK_USER}" > "$STATE_DIR/groups-new"

  log_step "Stopping AVAkiOSC"
  systemctl disable --now avakiosc.service avakiosc-webadmin.service >/dev/null 2>&1
  systemctl disable avakiosc-update-resume.service >/dev/null 2>&1
  rm -rf /run/avakiosc-update
  if id -u "${KIOSK_USER}" >/dev/null 2>&1 && [ -f "$STATE_DIR/user-created" ]; then
    systemctl --user -M "${KIOSK_USER}@" stop 'avakiosc-app@*' >/dev/null 2>&1
  fi

  log_step "Removing the files it added and restoring the ones it changed"
  grep -qx /etc/locale.gen "$STATE_DIR/modified" && restore_locale=yes
  tac "$STATE_DIR/created" | while IFS= read -r p; do
    case "$p" in /?*) remove_recorded "$p" ;; esac
  done
  tac "$STATE_DIR/modified" | while IFS= read -r p; do
    case "$p" in /?*) restore_recorded "$p" ;; esac
  done
  remove_recorded_dirs
  rm -rf "$DIRECT_VIDEO_DIR".new "$DIRECT_VIDEO_DIR".old "$DIRECT_VIDEO_DIR".gone   # of install-rpi4.sh, after a power cut
  systemctl daemon-reload
  systemctl reset-failed getty@tty1.service 2>/dev/null
  systemctl restart getty@tty1.service   # back to the normal console login

  if id -u "${KIOSK_USER}" >/dev/null 2>&1; then
    if [ -f "$STATE_DIR/user-created" ]; then
      log_step "Removing the user ${KIOSK_USER}"
      uid="$(id -u "${KIOSK_USER}")"
      loginctl disable-linger "${KIOSK_USER}" 2>/dev/null
      systemctl stop "user@${uid}.service" 2>/dev/null
      loginctl terminate-user "${KIOSK_USER}" 2>/dev/null
      pkill -KILL -u "${KIOSK_USER}" 2>/dev/null; sleep 2
      userdel -r "${KIOSK_USER}" 2>/dev/null || { pkill -KILL -u "${KIOSK_USER}"; sleep 2; userdel -r -f "${KIOSK_USER}"; }
      rm -rf "/var/lib/systemd/linger/${KIOSK_USER}"
    else
      while IFS= read -r g; do gpasswd -d "${KIOSK_USER}" "$g" >/dev/null 2>&1; done < <(cat "$STATE_DIR/groups-added" 2>/dev/null)
    fi
  fi

  log_step "Removing the packages AVAkiOSC installed"
  purge_added "$STATE_DIR/pkgs-added"
  # apt marks packages that were requested by name as manually installed: put the old marks back
  p="$(apt-mark showmanual 2>/dev/null | LC_ALL=C sort -u | LC_ALL=C comm -12 - "$STATE_DIR/auto-before" | tr '\n' ' ')"
  # shellcheck disable=SC2086
  if [ -n "${p// /}" ]; then apt-mark auto $p >/dev/null; fi
  # accounts that package scripts created (packages leave them behind on purpose)
  while IFS= read -r p; do [ -n "$p" ] && userdel "$p" 2>/dev/null; done < "$STATE_DIR/users-added"
  while IFS= read -r p; do [ -n "$p" ] && getent group "$p" >/dev/null && groupdel "$p" 2>/dev/null; done < "$STATE_DIR/groups-new"
  # userdel and the package purge rewrite these once more: the account files' *- backups (they
  # would name the removed accounts) and ucf's registry backups. Put them back again.
  for p in /etc/passwd- /etc/group- /etc/shadow- /etc/gshadow- /etc/subuid- /etc/subgid- \
           /var/lib/ucf/hashfile.{1..6} /var/lib/ucf/registry.{1..6}; do
    if grep -qx "$p" "$STATE_DIR/modified"; then rm -f "$p"; cp -a "$STATE_DIR/backup$p" "$p"
    elif grep -qx "$p" "$STATE_DIR/created"; then rm -f "$p"; fi
  done
  remove_recorded_dirs
  if [ "$restore_locale" = yes ]; then locale-gen >/dev/null 2>&1; fi
  systemctl try-restart systemd-timesyncd 2>/dev/null
  systemctl daemon-reload

  leftover_report
  rm -rf "$STATE_DIR"
  for p in /etc/systemd/network/05-avakiosc-*.network; do
    if [ -e "$p" ]; then echo "The IP settings from the web admin stay, so that this device keeps its address: $p"; fi
  done
  echo
  echo "AVAkiOSC removed."
  return 0
}

on_exit() {
  local rc=$?
  if [ "$rc" -ne 0 ] && [ "${TXN_ACTIVE:-0}" = 1 ]; then
    TXN_ACTIVE=0
    echo
    echo "Installation failed (exit ${rc}): undoing everything it changed." >&2
    do_uninstall
    echo "The system is back to its state before the installation." >&2
  fi
  exit "$rc"
}

# ── Main ──────────────────────────────────────────────────────────────────────
# Sourcing this file (tests) only defines the functions above.
if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
  return 0
fi

ACTION=install
APPLIANCE=no
ASSUME_YES=no
for arg in "$@"; do
  case "$arg" in
    --detect-only) ACTION=detect ;;
    --update)      ACTION=update ;;
    --uninstall)   ACTION=uninstall ;;
    --appliance)   APPLIANCE=yes ;;
    --yes|-y)      ASSUME_YES=yes ;;
    -h|--help)     sed -n '2,13p' "$0"; exit 0 ;;
    *) echo "Unknown option: $arg (see --help)" >&2; exit 1 ;;
  esac
done

if [ "$ACTION" != detect ] && [ "$(id -u)" -ne 0 ]; then
  echo "Run as root (sudo)." >&2
  exit 1
fi
case "$ACTION" in
  update)    do_update; exit 0 ;;
  uninstall) if update_busy || ! lock_update; then exit 1; fi; do_uninstall; exit $? ;;
esac

if [ "$ACTION" = install ] && [ -z "$REPO_RAW" ]; then
  echo "ERROR: the files of AVAkiOSC are not beside this script. Install with get-avakiosc.sh, or from the source folder." >&2
  exit 1
fi

probe_hardware
if [ "$(id -u)" -eq 0 ]; then
  apt-get update -qq || true   # package availability below must reflect current lists
fi
choose_engine
print_hardware_report
if [ "$ACTION" = detect ]; then
  exit 0
fi
check_display_or_exit

echo
echo "AVAkiOSC installer"
echo "This will create a kiosk user '${KIOSK_USER}', install the browser chosen above,"
echo "and deploy the AVAkiOSC services (OSC, UDP text, WebAdmin)."
if [ "${INSTALL_NODEJS}" = "yes" ]; then
  echo "It also installs the Node.js LTS runtime (node + npm) to /opt/avakiosc/node for Node.js apps."
fi
if [ "${APPLIANCE}" = yes ]; then
  echo "Appliance mode: time zone, locale, time sync and automatic updates stay as they are."
fi
echo "Everything it adds or changes is recorded; '$0 --uninstall' undoes it."
if [ "${ASSUME_YES}" != yes ]; then
  read -rp "Continue? [y/N] " answer
  if [[ "${answer,,}" != "y" ]]; then
    echo "Aborted."
    exit 1
  fi
fi

TXN_ACTIVE=0
trap on_exit EXIT
do_install
