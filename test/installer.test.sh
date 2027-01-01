#!/usr/bin/env bash
# Checks the installers without changing the computer: bash test/installer.test.sh
# Needs python3 with yaml (PYTHON=... for another one). The scripts must have LF line ends, as a Linux checkout has them.
# The variables are read by the sourced functions
# shellcheck disable=SC2034,SC2010
set -euo pipefail
cd "$(dirname "$0")/.."
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
fail=0
PY="$(command -v "${PYTHON:-python3}" || echo "${PYTHON:-python3}")"   # the full path: a function named python3 below calls it
"$PY" -c "import yaml" || { echo "FAIL: $PY has no yaml"; exit 1; }
is() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1"; echo "  want: $3"; echo "  got:  $2"; fail=1; fi; }

is "the setup scripts differ in two lines" "$(diff scripts/setup-avakiosc.sh Debian-installer/setup-avakiosc.sh | grep -c '^>' || true)" 2
is "the Pi installers are the same" "$(cmp scripts/install-rpi4.sh Debian-installer/install-rpi4.sh && echo same)" same
is "the units are the same" "$(cmp packaging/systemd/avakiosc.service Debian-installer/avakiosc.service && cmp packaging/systemd/avakiosc-webadmin.service Debian-installer/avakiosc-webadmin.service && echo same)" same

is "the resume units too" "$(cmp packaging/systemd/avakiosc-update-resume.service Debian-installer/avakiosc-update-resume.service && echo same)" same

# The settings of a new kiosk: everything that the web admin can change is there
(
  # shellcheck source=/dev/null
  source scripts/setup-avakiosc.sh
  put() { cat > "$T/kiosk.yaml"; }
  tmkdir() { :; }
  chown() { :; }
  python3() { "$PY" "$@"; }
  CONFIG_FILE="$T/kiosk.yaml" STATE_DIR="$T/none"
  # shellcheck disable=SC2034  # read by write_config
  BROWSER_ENGINE_CFG=chromium BROWSER_PROFILE=gpu CHROME_CMD_TEMPLATE="chromium '{url}'" TOUCH_KEYBOARD=no
  write_config
)
PAGE_KEYS="start_mode start_url start_app reset_time mdns_name hide_cursor disable_touch disable_keyboard test_mode always_on_top watchdog screensaver_enabled screensaver_timeout screensaver_interval ntp_server reload_schedules hardware_video"
missing() { "$PY" -c "import sys, yaml; c = yaml.safe_load(open(sys.argv[1])); print(' '.join(k for k in sys.argv[2].split() if k not in c))" "$1" "$2" || echo "could not look"; }
is "a new kiosk has all settings of the page" "$(missing "$T/kiosk.yaml" "$PAGE_KEYS")" ""
is "its example has them too" "$(missing Debian-installer/config.yaml.example "$PAGE_KEYS")" ""
DESKTOP_KEYS="${PAGE_KEYS/ hardware_video/} kiosk launch_at_login suppress_dialogs allowed_permissions"
sed -n '/cat > "\$CONFIG_FILE" <<YAML$/,/^YAML$/p' scripts/install-rpi4.sh | sed '1d;$d; s/\${URL_YAML}/https:\/\/example.com/' > "$T/desktop.yaml"
is "a new desktop app on a Pi too" "$(missing "$T/desktop.yaml" "$DESKTOP_KEYS")" ""
is "the desktop example too" "$(missing config/config.yaml.example "$DESKTOP_KEYS")" ""

# --direct-video takes over the settings of the desktop app
sed -n '/sudo python3 - "\$1" \/etc\/avakiosc\/config.yaml/,/^PY$/p' scripts/install-rpi4.sh | sed '1d;$d' > "$T/take.py"
take() {  # $1 = settings of the desktop app, $2 = keys to print
  printf '%s\n' "$1" > "$T/old.yaml"; cp "$T/kiosk.yaml" "$T/new.yaml"
  "$PY" "$T/take.py" "$T/old.yaml" "$T/new.yaml" false
  "$PY" -c "import sys, yaml; c = yaml.safe_load(open(sys.argv[1])); print(*(c[k] for k in sys.argv[2].split()))" "$T/new.yaml" "$2"
}
KEYS="screensaver_enabled screensaver_timeout screensaver_interval"
is "no screensaver setting: off, as in the desktop app" "$(take 'start_url: https://example.org' "$KEYS")" "False 120 60"
is "a screensaver that is on stays on" "$(take $'screensaver_enabled: true\nscreensaver_timeout: 30\nscreensaver_interval: 9' "$KEYS")" "True 30 9"
is "on and off written by hand" "$(take $'hide_cursor: 2\ndisable_touch: "0.0"\nsuppress_dialogs: "no"\nwatchdog: "ON"' "hide_cursor disable_touch suppress_dialogs watchdog")" "True False False True"
is "allowed_ips as one text" "$(take 'allowed_ips: "192.0.2.1, 192.0.2.2 192.0.2.3"' allowed_ips)" "['192.0.2.1', '192.0.2.2', '192.0.2.3']"

# The version that the setup script names
(
  # shellcheck source=/dev/null
  source scripts/setup-avakiosc.sh
  APP_VERSION_FILE=app/nodeapps.py
  app_version > "$T/version"
)
is "version of the installed files" "$(cat "$T/version")" "$(sed -n 's/^  "version": "\(.*\)",.*/\1/p' package.json)"
# The line about the running version: systemd starts a service that cannot start again and again
report() {  # $1 = state of the services, $2 = how often systemd started them again
  (
    # shellcheck source=/dev/null
    source scripts/setup-avakiosc.sh
    sleep() { :; }
    app_version() { echo 1.2.3; }
    systemctl() { case "$1" in show) echo "$RESTARTS" ;; is-active) [ "$STATE" = active ] ;; esac; }
    STATE="$1" RESTARTS="$2" report_version
  )
}
is "version of a kiosk that runs" "$(report active 0)" "AVAkiOSC 1.2.3 is running."
is "a service that keeps ending does not run" "$(report active 3 | grep -c 'does not run')" 1
is "a stopped one neither" "$(report inactive 0 | grep -c 'does not run')" 1

# A password and an address with characters that mean something in YAML arrive as they are
(
  # shellcheck source=/dev/null
  source scripts/setup-avakiosc.sh
  put() { cat > "$T/odd.yaml"; }
  tmkdir() { :; }
  chown() { :; }
  python3() { "$PY" "$@"; }
  CONFIG_FILE="$T/odd.yaml" STATE_DIR="$T/none"
  echo 'web_pass: "of an earlier installation"' > "$T/odd.yaml.last"
  # shellcheck disable=SC2034  # read by write_config
  BROWSER_ENGINE_CFG=chromium BROWSER_PROFILE=gpu CHROME_CMD_TEMPLATE="chromium '{url}'" TOUCH_KEYBOARD=no
  # shellcheck disable=SC2034
  WEBADMIN_PASS=$'Sh\\ow "a\\tb" \t$x \xc3\xa4 \xf0\x9f\x98\x80 #: \x7f' WEBADMIN_USER='o"k\\' KIOSK_URL='https://example.org/?q="a\b"'
  write_config
  printf '%s\n%s\n%s\n' "$WEBADMIN_PASS" "$WEBADMIN_USER" "$KIOSK_URL" > "$T/want"
)
"$PY" -c "import sys, yaml; c = yaml.safe_load(open(sys.argv[1], 'rb')); sys.stdout.buffer.write(''.join(c[k] + chr(10) for k in ('web_pass', 'web_user', 'start_url')).encode())" "$T/odd.yaml" > "$T/got" || true
is "password, user and address as given" "$(od -c < "$T/got")" "$(od -c < "$T/want")"
is "no old copy beside a new config.yaml" "$(ls "$T/odd.yaml.last" 2>/dev/null || true)" ""

# What tty1 starts, also while config.yaml is damaged
sed -n "/put_home \"\${home}\/.bash_profile\"/,/^PROFILE\$/p" scripts/setup-avakiosc.sh | sed '1d;$d' \
  | sed -n '/^setting() {/,/^}$/p' | sed "s|/opt/avakiosc/venv/bin/python3|$PY|; s|/etc/avakiosc/|$T/tty/|g" > "$T/setting.sh"
mkdir -p "$T/tty"
tty_setting() {  # $1 = config.yaml, $2 = config.yaml.last
  printf '%s' "$1" > "$T/tty/config.yaml"; printf '%s' "$2" > "$T/tty/config.yaml.last"
  # shellcheck source=/dev/null
  ( source "$T/setting.sh"; echo "$(setting browser_engine chromium) $(setting display_server x11)" )
}
LAST=$'browser_engine: wpe\ndisplay_server: wayland\n'
is "tty1 reads config.yaml" "$(tty_setting $'browser_engine: chromium\ndisplay_server: x11\n' "$LAST")" "chromium x11"
is "an empty file: the last good one" "$(tty_setting '' "$LAST")" "wpe wayland"
is "a broken one too" "$(tty_setting 'browser_engine: "chrom' "$LAST")" "wpe wayland"
is "one that lost its end too" "$(tty_setting $'browser_engine: chromium\n' "$LAST")" "chromium wayland"
is "without any: the defaults" "$(tty_setting '' '')" "chromium x11"

# put() replaces a link instead of writing through it
(
  # shellcheck source=/dev/null
  source scripts/setup-avakiosc.sh
  STATE_DIR="$T/none"
  echo secret > "$T/other"; ln -s "$T/other" "$T/link"
  echo new | put "$T/link" 0644
)
is "a link is replaced, its target stays" "$(cat "$T/other") $(cat "$T/link") $([ -L "$T/link" ] && echo link || echo file)" "secret new file"

# The user of an installation
user_of() {  # $1 = given, $2 = written down
  (
    # shellcheck source=/dev/null
    source scripts/setup-avakiosc.sh
    STATE_DIR="$T/state" CONFIG_FILE="$T/no-config" KIOSK_USER_GIVEN="$1"
    rm -rf "$STATE_DIR"; mkdir -p "$STATE_DIR"
    [ -z "$2" ] || echo "$2" > "$STATE_DIR/kiosk-user"
    installed_user
  )
}
is "the given user" "$(user_of show other)" show
is "the one written down" "$(user_of '' show)" show
is "else kiosk" "$(user_of '' '')" kiosk
printf 'User=kiosk\nGroup=kiosk\n' > "$T/unit"
(
  # shellcheck source=/dev/null
  source scripts/setup-avakiosc.sh
  KIOSK_USER=show; id() { echo staff; }
  unit_for_user "$T/unit"
)
is "the units run as that user" "$(tr '\n' ' ' < "$T/unit")" "User=show Group=staff "

# An update without network, or with one file missing, replaces nothing
offline() {  # $1 = part of the name of the file that cannot be downloaded
  (
    # shellcheck source=/dev/null
    source scripts/setup-avakiosc.sh
    STATE_DIR="$T/state"; mkdir -p "$STATE_DIR"
    use_installed_user() { KIOSK_USER=root SERVICE_USER=root; }
    # shellcheck disable=SC2317
    fetch() { case "$1" in *"$FAILS"*) : > "$2"; return 4 ;; *) echo x > "$2" ;; esac; }
    install() { echo replaced; }
    put() { echo replaced; }
    eval "$(declare -f do_update | sed 's|\[ ! -f /etc/systemd/system/avakiosc.service \]|false|')"
    FAILS="$1"; do_update
  ) 2>&1 | grep -c 'replaced\|Nothing was changed' || true
}
is "no network: a message, nothing replaced" "$(offline app/)" 1
is "lost at the last unit too" "$(offline webadmin.service)" 1

# The address of the desktop app on a Pi
(
  KIOSK_URL='https://example.org/?q="a\b"'
  eval "$(grep '^  URL_YAML=' scripts/install-rpi4.sh)"
  printf 'start_url: "%s"\n' "$URL_YAML" > "$T/url.yaml"
  "$PY" -c "import sys, yaml; print(yaml.safe_load(open(sys.argv[1]))['start_url'])" "$T/url.yaml" > "$T/url"
)
is "an address with quotes and backslashes" "$(cat "$T/url")" 'https://example.org/?q="a\b"'

# Raspberry Pi: a power cut while the browser or the desktop app is replaced
(
  eval "$(sed -n '/^recover_program() {/,/^}/p;/^restore_browser() {/,/^}/p;/^drop_old_browser() {/,/^}/p;/^install_program() {/,/^}/p' scripts/install-rpi4.sh)"
  sudo() { case "$1" in systemctl) ;; *) "$@" ;; esac; }
  sync() { :; }
  # shellcheck disable=SC2034
  DIRECT_VIDEO_DIR="$T/video" INSTALL_DIR="$T/app" BINARY=bin
  mkdir -p "$T/video.old"; echo old > "$T/video.old/v"
  restore_browser >/dev/null
  echo "$(cat "$T/video/v") $(ls "$T" | grep -c '^video')" > "$T/r1"
  mkdir -p "$T/video.old"; echo old2 > "$T/video.old/v"; echo untried > "$T/video/v"
  restore_browser >/dev/null
  cat "$T/video/v" > "$T/r2"
  mkdir -p "$T/app.old" "$T/unpacked"; echo 1 > "$T/app.old/bin"; echo 2 > "$T/unpacked/bin"
  chmod() { command chmod "$@"; }
  cp() { return 1; }   # cut off while the new one is written
  set +e; ( set -e; install_program "$T/unpacked" ) 2>/dev/null; set -e
  cat "$T/app/bin" > "$T/r3"
  unset -f cp
  install_program "$T/unpacked"
  echo "$(cat "$T/app/bin") $(ls "$T" | grep -c '^app')" > "$T/r4"
)
is "only the old browser is left: back in place" "$(cat "$T/r1")" "old 1"
is "a browser that was not confirmed: the old one again" "$(cat "$T/r2")" old2
is "the desktop app stays while the new one is written" "$(cat "$T/r3")" 1
is "and is replaced as a whole" "$(cat "$T/r4")" "2 1"
is "marked as unpacked, for its Update button" "$(ls "$T/app/resources/update")" unpacked

# The update helper: the kiosk user may only start it, with nothing else
(
  # shellcheck source=/dev/null
  source scripts/setup-avakiosc.sh
  put() { case "$1" in */sudoers.d/*) cat > "$T/sudoers" ;; *) cat > /dev/null ;; esac; }
  visudo() { :; }
  track() { :; }
  echo > "$T/tool"
  setup_root_actions "$T/tool"
)
is "sudo: start, and no other arguments" "$(grep -o '/usr/local/sbin/avakiosc-update[^,]*' "$T/sudoers")" "/usr/local/sbin/avakiosc-update start"
is "sudo: what recovery needs" "$(grep -o '/usr/local/sbin/avakiosc-recover[^,]*' "$T/sudoers" | tr '\n' ' ')" "/usr/local/sbin/avakiosc-recover screen /usr/local/sbin/avakiosc-recover reboot /usr/local/sbin/avakiosc-recover done "

# The helper for a browser that does not start, with stand-ins: nothing here restarts this computer
mkdir -p "$T/rec1/bin" "$T/rec1/state/update"
recovery() {  # $1 = kernel.panic now, $2 = systemd's watchdog now, $3 = the board, if it is one; prints the files and their settings
  rm -rf "$T/rec1/proc" "$T/rec1/out"; mkdir -p "$T/rec1/proc/sys/kernel" "$T/rec1/proc/device-tree" "$T/rec1/out"
  echo "$1" > "$T/rec1/proc/sys/kernel/panic"; touch "$T/rec1/watchdog0"
  if [ -n "${3:-}" ]; then echo "$3" > "$T/rec1/proc/device-tree/model"; fi
  (
    # shellcheck source=/dev/null
    source scripts/setup-avakiosc.sh
    AVK_PROC="$T/rec1/proc" AVK_DEV="$T/rec1"
    put() { cat > "$T/rec1/out/$(echo "$1" | tr / _)"; }
    sysctl() { :; }
    eval "systemctl() { [ \"\$1\" != show ] || echo '$2'; }"
    setup_recovery
  )
  grep -h '^[A-Za-z].*=' "$T"/rec1/out/_etc_* 2>/dev/null | tr -d ' ' | tr '\n' ' ' || true
}
is "a board that nobody restarts: both" "$(recovery 0 0 'Tinker Board')" "kernel.panic=10 RuntimeWatchdogSec=1min RebootWatchdogSec=2min "
is "a Raspberry Pi has its watchdog already" "$(recovery 0 1min 'Raspberry Pi 4')" "kernel.panic=10 "
is "a PC: only the kernel" "$(recovery 0 0)" "kernel.panic=10 "
is "a setting of somebody's own stays" "$(recovery 30 1min 'Board')" ""
recovery 0 0 >/dev/null
sed "s|^STATE_DIR=.*|STATE_DIR=$T/rec1/state|; s|^PATH=.*|PATH=$T/rec1/bin:\$PATH|; s|/proc/uptime|$T/rec1/uptime|; s|/var/lib/dpkg|$T/rec1|g" "$T/rec1/out/_usr_local_sbin_avakiosc-recover" > "$T/rec1/recover"
printf '#!/bin/sh\necho "systemctl $*"\n' > "$T/rec1/bin/systemctl"; chmod +x "$T/rec1/bin/systemctl"
recover() { sh "$T/rec1/recover" "$@" 2>&1 || true; }
NOTE="$T/rec1/state/recovery-reboot"
echo "9000.5 1.0" > "$T/rec1/uptime"
is "recover: the screen" "$(recover screen)" "systemctl --no-block restart getty@tty1.service"
is "recover: nothing else" "$(recover halt)" "Usage: avakiosc-recover screen | reboot | done"
is "recover: the device, with a note" "$(recover reboot; [ $(($(date +%s) - $(cut -d" " -f1 "$NOTE"))) -lt 60 ] && echo noted)" "systemctl --no-block reboot
noted"
is "recover: not twice" "$(recover reboot | grep -c '^systemctl' || true)" 0
echo $(($(date +%s) - 22000)) > "$NOTE"
is "recover: again after 6 hours" "$(recover reboot)" "systemctl --no-block reboot"
is "recover: and the count" "$(cut -d" " -f2 "$NOTE")" 1
echo "$(($(date +%s) - 22000)) 1" > "$NOTE"
is "recover: a second time" "$(recover reboot; cut -d" " -f2 "$NOTE")" "systemctl --no-block reboot
2"
echo "$(($(date +%s) - 22000)) 2" > "$NOTE"
is "recover: no third time" "$(recover reboot)" "The device was restarted 2 times because of this, and that did not help"
is "recover: until the browser runs again" "$(recover done; recover reboot)" "systemctl --no-block reboot"
is "recover: that does not shorten the pause" "$(recover done; recover reboot | grep -c '^systemctl' || true)" 0
echo "$(($(date +%s) + 90000)) 1" > "$NOTE"
is "recover: a note from the future, soon after a start" "$(recover reboot | grep -c '^systemctl' || true)" 0
echo "22000.5 1.0" > "$T/rec1/uptime"
is "recover: after 6 hours" "$(recover reboot)" "systemctl --no-block reboot"
echo "broken" > "$NOTE"
is "recover: a damaged note" "$(recover reboot)" "systemctl --no-block reboot"
rm -f "$NOTE"; echo "120.5 1.0" > "$T/rec1/uptime"
is "recover: not right after a start" "$(recover reboot)" "The device has only just started"
echo "9000.5 1.0" > "$T/rec1/uptime"
mkdir "$NOTE"
is "recover: no restart that cannot be noted" "$(recover reboot | grep -c '^systemctl' || true)" 0
rmdir "$NOTE"
touch "$T/rec1/state/update/lock"
is "recover: a lock that nobody holds" "$(recover screen | grep -c '^systemctl')" 1
is "recover: not during an update" "$( ( flock -n 8; recover screen; recover reboot ) 8>>"$T/rec1/state/update/lock" | sort -u)" "Not during an update of AVAkiOSC"
touch "$T/rec1/lock-frontend"
is "recover: not while apt works" "$("$PY" -c "
import fcntl, subprocess, sys
with open(sys.argv[1], 'w') as f:
    fcntl.lockf(f, fcntl.LOCK_EX)
    print(subprocess.run(['sh', sys.argv[2], 'reboot'], capture_output=True, text=True).stderr.strip())" "$T/rec1/lock-frontend" "$T/rec1/recover")" "Not while packages are being installed"

# Where the files come from: never single ones from the repository, only published packages
is "no address of single files" "$(grep -l 'raw.githubusercontent.com/DHPKE' scripts/* Debian-installer/*.sh || true)" ""
mkdir -p "$T/lone"; cp scripts/setup-avakiosc.sh "$T/lone/"
lone() { env -u AVK_REPO_RAW bash -c 'source "$1"; echo "[$REPO_RAW]"' sh "$1"; }
is "a script in its folder takes the files beside it" "$(lone scripts/setup-avakiosc.sh)" "[$(pwd -P)]"
is "a copy on its own has none" "$(lone "$T/lone/setup-avakiosc.sh")" "[]"
update_alone() {  # $1 = the update helper
  (
    # shellcheck source=/dev/null
    source "$T/lone/setup-avakiosc.sh"
    REPO_RAW="" UPDATE_TOOL="$1" ASSUME_YES="${2:-no}"
    wget() {  # stands for the network
      [ -n "${NET:-}" ] || return 4
      echo "asked for ${*: -1}"; printf 'echo "get: $*"\n' > "$dir/get-avakiosc.sh"
    }
    update_with_newest
  ) 2>&1 || true
}
is "--update of that copy without the helper: the newest get-avakiosc.sh" "$(NET=yes update_alone "$T/none")" "asked for https://github.com/DHPKE/AVAkiOSC/releases/latest/download/get-avakiosc.sh
get: --update"
is "with --yes too" "$(NET=yes update_alone "$T/none" yes | tail -n 1)" "get: --update --yes"
is "without a network it says so" "$(update_alone "$T/none" | grep -c 'Nothing was changed')" 1
mkdir -p "$T/newest/scripts"
printf 'echo "newest: $*"\n' > "$T/newest/scripts/setup-avakiosc.sh"
printf '#!/bin/sh\n[ "$1" = fetch ] && echo %s\n' "$T/newest" > "$T/helper"; chmod +x "$T/helper"
is "with it: the newest package does the update" "$(update_alone "$T/helper")" "newest: --update"

# The running version is kept as a package, which the helper accepts
kept() {  # $1 = AVK_BY_UPDATE, $2 = where the files came from
  (
    # shellcheck source=/dev/null
    source scripts/setup-avakiosc.sh
    STATE_DIR="$T/kept" REPO_RAW="$2" AVK_BY_UPDATE="$1"
    save_package 1.2.3
    echo "$APP_FILES" > "$T/app-files"
  )
}
mkdir -p "$T/kept"
kept "" "$(pwd)"
names="$(tar -tzf "$T/kept/package.tar.gz")"
for f in $(cat "$T/app-files") app/network-tool.py app/update-tool.py scripts/setup-avakiosc.sh packaging/systemd/avakiosc-update-resume.service PACKAGE; do
  grep -qx "avakiosc-kiosk-1.2.3/$f" <<<"$names" || echo "$f"
done > "$T/missing"
is "the kept package has every file of an update" "$(cat "$T/missing")" ""
is "and the helper unpacks it" "$(mkdir "$T/unpack"; "$PY" -I -c 'import runpy, sys; m = runpy.run_path(sys.argv[1]); print(m["unpack"](sys.argv[2], sys.argv[3])[1])' app/update-tool.py "$T/kept/package.tar.gz" "$T/unpack")" 1.2.3
echo old > "$T/kept/package.tar.gz"
kept 1 "$(pwd)"
is "during an update the old one stays" "$(cat "$T/kept/package.tar.gz")" old
kept "" https://example.invalid
is "files from the network: no package of another version stays" "$(ls "$T/kept")" ""

# An update by hand, with stand-ins for all that would change the computer
updating() {  # $1 = recorded version, $2 = "yes" for --yes, $3 = AVK_BY_UPDATE
  (
    # shellcheck source=/dev/null
    source scripts/setup-avakiosc.sh
    STATE_DIR="$T/upd" CONFIG_FILE="$T/upd-config" APP_VERSION_FILE="$T/upd-nodeapps"
    ASSUME_YES="$2" AVK_BY_UPDATE="$3"
    mkdir -p "$STATE_DIR"; echo "$1" > "$STATE_DIR/version"
    use_installed_user() { KIOSK_USER=root SERVICE_USER=root; }
    stage_app() { echo staged; }
    as_kiosk() { :; }; chown() { :; }; put() { cat >/dev/null; }; systemctl() { :; }; tracked() { true; }
    mkdir() { case "$*" in *avakiosc/apps*) ;; *) command mkdir "$@" ;; esac; }
    unit_for_user() { :; }; save_installer_copy() { :; }; setup_root_actions() { :; }; setup_update() { :; }; setup_recovery() { :; }
    setup_mdns() { :; }; setup_console() { :; }; quiet_policies() { :; }; report_version() { :; }
    dpkg() { :; }
    save_package() { echo "package $1"; }
    record_version() { echo "record $1"; }
    eval "$(declare -f do_update | sed 's|\[ ! -f /etc/systemd/system/avakiosc.service \]|false|')"
    do_update
  ) 2>&1 || true
}
NOW="$(sed -n 's/^  "version": "\(.*\)",.*/\1/p' package.json)"
is "the package is kept before the version is noted" "$(updating "$NOW" no "" | grep '^package\|^record' | tr '\n' ' ')" "package $NOW record $NOW "
is "an older script does not downgrade" "$(updating 99.0.0 no "" | grep -c 'Nothing was changed\|^staged')" 1
is "and changes nothing" "$(updating 99.0.0 no "" | grep -c '^staged' || true)" 0
is "unless --yes says so" "$(updating 99.0.0 yes "" | grep -c '^staged')" 1
is "the way back of the helper may" "$(updating 99.0.0 no 1 | grep -c '^staged')" 1
is "versions are compared as numbers" "$(updating 0.3.10 no "" | grep -c '^staged' || true)" 0

# While avakiosc-update works, nothing is done by hand, and the other way round
mkdir -p "$T/upd/update"
held() {  # runs "$@" while somebody else has the lock
  ( flock -n 8 || exit 1; "$@" ) 8>>"$T/upd/update/lock"
}
is "--update while the helper has the lock" "$(held updating "$NOW" no "" | grep -c '^staged\|wait until')" 1
is "it says to wait" "$(held updating "$NOW" no "" | grep -c 'wait until')" 1
is "its own call goes on" "$(held updating "$NOW" no 1 | grep -c '^staged')" 1
uninstalling() {  # the line of the main part, with stand-ins
  (
    # shellcheck source=/dev/null
    source scripts/setup-avakiosc.sh
    STATE_DIR="$T/upd"
    update_busy() { return 1; }
    do_uninstall() { echo removed; }
    eval "case uninstall in $(grep '^  uninstall)' scripts/setup-avakiosc.sh) esac"
  ) 2>&1 || true
}
is "--uninstall while the helper has the lock" "$(held uninstalling | grep -c '^removed' || true)" 0
is "and without" "$(uninstalling)" removed

# The record is replaced in one step
(
  # shellcheck source=/dev/null
  source scripts/setup-avakiosc.sh
  STATE_DIR="$T/rec"; mkdir -p "$STATE_DIR"
  echo 0.3.0 > "$STATE_DIR/version"; ln "$STATE_DIR/version" "$T/before"
  record_version 0.3.1
)
is "the version record is written anew, not over" "$(cat "$T/before") $(cat "$T/rec/version") $(ls "$T/rec")" "0.3.0 0.3.1 version"

# The kiosk user can put a pipe where root reads
mkfifo "$T/pipe"
named() { timeout 20 bash -c 'source scripts/setup-avakiosc.sh; version_in "$1"; echo end' sh "$1" || echo hangs; }
is "a pipe instead of the app does not hang" "$(named "$T/pipe")" end
cp "$T/pipe" "$T/upd-config" 2>/dev/null & CP=$!; sleep 0.2; kill "$CP" 2>/dev/null || true
rm -f "$T/upd-config"; mkfifo "$T/upd-config"
export -f updating; export T
is "nor instead of the settings" "$(timeout 20 bash -c 'set -euo pipefail; updating "$1" no "" | grep -c "AVAkiOSC updated"' sh "$NOW" || echo hangs)" 1
rm -f "$T/upd-config"

# What is in the home of the kiosk user is removed and restored as that user
(
  # shellcheck source=/dev/null
  source scripts/setup-avakiosc.sh
  set +e
  STATE_DIR="$T/un" kiosk_home="$T/home"
  mkdir -p "$STATE_DIR/backup$T/home" "$T/home" "$T/sys"
  echo old > "$STATE_DIR/backup$T/home/.profile"; chmod 600 "$STATE_DIR/backup$T/home/.profile"
  echo new > "$T/home/.profile"; echo x > "$T/sys/file"
  as_kiosk() { echo "kiosk: $1" >> "$T/as"; "$@"; }
  touch "$T/as"
  remove_recorded "$T/sys/file"
  restore_recorded "$T/home/.profile"
  kiosk_home=""; remove_recorded "$T/sys/other"   # no such user: nothing is "in its home"
  true
) 2>/dev/null
is "in the home: as the kiosk user" "$(tr '\n' ' ' < "$T/as")" "kiosk: rm kiosk: tar "
is "restored with its rights" "$(cat "$T/home/.profile") $(stat -c %a "$T/home/.profile") $([ -e "$T/sys/file" ] || echo gone)" "old 600 gone"

# A power cut while the desktop app is replaced: a unit outside of its folder puts it back
unit="$(sed -n '/^sudo tee "\/etc\/systemd\/system\/\$RECOVER"/,/^UNIT$/p' scripts/install-rpi4.sh)"
is "the Pi installer brings the recovery unit" "$(grep -c '^ExecStart=/bin/mv ${INSTALL_DIR}.old ${INSTALL_DIR}$\|^ConditionPathExists=!${INSTALL_DIR}$\|^ConditionPathIsDirectory=${INSTALL_DIR}.old$' <<<"$unit")" 3
is "and enables it" "$(grep -c '^sudo systemctl enable "\$RECOVER"' scripts/install-rpi4.sh)" 1
line_of() { grep -n -m1 "$1" scripts/install-rpi4.sh | cut -d: -f1; }
enable="$(line_of '^sudo systemctl enable "\$RECOVER"')"
is "before the program is replaced for the first time" "$([ -n "$enable" ] && [ "$enable" -lt "$(line_of '^install_program "')" ] && echo before)" before
directives() { grep -v '^#\|^Description=\|^$' | sed 's|\${INSTALL_DIR}|/opt/AVAkiOSC|g'; }
is "the same unit as the Update button installs" "$(sed '1d;$d' <<<"$unit" | directives)" "$(directives < packaging/update/avakiosc-desktop-recover.service)"

# get-avakiosc.sh with a package of its own
mkdir -p "$T/get/avakiosc-kiosk-1.2.3/scripts" "$T/bin"
for f in setup-avakiosc install-sbc install-rpi4; do
  printf 'echo "%s: $* ${AVK_APPIMAGE_URL:-}"\n' "$f" > "$T/get/avakiosc-kiosk-1.2.3/scripts/$f.sh"
done
tar -czf "$T/get/kiosk.tar.gz" -C "$T/get" avakiosc-kiosk-1.2.3
printf '#!/bin/sh\necho "${AS_UID:-0}"\n' > "$T/bin/id"; chmod +x "$T/bin/id"
make_get() {  # $1 = sha256
  sed "s|@VERSION@|1.2.3|g; s|@KIOSK_URL@|file://$T/get/kiosk.tar.gz|; s|@KIOSK_SHA256@|$1|; s|@APPIMAGE_URL@|https://example.invalid/a|; s|@APPIMAGE_SHA256@|0|" \
    scripts/get-avakiosc.sh.in > "$T/get.sh"
}
run_get() { PATH="$T/bin:$PATH" sh "$T/get.sh" "$@" 2>/dev/null | grep -v '^Downloading' || true; }
make_get "$(sha256sum "$T/get/kiosk.tar.gz" | cut -d' ' -f1)"
is "get: every mark is filled" "$(grep -c '@[A-Z0-9_]*@' "$T/get.sh" || true)" 0
is "get: setup with the options" "$(run_get --update --yes)" "setup-avakiosc: --update --yes "
is "get: a small board" "$(run_get --sbc --url 'https://example.org/a b')" "install-sbc: --url https://example.org/a b "
is "get: a Pi, as the user, with the AppImage" "$(AS_UID=1000 run_get --url x --pi)" "install-rpi4: --url x https://example.invalid/a"
is "get: not as root, not installed" "$(AS_UID=1000 run_get)" ""
make_get 0000
is "get: another file: nothing runs" "$(run_get --update)" ""

exit $fail
