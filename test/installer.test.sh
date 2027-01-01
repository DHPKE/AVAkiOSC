#!/usr/bin/env bash
# Checks the installers without changing the computer: bash test/installer.test.sh
# Needs python3 with yaml (PYTHON=... for another one). The scripts must have LF line ends, as a Linux checkout has them.
set -euo pipefail
cd "$(dirname "$0")/.."
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
fail=0
PY="${PYTHON:-python3}"
"$PY" -c "import yaml" || { echo "FAIL: $PY has no yaml"; exit 1; }
is() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1"; echo "  want: $3"; echo "  got:  $2"; fail=1; fi; }

is "the setup scripts differ in two lines" "$(diff scripts/setup-avakiosc.sh Debian-installer/setup-avakiosc.sh | grep -c '^>' || true)" 2
is "the Pi installers are the same" "$(cmp scripts/install-rpi4.sh Debian-installer/install-rpi4.sh && echo same)" same
is "the units are the same" "$(cmp packaging/systemd/avakiosc.service Debian-installer/avakiosc.service && cmp packaging/systemd/avakiosc-webadmin.service Debian-installer/avakiosc-webadmin.service && echo same)" same

# The settings of a new kiosk: everything that the web admin can change is there
(
  # shellcheck source=/dev/null
  source scripts/setup-avakiosc.sh
  put() { cat > "$T/kiosk.yaml"; }
  tmkdir() { :; }
  chown() { :; }
  # shellcheck disable=SC2034  # read by write_config
  BROWSER_ENGINE_CFG=chromium BROWSER_PROFILE=gpu CHROME_CMD_TEMPLATE="chromium '{url}'" TOUCH_KEYBOARD=no
  write_config
)
PAGE_KEYS="start_mode start_url start_app reset_time mdns_name hide_cursor disable_touch disable_keyboard test_mode always_on_top watchdog screensaver_enabled screensaver_timeout screensaver_interval ntp_server reload_schedules hardware_video"
missing() { "$PY" -c "import sys, yaml; c = yaml.safe_load(open(sys.argv[1])); print(' '.join(k for k in sys.argv[2].split() if k not in c))" "$1" "$2" || echo "could not look"; }
is "a new kiosk has all settings of the page" "$(missing "$T/kiosk.yaml" "$PAGE_KEYS")" ""
is "its example has them too" "$(missing Debian-installer/config.yaml.example "$PAGE_KEYS")" ""
DESKTOP_KEYS="${PAGE_KEYS/ hardware_video/} kiosk launch_at_login suppress_dialogs allowed_permissions"
sed -n '/cat > "\$CONFIG_FILE" <<YAML$/,/^YAML$/p' scripts/install-rpi4.sh | sed '1d;$d; s/\${KIOSK_URL}/https:\/\/example.com/' > "$T/desktop.yaml"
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
  sed() { command sed "${@/#\/opt\/avakiosc\/app\/nodeapps.py/app/nodeapps.py}"; }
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

exit $fail
