#!/usr/bin/env bash
# install-sbc.sh - turns a small ARM board into an AVAkiOSC kiosk, with as little else as possible.
#
# Boards:  ASUS Tinker Board (Armbian minimal, tested)
#          Raspberry Pi 4 and 5 (Raspberry Pi OS Lite 64-bit, NOT TESTED on the hardware yet)
# Usage:   sudo ./install-sbc.sh --url https://example.com [options]
#   --url URL          start page
#   --password PASS    password of the web admin (default: changeme)
#   --touch            install the on-screen keyboard although no touchscreen is connected now
#   --no-slim          leave the operating system as it is
#   --slim-only        only slim down and quieten a system that has AVAkiOSC already
#   --keep-compiler    keep gcc, make and git (Node.js apps with native modules need them)
#   --dry-run          with --slim-only: show what would be removed, change nothing
#   --report           print size, memory, CPU and log figures, change nothing
#   --yes              do not ask
#
# Steps: 1. setup-avakiosc.sh (Chromium on a bare X server with Openbox, no desktop)
#        2. quiet boot: no kernel text, logo, login prompt or cursor on the screen
#        3. slim down: packages, documentation, translations, firmware of other hardware, services
#        4. limits for logs and caches
# "setup-avakiosc.sh --uninstall" removes AVAkiOSC, but does not bring back what step 3 removed
# (listed in /var/lib/avakiosc-slim/removed-packages).
set -euo pipefail

REPO_RAW="${AVK_REPO_RAW:-}"   # for tests and the old way; else setup-avakiosc.sh is beside this script
SLIM_DIR=/var/lib/avakiosc-slim
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
URL="${KIOSK_URL:-https://example.com}"
PASS="${WEBADMIN_PASS:-changeme}"
DO_INSTALL=yes DO_SLIM=yes KEEP_COMPILER=no DRY_RUN=no REPORT_ONLY=no ASSUME_YES=no

step() { echo; echo "==> $*"; }
die()  { echo "ERROR: $*" >&2; exit 1; }

# -- Boards ---------------------------------------------------------------------
detect_board() {  # sets BOARD and BOARD_NAME
  BOARD_NAME="$(tr -d '\0' < "${AVK_MODEL_FILE:-/proc/device-tree/model}" 2>/dev/null || true)"
  case "$BOARD_NAME" in
    *"Tinker Board 2"*|*"Tinker Board 3"*) BOARD=unknown ;;   # other processors, never tried
    *"Tinker Board"*) BOARD=tinkerboard ;;
    *"Raspberry Pi 4"*|*"Compute Module 4"*) BOARD=rpi4 ;;
    *"Raspberry Pi 5"*|*"Compute Module 5"*) BOARD=rpi5 ;;
    *) BOARD=unknown ;;
  esac
}

# Firmware that stays: network, wireless and Bluetooth chips of the board and of common USB sticks.
# Only used for Armbian's all-in-one package; Raspberry Pi OS has one package per manufacturer.
FIRMWARE_KEEP="rtl_bt rtl_nic rtlwifi rtw88 ath9k_htc regulatory.db regulatory.db.p7s"

# -- Packages -------------------------------------------------------------------
SLIM_PACKAGES="
  armbian-config btrfs-progs f2fs-tools ntfs-3g dosfstools mtd-utils mmc-utils parted
  man-db groff-base info install-info bash-completion ncurses-term
  figlet toilet toilet-fonts libcaca0 dialog expect tcl-expect tcl8.6 libtcl8.6 pv bc
  debsums debconf-utils pahole wireguard-tools gnupg2 usbutils lsof htop rsyslog
  scrot triggerhappy modemmanager avahi-autoipd nfs-common rpcbind apt-listchanges
  rpi-connect rpi-connect-lite rpi-eeprom-images raspi-gpio-doc plymouth plymouth-label
  firmware-atheros firmware-libertas firmware-mediatek firmware-realtek firmware-misc-nonfree
"
COMPILER_PACKAGES="build-essential gcc g++ make git dpkg-dev gdb"
# The slim-down stops when apt would take one of these along
PROTECTED='^(systemd|systemd-sysv|udev|dbus|openssh-server|sudo|python3|python3-yaml|python3-flask|python3-requests|python3-websocket|python3-venv|chromium|cage|wlr-randr|cog|xinit|openbox|xserver-xorg|initramfs-tools|u-boot-tools|netplan\.io|network-manager|ifupdown|dhcpcd.*|wpasupplicant|systemd-resolved|systemd-timesyncd|unattended-upgrades|logrotate|cron|linux-(image|dtb|u-boot).*|armbian-(bsp|firmware).*|raspi-(config|firmware|utils.*)|raspberrypi-sys-mods|firmware-brcm80211|libgl1-mesa-dri|ca-certificates|curl|wget)$'

is_installed() { [ "$(dpkg-query -W -f='${db:Status-Status}' "$1" 2>/dev/null)" = installed ]; }

has_touchscreen() { grep -qs '^E:ID_INPUT_TOUCHSCREEN=1' /run/udev/data/c13:*; }

would_remove() { apt-get -s "$@" 2>/dev/null | awk '/^(Purg|Remv) /{ print $2 }' | LC_ALL=C sort -u; }

check_protected() {  # $1 = package names, one per line
  local hit
  hit="$(grep -E "$PROTECTED" <<<"$1" || true)"
  if [ -n "$hit" ]; then die "the slim-down would remove $(tr '\n' ' ' <<<"$hit"): nothing was removed"; fi
}

slim_packages() {
  local p list="" removed
  step "Packages that a kiosk does not need"
  [ "$KEEP_COMPILER" = yes ] || SLIM_PACKAGES="$SLIM_PACKAGES $COMPILER_PACKAGES"
  # the on-screen keyboard, when it is switched off and there is no touchscreen
  if grep -q '^virtual_keyboard: false' /etc/avakiosc/config.yaml 2>/dev/null && ! has_touchscreen; then
    SLIM_PACKAGES="$SLIM_PACKAGES onboard onboard-common at-spi2-core dconf-cli"
  fi
  for p in $SLIM_PACKAGES; do if is_installed "$p"; then list="$list $p"; fi; done
  # shellcheck disable=SC2086
  removed="$(would_remove purge --autoremove $list)"
  if grep -qE "$PROTECTED" <<<"$removed"; then
    # the system itself needs some of them (raspi-config needs parted): leave those alone
    local ok=""
    for p in $list; do
      if grep -qE "$PROTECTED" <<<"$(would_remove purge "$p")"; then echo "kept, the system needs it: $p"; else ok="$ok $p"; fi
    done
    list="$ok"
    # shellcheck disable=SC2086
    removed="$(would_remove purge --autoremove $list)"
  fi
  check_protected "$removed"
  echo "$(grep -c . <<<"$removed" || true) packages: $(tr '\n' ' ' <<<"$removed")"
  if [ "$DRY_RUN" = yes ] || [ -z "$removed" ]; then return 0; fi
  mkdir -p "$SLIM_DIR"
  echo "$removed" >> "$SLIM_DIR/removed-packages"
  # shellcheck disable=SC2086
  DEBIAN_FRONTEND=noninteractive apt-get purge -y --autoremove $list >"$SLIM_DIR/apt.log" 2>&1 \
    || { tail -n 20 "$SLIM_DIR/apt.log" >&2; die "apt could not remove the packages"; }
}

slim_files() {  # deletes the files and tells dpkg not to unpack them again with updates
  local cfg=/etc/dpkg/dpkg.cfg.d/avakiosc-slim keep item name
  step "Documentation, translations and firmware of other hardware"
  if [ "$DRY_RUN" = yes ]; then du -sch /usr/share/doc /usr/share/man /usr/share/locale /usr/lib/firmware 2>/dev/null; return 0; fi
  {
    echo "# written by AVAkiOSC install-sbc.sh; delete this file and reinstall a package to get its files back"
    printf 'path-exclude=%s\n' '/usr/share/doc/*' '/usr/share/man/*' '/usr/share/info/*' '/usr/share/lintian/*' \
      '/usr/share/locale/*' '/usr/lib/chromium/locales/*'
    printf 'path-include=%s\n' '/usr/share/doc/*/copyright' '/usr/share/locale/locale.alias' '/usr/share/locale/de*' \
      '/usr/share/locale/en*' '/usr/lib/chromium/locales/en-US*' '/usr/lib/chromium/locales/de.*'
    if is_installed armbian-firmware; then
      printf 'path-exclude=%s\n' '/lib/firmware/*' '/usr/lib/firmware/*'
      for keep in $FIRMWARE_KEEP; do
        printf 'path-include=%s\n' "/lib/firmware/$keep" "/lib/firmware/$keep/*" "/usr/lib/firmware/$keep" "/usr/lib/firmware/$keep/*"
      done
    fi
  } > "$cfg"
  find /usr/share/doc -type f ! -name copyright -delete
  find /usr/share/doc -type l ! -name copyright ! -xtype d -delete
  find /usr/share/doc -mindepth 1 -type d -empty -delete
  rm -rf /usr/share/man/* /usr/share/info/* /usr/share/lintian/* /var/cache/man
  find /usr/share/locale -mindepth 1 -maxdepth 1 ! -name 'de*' ! -name 'en*' ! -name locale.alias -exec rm -rf {} +
  if [ -d /usr/lib/chromium/locales ]; then
    find /usr/lib/chromium/locales -type f ! -name 'en-US*' ! -name 'de.*' -delete
  fi
  if is_installed armbian-firmware; then
    for item in /usr/lib/firmware/*; do
      name="${item##*/}"
      case " $FIRMWARE_KEEP " in *" $name "*) ;; *) rm -rf "$item" ;; esac
    done
  fi
  # npm downloads again what it needs
  rm -rf "$(getent passwd "${KIOSK_USER:-kiosk}" | cut -d: -f6)/.npm/_cacache" /var/lib/apt/lists/*
  apt-get clean
}

slim_services() {
  local unit f
  step "Services that a kiosk does not need"
  # unattended-upgrades.service only guards a shutdown during an update; the updates themselves
  # are started by apt-daily-upgrade.timer and stay on
  for unit in unattended-upgrades.service e2scrub_all.timer e2scrub_reap.service ModemManager.service \
              triggerhappy.service triggerhappy.socket; do
    if systemctl cat "$unit" >/dev/null 2>&1; then
      echo "  off: $unit"
      [ "$DRY_RUN" = yes ] || systemctl disable --now "$unit" >/dev/null 2>&1 || true
    fi
  done
  # Armbian: news for the login text and a battery check
  for f in /etc/cron.daily/armbian-featured /etc/cron.d/armbian-updates /etc/cron.d/armbian-check-battery; do
    if [ -e "$f" ]; then
      echo "  off: $f"
      [ "$DRY_RUN" = yes ] || dpkg-divert --quiet --local --rename --divert "$f.disabled-by-avakiosc" --add "$f"
    fi
  done
}

limit_browser() {  # for a kiosk that was installed with an earlier version; used from its next start on
  [ "$DRY_RUN" = no ] && [ -x /opt/avakiosc/venv/bin/python ] || return 0
  sudo -u "${KIOSK_USER:-kiosk}" /opt/avakiosc/venv/bin/python - <<'PY'
import sys
sys.path.insert(0, '/opt/avakiosc/app')
import nodeapps, yaml
config = '/etc/avakiosc/config.yaml'
with open(config) as f:
    cfg = yaml.safe_load(f) or {}
old = cfg.get('chrome_cmd_template') or ''
new = old
if not cfg.get('virtual_keyboard'):   # only the on-screen keyboard needs it
    new = new.replace(' --force-renderer-accessibility', '')
if '--disk-cache-size' not in new and "'{url}'" in new:
    new = new.replace("'{url}'", "--disk-cache-size=104857600 '{url}'")
if new != old:
    nodeapps.change_config(config, {'chrome_cmd_template': new})
    print('Browser: cache limited to 100 MB')
PY
}

limit_logs() {
  local f
  step "Limits for logs and caches"
  if [ "$DRY_RUN" = yes ]; then return 0; fi
  mkdir -p /etc/systemd/journald.conf.d
  rm -f /etc/systemd/journald.conf.d/avakiosc.conf
  # zz: read after the file of the distribution that forwards everything to rsyslog
  cat > /etc/systemd/journald.conf.d/zz-avakiosc.conf <<'CONF'
# in memory, because flash storage wears out; survives everything but a restart
[Journal]
Storage=volatile
RuntimeMaxUse=16M
RuntimeMaxFileSize=2M
ForwardToSyslog=no
CONF
  systemctl restart systemd-journald
  if ! is_installed rsyslog; then   # its files would stay for good: nothing rotates them any more
    for f in syslog kern.log auth.log mail.log user.log cron.log; do rm -f /var/log/"$f"* /var/log.hdd/"$f"*; done
  fi
  # rotate at 1 MB as well, not only by date. In front of "include", so that it applies to all files.
  if [ -f /etc/logrotate.conf ] && ! grep -q 'AVAkiOSC' /etc/logrotate.conf; then
    sed -i '1i # added by AVAkiOSC: no log grows without a limit\nmaxsize 1M\n' /etc/logrotate.conf
  fi
  mkdir -p /etc/systemd/system/logrotate.timer.d
  printf '[Timer]\nOnCalendar=\nOnCalendar=hourly\nAccuracySec=10m\n' > /etc/systemd/system/logrotate.timer.d/avakiosc.conf
  printf 'APT::Keep-Downloaded-Packages "false";\nAPT::Periodic::AutocleanInterval "7";\nAcquire::Languages "none";\n' > /etc/apt/apt.conf.d/90avakiosc-slim
  systemctl daemon-reload
  systemctl restart logrotate.timer
}

# -- Quiet boot -----------------------------------------------------------------
set_env() {  # FILE KEY VALUE for Armbian's boot settings
  if grep -q "^$2=" "$1"; then sed -i "s|^$2=.*|$2=$3|" "$1"; else echo "$2=$3" >> "$1"; fi
}

quiet_args() {  # existing kernel arguments on stdin -> the same without duplicates of ours, plus ours
  local arg out=""
  for arg in $(cat); do
    case "$arg" in quiet|splash|logo.nologo|loglevel=*|vt.global_cursor_default=*|systemd.show_status=*|rd.systemd.show_status=*|plymouth.*|console=tty1|console=tty3) ;; *) out="$out $arg" ;; esac
  done
  out="$out $*"
  echo "${out# }"
}

quiet_boot() {
  local f args="quiet loglevel=0 logo.nologo vt.global_cursor_default=0 systemd.show_status=false"
  step "No boot text on the screen"
  if [ "$DRY_RUN" = yes ]; then return 0; fi
  mkdir -p "$SLIM_DIR"
  if [ -f /boot/armbianEnv.txt ]; then
    f=/boot/armbianEnv.txt
    [ -f "$SLIM_DIR/armbianEnv.txt" ] || cp "$f" "$SLIM_DIR/armbianEnv.txt"
    set_env "$f" verbosity 0
    set_env "$f" console serial      # messages stay readable on the serial port
    set_env "$f" bootlogo false
    set_env "$f" extraargs "$(sed -n 's/^extraargs=//p' "$f" | quiet_args "$args")"
  elif [ -f /boot/firmware/cmdline.txt ]; then
    f=/boot/firmware/cmdline.txt
    [ -f "$SLIM_DIR/cmdline.txt" ] || cp "$f" "$SLIM_DIR/cmdline.txt"
    # tty3 instead of tty1: the Pi needs one screen console, but nobody sees that one
    quiet_args "console=tty3 $args" < "$SLIM_DIR/cmdline.txt" > "$f.new"
    [ "$(wc -l < "$f.new")" = 1 ] || die "kernel command line has more than one line"
    grep -q 'root=' "$f.new" || die "kernel command line lost its root= entry"
    cat "$f.new" > "$f"; rm -f "$f.new"
    f=/boot/firmware/config.txt
    if [ -f "$f" ] && ! grep -q '^disable_splash=1' "$f"; then
      [ -f "$SLIM_DIR/config.txt" ] || cp "$f" "$SLIM_DIR/config.txt"
      printf '\n[all]\n# AVAkiOSC: no rainbow picture and no warning symbols\ndisable_splash=1\navoid_warnings=1\n' >> "$f"
    fi
  else
    echo "Unknown boot loader: left as it is."
  fi
}

fetch_setup() {  # setup-avakiosc.sh next to this script. An empty one is what a broken download left
  local setup="$HERE/setup-avakiosc.sh"
  [ ! -s "$setup" ] || return 0
  [ -n "$REPO_RAW" ] || die "setup-avakiosc.sh is not beside this script. Use get-avakiosc.sh --sbc"
  step "Downloading setup-avakiosc.sh"
  if ! wget -q -O "$setup.new" "$REPO_RAW/scripts/setup-avakiosc.sh" || [ ! -s "$setup.new" ]; then
    rm -f "$setup.new"
    die "download failed"
  fi
  mv -f "$setup.new" "$setup"
}

# -- Report ---------------------------------------------------------------------
report() {
  local a b
  echo "Board         : ${BOARD_NAME:-?} ($(dpkg --print-architecture), $(nproc) cores)"
  echo "AVAkiOSC      : $(sed -n "s/^VERSION = '\([0-9][0-9.]*\)'.*/\1/p" /opt/avakiosc/app/nodeapps.py 2>/dev/null || true)"
  echo "System on disk: $(df -m --output=used / | tail -1 | tr -d ' ') MB used, $(dpkg-query -f '.\n' -W | wc -l) packages"
  echo "Memory        : $(free -m | awk '/^Mem/{ print $3 " MB used, " $7 " MB available of " $2 }')"
  read -r -a a < /proc/stat; sleep 10; read -r -a b < /proc/stat
  echo "CPU (10 s)    : $(( 100 - 100 * (b[4] + b[5] - a[4] - a[5]) / (b[1]+b[2]+b[3]+b[4]+b[5]+b[6]+b[7]+b[8] - a[1]-a[2]-a[3]-a[4]-a[5]-a[6]-a[7]-a[8]) )) %"
  echo "Temperature   : $(( $(sort -rn /sys/class/thermal/thermal_zone*/temp 2>/dev/null | head -1) / 1000 )) C"
  echo "Logs          : $(du -sm /var/log 2>/dev/null | cut -f1) MB in /var/log; journal: $(journalctl --disk-usage 2>/dev/null | grep -o '[0-9.]*[KMG]' | head -1)"
  echo "Browser cache : $(du -sm "$(getent passwd "${KIOSK_USER:-kiosk}" | cut -d: -f6)/.cache" 2>/dev/null | cut -f1) MB"
  echo "Services      : $(systemctl list-units --type=service --state=running --no-legend | wc -l) running, $(systemctl --failed --no-legend | wc -l) failed"
}

# -- Main -----------------------------------------------------------------------
if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then return 0; fi   # sourced by the tests

while [ $# -gt 0 ]; do
  case "$1" in
    --url)      URL="${2:?--url needs an address}"; shift ;;
    --password) PASS="${2:?--password needs a value}"; shift ;;
    --touch)    export TOUCH_KEYBOARD=yes ;;
    --no-slim)  DO_SLIM=no ;;
    --slim-only) DO_INSTALL=no ;;
    --keep-compiler) KEEP_COMPILER=yes ;;
    --dry-run)  DRY_RUN=yes ;;
    --report)   REPORT_ONLY=yes ;;
    --yes|-y)   ASSUME_YES=yes ;;
    -h|--help)  sed -n '2,26p' "$0"; exit 0 ;;
    *) die "unknown option: $1 (see --help)" ;;
  esac
  shift
done

[ "$(id -u)" -eq 0 ] || die "run as root (sudo)"
detect_board
if [ "$REPORT_ONLY" = yes ]; then report; exit 0; fi
if [ "$DRY_RUN" = yes ]; then DO_INSTALL=no; ASSUME_YES=yes; fi
[ "$BOARD" != unknown ] || die "board '${BOARD_NAME:-?}' is not supported here; use setup-avakiosc.sh"
case "$BOARD" in rpi*) echo "NOTE: this script has not been tested on a Raspberry Pi yet." ;; esac
if dpkg-query -W -f='${db:Status-Status} ${Package}\n' 2>/dev/null | grep -E '^installed (raspberrypi-ui-mods|rpd-wayland-core|gnome-shell|xfce4|lightdm|gdm3|sddm)$' >/dev/null; then
  die "a desktop is installed. Start from the Lite / minimal image"
fi

echo "Board: ${BOARD_NAME}. Start page: ${URL}"
if [ "$ASSUME_YES" != yes ]; then
  read -rp "Install AVAkiOSC and remove everything a kiosk does not need? [y/N] " answer
  [[ "${answer,,}" == y ]] || { echo "Nothing changed."; exit 1; }
fi

if [ "$DO_INSTALL" = yes ]; then
  fetch_setup
  case "$BOARD" in rpi*)
    # Raspberry Pi's own choice of the graphics chip for X: a Pi 4/5 has one for the picture and one
    # for 3D, and X can pick the wrong one. The Lite image does not have this package.
    step "Graphics setting for X"
    apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends gldriver-test
    systemctl start glamor-test.service rp1-test.service || true ;;
  esac
  KIOSK_URL="$URL" WEBADMIN_PASS="$PASS" bash "$HERE/setup-avakiosc.sh" --yes
fi
systemctl cat avakiosc.service >/dev/null 2>&1 || die "AVAkiOSC is not installed"

if [ "$DO_SLIM" = yes ]; then
  slim_packages
  slim_files
  slim_services
  limit_logs
  limit_browser
fi
quiet_boot
if [ "$DRY_RUN" = yes ]; then echo; echo "Dry run: nothing was changed."; exit 0; fi
step "Result"
report
echo
echo "Done. Restart once: reboot"
