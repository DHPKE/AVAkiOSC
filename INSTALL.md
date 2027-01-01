# Installing AVAkiOSC

AVAkiOSC ships two different ways to run it. Pick the one that matches your machine.

| Path | Use case | Browser engine |
|---|---|---|
| **Electron app** (`.deb` / `.dmg` / `.exe` / `.AppImage`) | Desktop machines (macOS, Windows, Ubuntu Desktop), Raspberry Pi | Chromium embedded in Electron |
| **Debian/Ubuntu kiosk installer** ([`Debian-installer/`](Debian-installer/)) | Dedicated headless/kiosk box that boots straight into a locked-down browser | Chromium (apt), falls back to Google Chrome |

---

## 1. macOS / Windows / Ubuntu Desktop (Electron app)

Download the file for your platform from [Releases](https://github.com/DHPKE/AVAkiOSC/releases):

| Platform | File |
|---|---|
| macOS (Apple Silicon) | `AVAkiOSC-*-arm64.dmg` |
| macOS (Intel) | `AVAkiOSC-*.dmg` |
| Ubuntu / Debian | `avakiosc_*_amd64.deb` (or `arm64.deb` on ARM) |
| Linux (any distro) | `AVAkiOSC-*.AppImage` |
| Windows | `AVAkiOSC-Setup-*.exe` |

### Ubuntu / Debian install

```bash
sudo apt update
sudo apt install ./avakiosc_*.deb
```

Launch it:

```bash
avakiosc
```

### Configuration

Config file lookup order:

1. `$AVAKIOSC_CONFIG` environment variable
2. `<userData>/config.yaml` (e.g. `~/.config/avakiosc/` on Linux)
3. `/etc/avakiosc/config.yaml` (Linux system-wide)

See [`config/config.yaml.example`](config/config.yaml.example) for all available options (start URL, kiosk mode, OSC/UDP ports, web admin credentials, etc).

### Autostart on login (Ubuntu Desktop)

```bash
mkdir -p ~/.config/autostart
cp /usr/share/applications/avakiosc.desktop ~/.config/autostart/
```

Then enable automatic login for the user in Settings.

### Building from source

```bash
git clone https://github.com/DHPKE/AVAkiOSC.git
cd AVAkiOSC
npm install
npm run build:linux    # → dist/*.deb + *.AppImage
npm run build:mac      # → dist/*.dmg
npm run build:win      # → dist/*-Setup.exe
```

Requires Node.js 22+.

---

## 2. Raspberry Pi 4 (Raspberry Pi OS 64-bit)

Use [`Debian-installer/install-rpi4.sh`](Debian-installer/install-rpi4.sh). Run as the desktop user (not root):

```bash
curl -fsSL https://raw.githubusercontent.com/DHPKE/AVAkiOSC/main/Debian-installer/install-rpi4.sh -o install-rpi4.sh
bash install-rpi4.sh --url https://example.com
```

Common options:

```bash
--url URL             Kiosk start URL (default: https://example.com)
--resolution WxH       Force display resolution, e.g. 1920x1080
--appimage-url URL     Install from a specific AppImage URL
--appimage-file PATH   Install from a local AppImage file
--desktop-bg HEX       Desktop background color (default: #000000)
--no-autostart         Skip XDG autostart entry
--no-slim              Leave the packages and services of the system as they are
--no-dsi               Switch off a display on the DSI connector, for a kiosk on HDMI only
--direct-video PKG     Smooth 1080p60 videos and streams, see below (path or URL of the package)
--no-direct-video      Back to the desktop app
```

This downloads the latest arm64 AppImage, installs it to `/opt/AVAkiOSC/`, creates a `.desktop` launcher, sets up XDG autostart (AVAkiOSC is started again if it ends), and cleans up the labwc/pcmanfm desktop chrome for a kiosk look.

### Smooth 1080p60 video on the Raspberry Pi 4

The graphics chip of the Pi 4 is too slow to paint a 1080p60 video. Its display can show the picture of the hardware decoder directly, next to the page. `--direct-video` installs the [Python kiosk](#3-dedicated-debianubuntu-kiosk-machine-python-installer) on Cage with a Chromium and a wlroots that can do that, instead of the desktop app:

```bash
bash install-rpi4.sh --direct-video avakiosc-video-rpi4-155.0.8059.79.tar.zst
```

Pictures per second that reached a 1920×1200 screen at 59.95 Hz, same 1080p60 WebRTC stream: desktop app 46.8 with the graphics chip 50 % busy, this kiosk 55 to 59 with 0 %. A video file: 59.4 to 59.9. Pages without video are as fast as before.

- Run it over SSH: the desktop ends during the installation.
- Settings and uploaded apps of the desktop app are taken over. The desktop app stays installed but does not start any more. `--no-direct-video` goes back to it; apps uploaded and settings changed since then are lost.
- Running `install-rpi4.sh` again without options updates AVAkiOSC. The browser is only replaced with `--direct-video` and a newer package: **it gets no security updates from apt**, so show pages that you trust.
- There is no on-screen keyboard.
- The package has to be built; the patches ([hbofz/tenfoot](https://github.com/hbofz/tenfoot)) and build options are in its folder `source`.

---

## 3. Dedicated Debian/Ubuntu kiosk machine (Python installer)

For a headless machine that should boot straight into a locked-down Chromium kiosk (no desktop environment required), use [`Debian-installer/setup-avakiosc.sh`](Debian-installer/setup-avakiosc.sh). This installs Chromium (or Google Chrome as a fallback), a Python-based OSC/UDP + WebAdmin service, and configures autologin + X on `tty1`.

Run as root on Debian 12/13 or Ubuntu:

```bash
sudo bash Debian-installer/setup-avakiosc.sh
```

Or fetch it directly from the repo:

```bash
curl -fsSL https://raw.githubusercontent.com/DHPKE/AVAkiOSC/main/Debian-installer/setup-avakiosc.sh -o setup-avakiosc.sh
sudo bash setup-avakiosc.sh
```

Override defaults via environment variables before running:

```bash
KIOSK_URL="https://my-show-page.com" \
WEBADMIN_PASS="a-strong-password" \
sudo -E bash setup-avakiosc.sh
```

| Variable | Default | Description |
|---|---|---|
| `KIOSK_USER` | `kiosk` | Linux user created for the kiosk session |
| `KIOSK_URL` | `https://example.com` | Start URL |
| `OSC_BIND` / `OSC_PORT` | `0.0.0.0` / `9000` | OSC UDP listener |
| `UDP_TEXT_PORT` | `9100` | Plaintext UDP listener |
| `WEBADMIN_BIND` / `WEBADMIN_PORT` | `0.0.0.0` / `8080` | Web admin panel (reachable from other machines by default; set to `127.0.0.1` to restrict to localhost) |
| `WEBADMIN_USER` / `WEBADMIN_PASS` | `admin` / `changeme` | Web admin credentials — **change this** |
| `BROWSER_ENGINE` | `auto` | `auto` picks the browser from the [hardware check](#hardware-check-and-browser-choice); `chromium`, `chrome` or `wpe` forces one |
| `FORCE_INSTALL` | `no` | `yes` installs even when the machine has no display output |
| `INSTALL_NODEJS` | `yes` | Install the Node.js LTS runtime (node + npm, yarn/pnpm through corepack) to `/opt/avakiosc/node` for [Node.js apps](#nodejs-apps), plus `make`, `gcc`, `g++` and `git` so npm can compile native addons and fetch git dependencies; `no` skips all of it (the runtime can be installed later from the WebAdmin, the compiler and git cannot) |
| `NODE_MAJOR` | `24` (`22` on 32-bit ARM) | Node.js major version to install |

Options:

| Option | What it does |
|---|---|
| *(none)* | Install: checks the hardware, asks once, then installs |
| `--yes` | Do not ask |
| `--appliance` | Leave time zone, locale, time sync and automatic updates alone, and install only what the chosen browser needs. For devices that manage their own system settings, such as the AMX Enzo (its WebUI installs AVAkiOSC this way). |
| `--detect-only` | Only print the hardware check and the browser choice; changes nothing |
| `--update` | Replace the app and service files with the latest ones and restart; settings are kept |
| `--uninstall` | Remove everything the install added and restore everything it changed (see [Uninstalling](#uninstalling)) |

What the script does:

0. Checks the hardware, picks the browser and stops if the machine has no display output (see below).
1. Records the current state of the system in `/var/lib/avakiosc-install` (installed packages, accounts, file list), so `--uninstall` can undo exactly what the install does. If the install fails part-way, it undoes itself.
2. Installs Python 3 with Flask, PyYAML, requests and websocket-client from Debian (nothing is compiled), plus `curl`, `wget`, `sudo` and fonts. Without `--appliance` it also sets time zone, locale and time sync, and installs `build-essential` and `unattended-upgrades`.
3. Creates the `kiosk` Linux user. Its password stays locked (tty1 autologin needs none). Its only root right is a sudo rule for restarting the two services.
4. Sets up a Python virtualenv at `/opt/avakiosc/venv` (Debian's packages plus `python-osc` and `pychrome` from PyPI).
5. Installs the official Node.js LTS build to `/opt/avakiosc/node` (unless `INSTALL_NODEJS=no`) and enables systemd lingering for the kiosk user, so Node.js apps can start at boot.
6. Installs the systemd units [`Debian-installer/avakiosc.service`](Debian-installer/avakiosc.service) and [`Debian-installer/avakiosc-webadmin.service`](Debian-installer/avakiosc-webadmin.service), and autologin on `tty1`.
7. Installs the browser chosen by the hardware check. For Chromium/Chrome also an X session (Xorg, Openbox, on-screen keyboard) and managed policies that lock the homepage and disable incognito/download prompts/password manager. WPE needs no X server.
8. Writes `/etc/avakiosc/config.yaml`, starts everything and **checks that the browser's picture reaches the display** (see below).

After install, review `/etc/avakiosc/config.yaml` and change the web admin password.

Who may send commands: `allowed_ips` limits OSC and UDP text to those addresses (this device is always allowed for OSC, the WebAdmin sends from it). `hmac_secret` requires a signature on every UDP text command, also on those without arguments such as `stop`; OSC has no signature, so limit it with `allowed_ips`.

### Small ARM boards: Tinker Board, Raspberry Pi 4 and 5

[`scripts/install-sbc.sh`](scripts/install-sbc.sh) runs the installer above and then removes everything from the system that a kiosk does not need. Start from a small image without a desktop: Armbian minimal on the Tinker Board, Raspberry Pi OS Lite (64-bit) on a Pi.

```bash
wget https://raw.githubusercontent.com/DHPKE/AVAkiOSC/main/scripts/install-sbc.sh
sudo bash install-sbc.sh --url https://my-show-page.com --password a-strong-password
sudo reboot
```

| Board | State |
|---|---|
| ASUS Tinker Board / Tinker Board S (RK3288, Armbian 26.11, Ubuntu 26.04 base) | Slim-down, quiet boot and tests done on the device |
| Raspberry Pi 4, Raspberry Pi 5 | **Not tested on the hardware yet**, package dependencies checked against Raspberry Pi OS 13 (trixie) |

What it does after the install:

- **Quiet boot:** no kernel text, logo, login prompt or cursor on the screen. On the Tinker Board, messages stay on the serial port. The old boot settings are kept in `/var/lib/avakiosc-slim`.
- **Packages:** removes tools for disks, manuals, compilers and `git`. Node.js apps with native modules that have no ready-made build need the compiler: use `--keep-compiler`.
- **Files:** deletes manuals, translations except German and English, and on Armbian the firmware of other hardware. `/etc/dpkg/dpkg.cfg.d/avakiosc-slim` keeps updates from bringing them back.
- **Logs:** the journal is kept in memory (16 MB at most, gone after a restart), and log files are rotated at 1 MB, checked every hour.

`--dry-run` shows what would be removed, `--report` prints disk, memory, CPU and log figures, `--slim-only` does the same to a kiosk that is installed already, and `--no-slim` leaves the system alone. `setup-avakiosc.sh --uninstall` does not bring back removed packages; they are listed in `/var/lib/avakiosc-slim/removed-packages`.

### Only the page on the screen

Pop-up windows, message boxes of a page, notifications, downloads, printing, file dialogs and questions about location, USB, camera or microphone are refused without asking (`/etc/chromium/policies/managed/avakiosc_quiet.json`). A link that opens a new window therefore does nothing. While a page cannot be reached, the screen stays black and the page is loaded as soon as its server answers. `suppress_dialogs: false` in `config.yaml` allows windows and message boxes again. To let a page use the camera or microphone, add `VideoCaptureAllowedUrls` or `AudioCaptureAllowedUrls` to the policy file.

The **Display** page of the WebAdmin has switches to hide the mouse pointer and to block touch or the keyboard. They work at once and are also OSC and UDP commands (`/hide_cursor`, `/disable_touch`, `/disable_keyboard` with 1 or 0); sent that way, they last until the kiosk restarts.

The on-screen keyboard needs over 100 MB of memory and is only installed when a touchscreen is connected. `TOUCH_KEYBOARD=yes` (or `--touch`) installs it anyway.

### Hardware check and browser choice

Before installing anything, the script reads the hardware from `/sys` and `/proc`: CPU architecture, RAM, display outputs (DRM/KMS connectors and whether a monitor is connected, or a legacy `/dev/fb0`), and the GPU driver behind the render node. The decision is plain script logic, so the same hardware always gets the same result:

| Situation | Result |
|---|---|
| No display output at all (no DRM connectors, no framebuffer), e.g. a server or a VM without a virtual GPU | Stops (exit 2) before changing anything. `FORCE_INSTALL=yes` overrides. |
| Display outputs, but no monitor connected right now | Continues with a note to connect one before rebooting. |
| 32-bit ARM (`armhf`/`armel`) with a 3D-capable GPU, e.g. i.MX6 (etnaviv) | **WPE WebKit** (`cog`) drawing straight to DRM/KMS, without an X server |
| Less than 1.5 GB RAM with a 3D-capable GPU, e.g. Raspberry Pi 3 | **WPE WebKit** |
| 3D-capable GPU and enough RAM, e.g. Raspberry Pi 4/5, Intel/AMD PCs | **Chromium** with GPU acceleration. Chromium's GPU blocklist is overridden for i915, xe, amdgpu, v3d, vc4 and panfrost. |
| No 3D-capable GPU driver (simpledrm, VMs without virgl, fbdev only) | **Chromium** with software rendering (`--disable-gpu`) |
| Less than 1.5 GB RAM and Chromium is used | Adds low-memory flags (fewer renderer processes, no site isolation, small disk cache) |
| Chromium not installable for the architecture | Google Chrome (amd64 only), otherwise WPE WebKit if there is a GPU |

"3D-capable" means a render node driven by one of: i915, xe, amdgpu, radeon, nouveau, vc4, v3d, etnaviv, lima, panfrost, panthor, msm, virtio_gpu or vmwgfx.

The script then installs the first choice, starts the kiosk with it and **checks that its picture really reaches the display**:

- **Monitor connected:** it reads the kernel's display state (`/sys/kernel/debug/dri/*/state`) and waits until the framebuffer on an active output belongs to the browser: `cog` for WPE, `Xorg` for Chromium (X draws Chromium's window). Without kernel debugfs, the browser has to hold the display device open and keep running for 20 seconds instead.
- **No monitor connected:** the browser has to render a page off-screen, as the kiosk user. Chromium has to produce a screenshot in headless mode; cog has to keep rendering in headless mode for 20 seconds.

If the install or the check fails (a missing package, a browser that crashes on this CPU or shows nothing), the script removes that browser again and moves on to the next option. If no option works, it undoes the whole install. The report is saved in `/etc/avakiosc/hardware-report.txt`, and the choice is stored in `config.yaml` as `browser_engine` and `browser_profile`.

**WPE engine notes:** cog is controlled through `cogctl` over the kiosk user's D-Bus session bus. There is no X server, so:

- The on-screen keyboard (onboard) is not available.
- Rotation is passed to cog at launch: changing it in the WebAdmin restarts the browser.
- It plays HLS [streams](README.md#streams) without sound, and has no WebRTC.
- The screensaver measures idle time from `/dev/input` (the kiosk user is in the `input` group).
- Clear Cache restarts cog with empty cache and data folders.
- `wpe_platform_params` in `config.yaml` (default `renderer=gles`) and `wpe_extra_args` are passed to cog.
- If cog exits on its own, AVAkiOSC starts it again within a few seconds. cog's output of its last start is in `~kiosk/.cache/avakiosc-cog.log`.

**Cage instead of X:** `BROWSER_ENGINE=cage` runs Chromium on the Wayland compositor Cage, without X server and on-screen keyboard. It is not the default: on a Tinker Board (three alternating runs each, 1920×1200) X with Openbox reached 58 to 60 fps with 28 to 32 % CPU, Cage 49 to 60 fps with 42 to 45 %, with the same memory in use. Other boards may differ. So far only Cage itself was measured, not an installation with it.

To switch engines later, set `browser_engine: chromium` or `wpe` in `config.yaml` and reboot. The other engine's package must be installed.

### Managing the services

```bash
sudo systemctl status avakiosc avakiosc-webadmin
sudo systemctl restart avakiosc
sudo journalctl -u avakiosc -f
```

The service also logs to `/var/log/avakiosc/avakiosc.log` (rotated at 1 MB, three old files kept).

### Screensaver

A moving clock, which appears when nobody has used the kiosk for a while (**Display and input** in the web admin). It ends with the first touch, click or key, and the start page is there at once, because it was loaded below the clock. That first touch does nothing on the page.

Upload a logo of your own, or show none, and add full-screen backgrounds, which take turns. The pictures are in `/opt/avakiosc/screensaver`; `--update` keeps them, `--uninstall` removes them.

### IP settings

The web admin changes them under **Network**: DHCP, or an address, gateway and DNS server of your own (IPv4). It works with systemd-networkd (also below netplan, as on Armbian), NetworkManager (Raspberry Pi OS) and `/etc/network/interfaces`.

New settings are only tried for 3 minutes. The page moves to the new address; log in there and press **Keep**. Without it the old settings come back, and also when the device restarts before that. So settings for another network cannot be prepared here: the browser has to reach the new address.

With systemd-networkd, the settings are in `/etc/systemd/network/05-avakiosc-<interface>.network`. Delete that file and restart to use those of netplan again.

If you are at the device itself: `sudo avakiosc-network show`, `sudo avakiosc-network try end0 manual 192.168.1.50/24 192.168.1.1 192.168.1.1`, `sudo avakiosc-network try end0 auto`, then `sudo avakiosc-network keep` or `undo`.

### Node.js apps

The kiosk can run your own Node.js apps and Node-RED flows and show them in the kiosk browser. This is off by default: switch on **Run apps** on the WebAdmin's **Apps** page (or set `node_apps_enabled: true` in `config.yaml`).

1. Choose what to upload. [README › Node.js apps and Node-RED flows](README.md#nodejs-apps-and-node-red-flows) lists everything that works, such as:
   - flows exported from Node-RED (`.json`), or a zipped Node-RED user folder
   - a package or backup of BrightSign Pack (`.zip`)
   - a Node.js project (`.zip`, `.tar.gz`, `.tgz`, `.tar.xz`, `.tar.bz2` or `.tar`) with `package.json` at the top or in a single top-level folder:
     ```bash
     npm pack                                   # → my-app-1.0.0.tgz (files listed in package.json "files")
     tar czf my-app.tgz --exclude=node_modules my-app/
     ```
     GitHub's "Download tar.gz" archives work too.
2. Upload it in the WebAdmin, or choose the folder of the project itself: the browser packs it, without `.git` and `node_modules`. Optionally give it a name (default: the `name` from `package.json`, or the file name) and a port (default: the one of the package if it is free, otherwise the next free port from 3001).
3. AVAkiOSC installs and starts it:
   - Dependencies, dev dependencies included: `npm ci` if there is a `package-lock.json` (plain `npm install` if that lockfile is out of sync with `package.json`), otherwise `npm install`. Projects with a `pnpm-lock.yaml` or `yarn.lock` (or a `packageManager` field) are installed with pnpm or yarn through corepack, with npm as the fallback. Native addons are compiled for the device (node-gyp, against the runtime's own headers), and `github:`/`git+` dependencies work.
   - Then `npm run build` if the app has a `build` script.
   - If the archive already contains `node_modules`, the app counts as prebuilt: no install and no build, only `npm rebuild`, which compiles native addons for this device and recreates the `node_modules/.bin` links. This suits devices without internet access; if an addon cannot be rebuilt offline, the log says so. Packages of BrightSign Pack run as they are.
   - Flows run in Node-RED 4.1.20 without its editor.
   - It then starts the app with `PORT=<port>` and `NODE_ENV=production`: the `start` script if there is one, otherwise the file named in `"main"`, `index.js`, `server.js` or `app.js`. An app with none of these is refused with a clear message (a static site needs a `start` script that serves it).
   - The app should listen on `process.env.PORT`. If it listens on a fixed port instead, the WebAdmin says so and **Show in kiosk** opens the port it really uses.
4. Use **Show in kiosk** to open the app in the kiosk browser, or **Load at start** to load it at every boot. The button is green while it is on. Pressing it again switches it off, and the app no longer starts by itself. The **Startup** page has the same choice (**Website** / **App**), where you can also enter the page of an app that has no dashboard. At boot, the kiosk waits up to `local_url_wait` seconds (default 60) for a `localhost` start URL to answer with its page before opening it.
5. **Data** has the inputs and outputs of the app, the variables that it uses without describing them, other environment variables, and the page to show. Apps from an earlier version of AVAkiOSC need a **Reinstall** first.

Uploading an app under an existing name replaces its code but keeps its port and autostart setting. If the new version fails to install or build, the previous version is put back and keeps running, and the error is shown next to the app. Each app has a **Log** with npm's output and the app's stdout/stderr, plus Start/Stop/Restart, **Reinstall** (runs npm again) and **Delete**.

How it works:

- Apps live in `/opt/avakiosc/apps/<name>/`. Their settings and logs are in `/opt/avakiosc/apps/.state/`.
- Each app runs as a systemd **user** service of the kiosk user (`avakiosc-app@<name>.service`), started again 10 seconds after it exits, however often, and at once after a change of its **App data**. While it waits, the WebAdmin shows **exited, restarting…**; **Stop** ends that. Apps with autostart on start at boot.
- An app's log is cut down to its last 256 KB once it grows past 2 MB, so a chatty app cannot fill the disk.
  ```bash
  sudo -u kiosk XDG_RUNTIME_DIR=/run/user/$(id -u kiosk) systemctl --user status 'avakiosc-app@*'
  ```
- Turning the feature off in the WebAdmin stops all apps and keeps them from starting at boot.
- `node`, `npm` and `npx` are on the `PATH` for login shells (`/etc/profile.d/avakiosc-node.sh`). **Install / Retry Node.js runtime** in the WebAdmin downloads the runtime again; this needs internet access.

> After an update from a version that cannot play streams (0.2.4 and all before it, including the older 2.x), run `--update` a second time: the first run still uses the old list of files.

> Uploaded apps run with the kiosk user's permissions. Only upload code you trust, and protect the WebAdmin with a strong password.

---

## Uninstalling

**Electron `.deb` package:**

```bash
sudo apt remove avakiosc
```

**Debian kiosk installer:**

```bash
sudo bash /var/lib/avakiosc-install/setup-avakiosc.sh --uninstall
```

This uses the record the install wrote and works offline:

- Stops the services and removes every file and folder the install created, including `/opt/avakiosc` (Node.js apps too), `/etc/avakiosc`, the units, the tty1 autologin and the console masks.
- Puts back every file it changed from its backup.
- Leaves IP settings made in the web admin as they are, so that the device keeps its address.
- Removes the `kiosk` user (if the install created it) and its lingering.
- Purges the packages the install added, unless software installed later needs them (those are listed as kept).
- Removes accounts that package scripts created, and restores apt's auto/manual marks.
- Ends with a **leftover check** against the file list taken before the install: it lists any file still added, missing or changed outside logs and package lists, or says *Clean*.

Not undone: packages that were already installed and got upgraded as a dependency stay at the newer version, and log entries and apt's package lists stay.

**Older installs without an install record** (before `/var/lib/avakiosc-install` existed):

```bash
sudo systemctl disable --now avakiosc avakiosc-webadmin
sudo rm -rf /opt/avakiosc /etc/avakiosc
sudo rm /etc/systemd/system/avakiosc.service /etc/systemd/system/avakiosc-webadmin.service
sudo rm /etc/systemd/system/getty@tty1.service.d/override.conf
sudo rm -f /etc/profile.d/avakiosc-node.sh
sudo loginctl disable-linger kiosk
sudo userdel -r kiosk   # optional — removes the kiosk user and its home directory
sudo systemctl daemon-reload
```

**Raspberry Pi AppImage install:**

```bash
sudo rm -rf /opt/AVAkiOSC /usr/share/applications/avakiosc.desktop
rm -f ~/.config/autostart/avakiosc.desktop ~/.config/autostart/avakiosc-kiosk.desktop
```
