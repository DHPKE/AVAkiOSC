# AVAkiOSC

OSC / UDP-controlled browser kiosk for **Linux**, **macOS** and **Windows**. Versions for Android and iOS are planned.

A full-screen browser window is controlled remotely via OSC or plain UDP text messages — navigate to a URL, reload, clear cache, and more. Devices advertise themselves on the local network via **mDNS** so you never need to look up an IP address.

AVAkiOSC also shows content without another web server or player:

- **[Streams](#streams)**: HLS and WebRTC, from the address of the stream
- **[Roomwire](#roomwire)** projects: user interfaces for rooms, connected to a Q-SYS Core
- **[Node.js apps and Node-RED flows](#nodejs-apps-and-node-red-flows)**, also from BrightSign Pack

---

## Table of contents

1. [Quick start (desktop)](#quick-start-desktop)
2. [Escaping kiosk mode](#escaping-kiosk-mode)
3. [Web admin panel](#web-admin-panel)
4. [Streams](#streams)
5. [Node.js apps and Node-RED flows](#nodejs-apps-and-node-red-flows)
6. [Roomwire](#roomwire)
7. [OSC command reference](#osc-command-reference)
8. [UDP plaintext command reference](#udp-plaintext-command-reference)
9. [Finding devices on the network (mDNS)](#finding-devices-on-the-network-mdns)
10. [Configuration file](#configuration-file)
11. [Building from source](#building-from-source)
12. [Mobile (Android / iOS) - planned](#mobile-android--ios---planned---no-release-available)
13. [Linux kiosk machine setup](#linux-kiosk-machine-setup)

---

## Quick start (desktop)

### Download a release

Go to [Releases](https://github.com/DHPKE/AVAkiOSC/releases) and download the file for your platform:

| Platform | File |
|---|---|
| macOS (Apple Silicon) | `AVAkiOSC-*-arm64.dmg` |
| macOS (Intel) | `AVAkiOSC-*.dmg` |
| Linux (Debian / Ubuntu) | `avakiosc_*.deb` |
| Linux (any distro) | `AVAkiOSC-*.AppImage` |
| Windows | `AVAkiOSC-Setup-*.exe` |

macOS 13 (Ventura) or newer is required.

### Run in development mode (no kiosk)

```bash
npm install
npm run dev          # windowed, no kiosk lock — F12 opens DevTools
```

### Run in full kiosk mode

```bash
npm start            # full-screen kiosk, all OS-level chrome hidden
```

---

## Escaping kiosk mode

The kiosk window is intentionally lock-down. Here is how to exit depending on your situation:

### Via the web admin panel (recommended)

Open a browser on **any other device** on the same network and go to:

```
http://<hostname>.local:8080
```

Log in with the credentials from your config (default: `admin` / `changeme`), then use the **Stop** button to navigate the kiosk to `about:blank`, or **Restart** to reload.

To fully quit the app from the admin panel, use the OS-level approach below — there is no remote quit command by design (safety).

### Keyboard shortcuts (when you have a keyboard attached)

| OS | Action | Shortcut |
|---|---|---|
| **All** | Exit dev mode (`--no-kiosk`) | `Alt+F4` / `Cmd+Q` |
| **All** | Kiosk mode | The shortcuts to quit, close, reload or open DevTools do nothing. A closed window opens again. Copy and paste work |
| **Windows** | Task Manager | `Ctrl+Shift+Esc`, then end the `avakiosc` process |
| **macOS** | Force quit | `Cmd+Option+Esc`, select AVAkiOSC |
| **Linux (X11)** | Kill window | `Ctrl+Alt+T` on another TTY, then `pkill avakiosc`. On a Raspberry Pi set up with `install-rpi4.sh`, first end the loop that starts it again: `pkill -f 'pgrep -x avakiosc'` |
| **Linux (kiosk machine)** | Switch TTY | `Ctrl+Alt+F2`, log in, then `sudo systemctl stop avakiosc` |

### Via SSH (headless / kiosk machine)

```bash
ssh user@<hostname>
sudo systemctl stop avakiosc
```

### Via OSC or UDP (from a controller)

Send the `stop` command — this navigates the kiosk to a blank page but keeps the app running (ready to receive a `start` or `goto` command):

```
OSC:  /stop
UDP:  stop
```

### Disable kiosk mode permanently

Set `kiosk: false` in your config file (see [Configuration](#configuration-file)) and restart the app. The window will be a normal resizable frame with a title bar — press `F12` to open DevTools.

---

## Web admin panel

The built-in HTTP admin panel runs on port **8080** by default (configurable).

**Access:** `http://<hostname>.local:8080`

Protected by HTTP Basic Auth — default credentials: `admin` / `changeme`.  
**Change these before deploying** via the config file (`web_user`, `web_pass`).

### What you can do from the admin panel

| Page | What it is for |
|---|---|
| **Kiosk** | What is on screen now, open another page or stream, reload, start page, black screen |
| **Apps** | Upload Node.js apps and Node-RED flows, show them on the kiosk, see their log and data |
| **Roomwire** | Import projects of Roomwire Studio, connect them to the Q-SYS Core, show a room on the kiosk or load it at every start |
| **Startup** | What loads at the start (a website, a stream or an app), and when the kiosk returns to it |
| **Schedule** | Times at which the page is loaded again, time server |
| **Display and input** | Mouse pointer, touch, keyboard, test picture. On the Linux kiosk also the screensaver: a clock with your own logo and full-screen backgrounds |
| **Network** | Name and addresses to copy, IP settings (Linux; the desktop app needs NetworkManager for them) |
| **System** | Device name, watchdog, always on top, restart. In the desktop app also start with the computer and quit |
| **Commands** | All OSC, UDP and HTTP commands with your own values, ready to copy into a control system |

### Watchdog

The desktop app starts a small second process, which starts AVAkiOSC again when it crashes, or when it does not respond for two minutes. If it keeps crashing, the pause before the next start grows up to a minute. To end AVAkiOSC, use **Quit** on the **System** page: a program that is ended in the task manager comes back. Switch the watchdog off there, or with `watchdog: false` in the configuration. It does not run with `--no-kiosk`. On the Debian kiosk, systemd does the same, and a page that crashes, or hangs for more than a minute, is loaded in a new browser.

The desktop app also looks after what it shows: a page that crashes, or does not respond for two minutes, is loaded again. After a crash of the graphics process, such as during the update of a driver, the page is loaded again too, and after several of them AVAkiOSC starts again. When the cache on the disk is larger than 500 MB, it is emptied. What websites store themselves, such as offline data, is not: **Clear browser data** deletes it, and logins too. The Debian kiosk with Chromium does the same: after a crash of the graphics process it starts the browser again, at most once an hour, and otherwise only loads the page again.

Some pages need more and more memory over the weeks. When AVAkiOSC with its pages uses more than half of the memory (4 GB at most) and has run for a day, the desktop app starts again. The Debian kiosk starts the browser again when less than 7 % of the memory is free, at most every 6 hours.

A page that cannot be loaded, or that never answers, is tried again until it is there. When two devices take a Roomwire room from each other again and again, the **Roomwire** page says so: each room can only be shown by one device.

---

## Streams

Enter the address of an HLS or WebRTC stream wherever AVAkiOSC takes an address: as the start page, under **Open a page or stream**, or with `goto` over OSC and UDP. It plays full screen, and needs no website, app or internet connection.

| Stream | Address |
|---|---|
| HLS | ends in `.m3u8`: `http://10.0.0.5:8888/hall/index.m3u8` |
| WebRTC | the WHEP address of the server, ends in `/whep`: `http://10.0.0.5:8889/hall/whep` |
| Another address | with `hls://` or `whep://` instead of `http://`, and `hlss://` or `wheps://` instead of `https://`: `whep://10.0.0.5:1984/api/webrtc?src=hall` |

WebRTC has the shorter delay. HLS is some seconds behind, and also plays recordings, which start again at their end.

- **Login:** `http://user:password@10.0.0.5/hall/whep`. Characters such as `@`, `:` and `#` have to be encoded: `%40`, `%3A`, `%23`.
- **Without sound:** add `#muted`. **Fill the screen**, and cut off what does not fit: add `#cover`. Both: `#muted&cover`.
- **Interruptions:** AVAkiOSC connects again until the stream is back, also when the picture stands still without an error. After some seconds the screen says what is wrong.
- A stream that is the start page is not interrupted by the return to the start page, and the Linux kiosk shows no screensaver over a stream.
- **Formats:** H.264 plays everywhere. H.265 depends on the computer and does not play in the Chromium of Debian. The sound of HLS can be AAC or Opus. Browsers have no AAC in WebRTC: such a stream needs Opus, or has no sound.
- Browsers cannot play RTSP, SRT, RTMP or multicast. A server such as [MediaMTX](https://github.com/bluenviron/mediamtx) turns them into HLS and WebRTC.
- **Linux kiosk:** with the WPE browser, which the installer chooses for weak hardware, only HLS plays, and without sound. The server of the stream has to allow other websites (CORS), as most streaming servers do. The desktop app has neither limit.
- **ASUS Tinker Board (RK3288), Linux kiosk with Chromium on X11** (`BROWSER_ENGINE=chromium`, as `install-sbc.sh` does; not WPE or Cage): H.264 is decoded by the hardware, which shows 1080p60 smoothly. This also holds for videos in web pages. If the browser crashes with it, AVAkiOSC goes on without it by itself. Switch: WebAdmin → System → *Decode in the hardware*. How it works: [video/video-decoder.c](video/video-decoder.c).
- **Other small ARM boards:** Chromium decodes the video without the help of the hardware there. Use a stream with 1080p30 or 720p.

---

## Node.js apps and Node-RED flows

AVAkiOSC runs your own apps on the kiosk and shows their pages, on macOS, Windows and Linux. It takes the same projects as [BrightSign Pack](https://github.com/DHPKE/BrightsignApp), and its packages and backups too. The installers include Node.js 24, so nothing else has to be installed.

1. Open the web admin panel and switch on **Run apps** on the **Apps** page. It is off at first.
2. Choose a file or a folder, or paste flows from the clipboard, and press **Upload**.
3. Press **Show on kiosk** to show it now. **Load at start** is green while the app starts with AVAkiOSC and loads first. Press it again to switch that off: the app no longer starts by itself, and the website loads at the next start. The same choice is on the **Startup** page: **Load at start: Website / App**.

An app that only has to run in the background starts by itself while **Start with AVAkiOSC** is on (**Autostart** on the Linux kiosk).

| Upload | What happens |
|---|---|
| Flows exported from Node-RED (`.json`) | Installs Node-RED 4.1.20 and the modules of all nodes, also of those that the export does not name |
| Node-RED user folder (`.zip`, `.tgz`) | The same, with its settings, modules and credentials. Include hidden files such as `.config.runtime.json`, which has the key of the credentials |
| Node.js project (`.zip`, `.tgz`, `.tar`...) | `npm ci` or `npm install` (or pnpm, yarn), `npm run build` if there is one, then the `start` script, `main`, `index.js`, `server.js` or `app.js` |
| Package or backup of BrightSign Pack (`.zip`) | Runs as it is, also without internet. Projects in BrightScript and packages that only show a website are refused |
| Project of Roomwire Studio (`.zip`) | Has a page of its own, see [Roomwire](#roomwire) |
| Script (`.js`) | Runs it |

FYI:

- **Node-RED has no editor on the kiosk.** Change the flows on your computer and upload them again.
- **Folders:** the browser packs a folder before it uploads it. It leaves out `.git`, and `node_modules` of projects, so npm installs the modules again. For a kiosk without internet, upload a `.zip` or `.tgz` with `node_modules` instead.
- **Port:** the app gets a free one as `PORT`, a package keeps its own if it is free. If an app ignores `PORT`, AVAkiOSC finds out where it listens.
- **Page:** a Node-RED dashboard is found automatically. Enter another page under **Data**. While the app starts, the kiosk says so, and loads the page as soon as it is there.
- **Updates:** upload an app with the same name. The old version runs until the new one is installed, and stays if that fails. Files that the app wrote into its own folder are lost.
- **Crashes:** an app that ends is started again, after a longer pause each time (up to a minute). One that does not respond for two minutes too, unless it needs a start script.
- **Data:** shows every variable that the app describes or uses (`process.env.NAME`, `env.get('NAME')` in function nodes, `${NAME}` in the fields of other nodes, `.env`). The inputs and outputs work as in [App data of BrightSign Pack](https://github.com/DHPKE/BrightsignApp/blob/main/docs/app-data.md): `brightsign` in `package.json`, empty variables in flow tabs, `process.on('brightsign-inputs')`, `process.emit('brightsign-output')` and `setOutput` in function nodes. You can add any other environment variable. They are stored as plain text.
- **Differences to a player:** modules with compiled code work here. What needs a BrightSign player, such as `@brightsign/...` modules, does not.
- **Security:** apps can do everything that AVAkiOSC may do on the computer, and whoever has the password of the web admin panel can upload them. Change the default password first.

Apps are stored in the folder `apps` of [userData](#where-is-userdata).

---

## Roomwire

AVAkiOSC runs projects of Roomwire Studio, the tool for user interfaces of rooms, directly on the kiosk and connects them to a Q-SYS Core. This works in the desktop app and on the Linux kiosk (not tried on macOS yet), needs no other web server, and no switch on the **Apps** page.

### Set up a project

1. In Roomwire Studio, download the package for the web server.
2. Open the **Roomwire** page of the web admin and import the `.zip` as it is. On a Linux kiosk without Node.js, the page first offers to download it.
3. Under **Connection**, enter the IP address of the Core and save. The page then shows whether the Core and every room are connected.
4. Press **Show on kiosk** or **Load at start** next to a room. **Load at start** is green while it is on, and pressing it again switches it off. For panels that open the rooms from this kiosk while it shows something else, switch on **Start with AVAkiOSC** (**Autostart** on the Linux kiosk).

**Stop** ends a project until the next start of the device. To keep it off, also switch off **Autostart** (desktop app: **Start with AVAkiOSC**) in its row.

### Connection

Everything that stays empty is as in Roomwire Studio, and what you enter has priority. A project without a Core runs as a simulation.

| Setting | Meaning |
|---|---|
| **Q-SYS Core: IP address** | The Core, or the computer that runs Q-SYS Designer in emulation |
| **Q-SYS Core: connection** | **Roomwire plugin (UDP)**, **QRC with a Text Controller (TCP)**, or a simulation without a Core |
| **Roomwire plugin: UDP port of room 1** | Usually 1720. Room 2 has the next one, and so on |
| **QRC: TCP port, user, PIN** | Usually port 1710. User and PIN only if the Core asks for a login |
| **Who can open the rooms** | At first only this kiosk, see below |

### Several panels

**Connect only one AVAkiOSC to a room.** The Roomwire plugin talks to one device per room. If two run the same project, they take the room from each other again and again, even though both may show **Connected**.

To show a room on more panels, or to change it directly from Roomwire Studio:

1. On the AVAkiOSC with the connection, choose **Also other panels and Roomwire Studio** under **Connection**. The access rules of the rooms must allow the other devices too.
2. On the other panels, open `http://<address of this AVAkiOSC>:<port>/<room>`, such as `http://192.168.1.20:3000/1`, as a website. The port is that of the project in Roomwire Studio, or another one if it was not free: the **Kiosk** page shows the address while the room is on the screen.

### Good to know

- **Logic** of the rooms also runs while another page is on the screen.
- **Changes from Roomwire Studio** are shown at once. After a change of the Core, the project starts again by itself.
- **Update:** import a new package with the same name. It replaces the rooms with those in the package. The connection stays.
- **Keys:** the package contains the key of Roomwire Studio and the token for Q-SYS. Do not publish it.

---

## OSC command reference

Default port: **9000 UDP**

| Address | Arguments | Action |
|---|---|---|
| `/goto` | `string url` | Navigate to URL, or play a [stream](#streams) |
| `/start` | *(optional)* `string url` | Navigate to URL (or home if no arg) |
| `/home` | — | Navigate to home URL |
| `/stop` | — | Navigate to `about:blank` |
| `/app` | `string name` | Show an uploaded app |
| `/reload` | — | Reload current page |
| `/restart` | *(optional)* `string url` | Navigate to URL (or home) |
| `/clear` | — | Clear browser cache and storage |
| `/set_reset_time` | `int seconds` | Set auto-reset timer (0 = disabled) |
| `/status` | — | Log current status to console |
| `/test_mode` | `int` 1 or 0 | Test picture with the name and IP addresses |
| `/hide_cursor`, `/disable_touch`, `/disable_keyboard` | `int` 1 or 0 | Hide the mouse pointer, block touch or the keyboard |
| `/always_on_top` | `int` 1 or 0 | Bring the page back in front when another window opens |
| `/hardware_video` | `int` 1 or 0 | Linux kiosk with Chromium on an ASUS Tinker Board: decode videos in the hardware. Starts the browser again |
| `/launch_at_login` | `int` 1 or 0 | Start with the computer (desktop app only: the Debian kiosk always does) |
| `/restart_app` | — | Restart AVAkiOSC |
| `/sync_ntp` | — | Set the clock from the time server |

The **Commands** page of the web admin panel lists them ready to copy.

**Example** (from TouchOSC, QLab, or any OSC app):
- Target: `<hostname>.local` port `9000`
- Message: `/goto` with string arg `https://my-show-page.com`

**URLs** can start with `http://`, `https://` or `file://`. Without one of these, `http://` is added, so `example.com` and `localhost:3000` work. [Streams](#streams) can also start with `hls://`, `hlss://`, `whep://` or `wheps://`. Everything else except `about:blank` is refused. This also applies to UDP, the web admin panel and `start_url`.

OSC itself has no signature or password: `allowed_ips` in the [configuration](#configuration-file) is what protects it.

---

## UDP plaintext command reference

Default port: **9100 UDP**

Send a plain UTF-8 text packet:

```
goto https://example.com
app my-app
reload
home
stop
clear
set_reset_time 300
```

Useful for simple integrations (shell scripts, lighting consoles, custom hardware):

```bash
echo "goto https://example.com" | nc -u <hostname>.local 9100
```

### Optional HMAC authentication

Set `hmac_secret` in config. Then **every** command needs a hex HMAC-SHA256 signature as its last token, also those without arguments. Commands without a valid one are ignored. Sign the other tokens, joined by one space:

```
goto https://example.com <hex_hmac_of_"goto https://example.com">
reload <hex_hmac_of_"reload">
```

```bash
cmd="goto https://example.com"
echo "$cmd $(printf %s "$cmd" | openssl dgst -sha256 -hmac "$SECRET" | sed 's/.* //')" | nc -u <hostname>.local 9100
```

---

## Finding devices on the network (mDNS)

AVAkiOSC advertises two mDNS services on startup:

| Service type | Name | Resolves to |
|---|---|---|
| `_osc._udp` | `AVAkiOSC (<device-name>)` | OSC control port |
| `_http._tcp` | `AVAkiOSC Admin (<device-name>)` | Web admin port |

**From a browser:** `http://<hostname>.local:8080`

**From an OSC controller** (TouchOSC, Chataigne, QLab, etc.): browse for `_osc._udp` services — the kiosk will appear by name with its address and port pre-filled.

**From the command line:**
```bash
# macOS / Linux with avahi
dns-sd -B _osc._udp local          # macOS
avahi-browse _osc._udp             # Linux
```

**Device name** is the machine hostname by default. Override with `mdns_name` in config.

---

## Configuration file

AVAkiOSC looks for a config file in this order:

1. Path in the `AVAKIOSC_CONFIG` environment variable
2. `<userData>/config.yaml` (writable app data folder)
3. `/etc/avakiosc/config.yaml` (Linux system-wide)

If none is found, built-in defaults are used. A file that is damaged is kept as `config.yaml.bad`, and the next one is used.

### Full config reference

```yaml
# What to load on startup and after auto-reset: website (start_url, also a stream) or app (start_app)
start_mode: website
start_url: "https://example.com"
start_app: ""            # name of an uploaded app

# Enable full-screen kiosk mode (false = windowed, useful for development)
kiosk: true

# Automatically load the website or app again after this many seconds of inactivity (0 = disabled)
reset_time: 3600

# mDNS device name — shown in OSC browser and web admin
# Default: machine hostname
mdns_name: "my-kiosk"

# OSC UDP listener
osc_bind: "0.0.0.0"
osc_port: 9000

# UDP plaintext listener
udp_text_bind: "0.0.0.0"
udp_text_port: 9100

# Web admin panel
web_bind: "0.0.0.0"   # use 127.0.0.1 to restrict to localhost only
web_port: 8080
web_user: "admin"
web_pass: "changeme"  # CHANGE THIS

# Optional: restrict OSC/UDP control to specific IP addresses
# Leave empty ([]) to allow all
allowed_ips: []
#  - "192.168.1.50"
#  - "10.0.0.1"

# Optional HMAC-SHA256 secret for UDP plaintext authentication
# Leave empty to disable
hmac_secret: ""

# Start kiosk browser on launch
autostart: true

# Start AVAkiOSC again when it crashes or hangs (desktop app)
watchdog: true

# Run uploaded Node.js apps and Node-RED flows
node_apps_enabled: false
```

### Where is userData?

| OS | Path |
|---|---|
| macOS | `~/Library/Application Support/avakiosc/` |
| Windows | `%APPDATA%\avakiosc\` |
| Linux | `~/.config/avakiosc/` |

---

## Building from source

**Prerequisites:** Node.js 22+, npm

```bash
git clone https://github.com/DHPKE/AVAkiOSC.git
cd AVAkiOSC
npm install

# Development (windowed, F12 = DevTools)
npm run dev

# Production kiosk
npm start

# Tests
npm test

# Package for distribution (downloads the Node.js of the apps)
npm run build:mac      # → dist/*.dmg
npm run build:linux    # → dist/*.deb + *.AppImage
npm run build:win      # → dist/*-Setup.exe
npm run build:all      # all three
```

---

## Mobile (Android / iOS) - planned - no release available

The mobile app uses [Capacitor](https://capacitorjs.com/). The kiosk display is a fullscreen `<iframe>` — your JS OSC/UDP context stays alive while the iframe shows kiosk content.

**Triple-tap the top left corner** of the screen to open the settings overlay.

### Prerequisites

- Android: Android Studio
- iOS: Xcode (macOS only)

### Build

```bash
cd src/mobile
npm install
npm run build                  # bundle JS → dist/

# First time only
npx cap add android
npx cap add ios

# After every JS change
npx cap sync

# Open in IDE
npx cap open android           # Android Studio
npx cap open ios               # Xcode
```

### Mobile OSC commands

Same as desktop — all commands listed in the [OSC reference](#osc-command-reference) above are supported. The app listens on the configured OSC port (default 9000) via `@capacitor-community/udp`.

> **iOS note:** UDP sockets require the app to be in the foreground. This is the expected behaviour for a kiosk that is always on-screen.

---

## Linux kiosk machine setup

For a dedicated Debian/Ubuntu kiosk machine that boots straight into the browser, use the legacy installer script (installs Chromium + Python-based service). All installer scripts, systemd units, and a sample config now live in [`Debian-installer/`](Debian-installer/) — see [INSTALL.md](INSTALL.md) for full instructions.

```bash
sudo bash Debian-installer/setup-avakiosc.sh
```

The Debian kiosk can also host **Node.js apps and Node-RED flows** and show them in the kiosk browser: upload them on the *Apps* page of the WebAdmin, and AVAkiOSC installs and runs them. Node.js and npm are installed by the setup script. See [INSTALL.md › Node.js apps](INSTALL.md#nodejs-apps).

For the new Electron-based service on Linux, install the `.deb` from Releases and enable it as a systemd service:

```bash
sudo dpkg -i avakiosc_*.deb
sudo systemctl enable --now avakiosc
```

The service runs as the current user's desktop session. For a true headless kiosk, configure autologin and add `avakiosc` to the autostart of your window manager.
