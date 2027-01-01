#!/usr/bin/env bash
# Checks the decisions of scripts/install-sbc.sh without changing the computer: bash test/install-sbc.test.sh
set -euo pipefail
cd "$(dirname "$0")/.."
source scripts/install-sbc.sh
fail=0
is() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1"; echo "  want: $3"; echo "  got:  $2"; fail=1; fi; }
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
board() { printf '%s\0' "$1" > "$T/model"; AVK_MODEL_FILE="$T/model" detect_board; echo "$BOARD"; }
is "Tinker Board S" "$(board 'Rockchip RK3288 Asus Tinker Board S')" tinkerboard
is "Tinker Board 2 is refused" "$(board 'ASUS Tinker Board 2')" unknown
is "Pi 4" "$(board 'Raspberry Pi 4 Model B Rev 1.5')" rpi4
is "CM4" "$(board 'Raspberry Pi Compute Module 4 Rev 1.1')" rpi4
is "Pi 5" "$(board 'Raspberry Pi 5 Model B Rev 1.0')" rpi5
is "Pi 3 is refused" "$(board 'Raspberry Pi 3 Model B Plus Rev 1.3')" unknown
A="quiet loglevel=0 logo.nologo vt.global_cursor_default=0 systemd.show_status=false"
PI="console=serial0,115200 console=tty1 root=PARTUUID=4e639091-02 rootfstype=ext4 fsck.repair=yes rootwait quiet splash plymouth.ignore-serial-consoles cfg80211.ieee80211_regdom=AT"
WANT="console=serial0,115200 root=PARTUUID=4e639091-02 rootfstype=ext4 fsck.repair=yes rootwait cfg80211.ieee80211_regdom=AT console=tty3 $A"
is "Pi command line" "$(quiet_args "console=tty3 $A" <<<"$PI")" "$WANT"
is "a second run changes nothing" "$(quiet_args "console=tty3 $A" <<<"$WANT")" "$WANT"
is "Armbian extraargs" "$(quiet_args "$A" <<<"coherent_pool=2M")" "coherent_pool=2M $A"
is "empty extraargs" "$(quiet_args "$A" <<<"")" "$A"
printf 'verbosity=1\noverlays=i2c1\n' > "$T/env"
set_env "$T/env" verbosity 0; set_env "$T/env" console serial
is "armbianEnv.txt" "$(tr '\n' '|' < "$T/env")" "verbosity=0|overlays=i2c1|console=serial|"
is "protected package stops it" "$( (check_protected $'htop\nchromium') 2>&1 || echo stopped)" "ERROR: the slim-down would remove chromium : nothing was removed
stopped"
is "network manager is protected" "$( (check_protected $'network-manager') >/dev/null 2>&1 || echo stopped)" stopped
is "others pass" "$(check_protected $'htop\nman-db' && echo pass)" pass
# Raspberry Pi OS: raspi-config needs parted and dconf-cli. Those stay, the rest goes
out="$(
  is_installed() { case "$1" in parted|dconf-cli|man-db|htop) true ;; *) false ;; esac; }
  would_remove() {
    local p; for p in "$@"; do case "$p" in parted|dconf-cli) printf '%s\nraspi-config\n' "$p" ;; man-db|htop) echo "$p" ;; esac; done | LC_ALL=C sort -u
  }
  has_touchscreen() { false; }
  DRY_RUN=yes; SLIM_PACKAGES="$SLIM_PACKAGES dconf-cli"
  slim_packages
)"
is "Pi: needed packages are kept" "$(grep -c '^kept' <<<"$out")" 2
is "Pi: the others are removed" "$(tail -n 1 <<<"$out")" "2 packages: htop man-db "
# A download that broke off leaves no script that later runs would take
wget() { : > "$3"; return 4; }   # as wget -q -O FILE URL does without network
HERE="$T"
REPO_RAW=""
is "without an address: nothing is downloaded" "$( (fetch_setup) 2>&1 | grep -c 'get-avakiosc.sh')" 1
REPO_RAW="https://example.invalid"
( fetch_setup ) >/dev/null 2>&1 || true
# shellcheck disable=SC2010
is "no network: no file stays" "$(ls "$T" | grep -c setup-avakiosc || true)" 0
: > "$T/setup-avakiosc.sh"
wget() { echo 'echo installer' > "$3"; }
fetch_setup >/dev/null
is "an empty one is downloaded again" "$(cat "$T/setup-avakiosc.sh")" "echo installer"
exit $fail
