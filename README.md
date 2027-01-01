# AVAkiOSC

OSC / UDP-controlled browser kiosk for **Linux**, **macOS** and **Windows**. Versions for Android and iOS are planned.

There are two programs with one version number and one behaviour: the **desktop app** (Windows, macOS, Linux desktop) and the **Linux kiosk** (a device with Debian, Armbian or Raspberry Pi OS that only shows the page). This page describes both. What one of them cannot do is listed under [What a platform cannot do](#what-a-platform-cannot-do).

A full-screen browser window is controlled remotely via OSC or plain UDP text messages — navigate to a URL, reload, clear cache, and more. Devices advertise themselves on the local network via **mDNS** so you never need to look up an IP address.

AVAkiOSC also shows content without another web server or player:

- **[Streams](#streams)**: HLS and WebRTC, from the address of the stream
- **[Roomwire](#roomwire)** projects: user interfaces for rooms, connected to a Q-SYS Core
- **[Node.js apps and Node-RED flows](#nodejs-apps-and-node-red-flows)**, also from BrightSign Pack

---

## Table of contents

1. [Quick start (desktop)](#quick-start-desktop)
2. [Updating](#updating)
3. [Escaping kiosk mode](#escaping-kiosk-mode)
4. [Web admin panel](#web-admin-panel)
5. [How the kiosk behaves](#how-the-kiosk-behaves)
6. [Streams](#streams)
7. [Node.js apps and Node-RED flows](#nodejs-apps-and-node-red-flows)
8. [Roomwire](#roomwire)
9. [OSC command reference](#osc-command-reference)
10. [UDP plaintext command reference](#udp-plaintext-command-reference)
11. [HTTP API](#http-api)
12. [Finding devices on the network (mDNS)](#finding-devices-on-the-network-mdns)
13. [Configuration file](#configuration-file)
14. [What a platform cannot do](#what-a-platform-cannot-do)
15. [What is new in 0.3.1](#what-is-new-in-031)
16. [Building from source](#building-from-source)
17. [Mobile (Android / iOS) - planned](#mobile-android--ios---planned---no-release-available)
18. [Linux kiosk machine setup](#linux-kiosk-machine-setup)

---

## Quick start (desktop)

### Download a release

Go to the [download page](https://github.com/DHPKE/AVAkiOSC/releases/latest) and take the file for your platform:

| Platform | File |
|---|---|
| Windows | `AVAkiOSC.Setup.<version>.exe` |
| macOS (Apple Silicon) | `AVAkiOSC-<version>-arm64-mac.zip` (or `-arm64.dmg`) |
| macOS (Intel) | `AVAkiOSC-<version>-mac.zip` (or `.dmg`) |
| Linux (Debian / Ubuntu) | `avakiosc_<version>_amd64.deb` or `_arm64.deb` |
| Linux (any distro) | `AVAkiOSC-<version>.AppImage` or `-arm64.AppImage` |

macOS 13 (Ventura) or newer is required. A release may come without the `.dmg` files, and a platform may be missing in a release.

These files are the desktop app. The Linux kiosk is installed with a script: see [Linux kiosk machine setup](#linux-kiosk-machine-setup).

The last version with files for macOS is [0.2.4](https://github.com/DHPKE/AVAkiOSC/releases/tag/v0.2.4), as long as a newer release has none.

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

## Updating

Since 0.3.1 every kind of device has an **Update** button: web admin, **System** page, **Update**. Nothing is ever installed by itself.

1. Open the **System** page. It shows the installed and the newest version. **Check for updates** asks again.
2. Press **Update to …** and confirm. The screen goes dark for a moment. Settings and apps stay.
3. Wait. The page loads itself again and says **Updated from … to …**.

| Device | What happens |
|---|---|
| Windows | Installs and starts AVAkiOSC again. If it is installed for all users, Windows asks for permission on the screen of that computer |
| macOS | Replaces AVAkiOSC.app and starts it again. It has to be in a folder that you may change, such as Applications. The builds have no Apple certificate, so macOS may ask again for access to the local network, camera or microphone: look at the screen after an update |
| Linux AppImage | Replaces the file, under the same name, and starts it again. If the new version does not start, the former one comes back |
| Linux `.deb`, Raspberry Pi app | Installs and starts again. Whoever is logged in at the computer can update it, without administrator rights. It needs a running desktop session and `pkexec` |
| Linux kiosk | Installs the new version. If it does not start, the former version comes back. After a power cut it finishes at the next start |

Where the button cannot work, it is switched off and says why. Then update by hand.

### From 0.2.5 or older: once by hand

Those versions have no Update button. Take the new files from the [download page](https://github.com/DHPKE/AVAkiOSC/releases/latest). Settings, apps and screensaver pictures stay. The steps for each kind of device are in [INSTALL.md](INSTALL.md#updating).

### What the update contacts

AVAkiOSC asks the internet for updates only when the web admin page asks for it: when you open the **System** page and the last check is older than an hour, when you press **Check for updates**, and when you press **Update**. It then contacts `github.com` and the download servers of GitHub, and sends no settings. A Linux kiosk may also load system packages from the servers of its distribution during an update.

Only files that are signed with the key of AVAkiOSC are installed, and only a newer version. OSC and UDP cannot start an update.

---

## Escaping kiosk mode

The kiosk window is intentionally lock-down. Here is how to exit depending on your situation:

### Via the web admin panel (recommended)

Open a browser on **any other device** on the same network and go to:

```
http://<hostname>.local:8080
```

Log in with the credentials from your config (default: `admin` / `changeme`). On the **Kiosk** page, **Black screen** hides the page, and **Restart…** on the **System** page starts AVAkiOSC anew. **Quit…** there ends the desktop app. The Linux kiosk always runs AVAkiOSC, so it has no Quit. Quitting needs the password of the web admin: OSC and UDP cannot do it.

### Keyboard shortcuts (when you have a keyboard attached)

| OS | Action | Shortcut |
|---|---|---|
| **All** | Exit dev mode (`--no-kiosk`) | `Alt+F4` / `Cmd+Q` |
| **All** | Kiosk mode | The shortcuts to quit, close, reload or open DevTools do nothing. A closed window opens again. Copy and paste work |
| **Windows** | Task Manager | `Ctrl+Shift+Esc`, then end the whole task `AVAkiOSC` |
| **macOS** | Force quit | `Cmd+Option+Esc`, select AVAkiOSC |
| **Linux desktop** | End the program | From another text console (`Ctrl+Alt+F3`) or over SSH: `pkill avakiosc`. On a Raspberry Pi set up with `install-rpi4.sh`, first end the loop that starts it again: `pkill -f 'pgrep -x avakiosc'` |
| **Linux kiosk** | Stop the service | The kiosk has no other text console: log in over SSH, see below |

`pkill avakiosc` ends the watchdog together with the program. A program that crashes, or whose process alone is ended, is started again (see [Watchdog](#watchdog-crashes-and-memory)). **Quit** in the web admin ends it for good.

### Via SSH (headless / kiosk machine)

```bash
ssh user@<hostname>
sudo systemctl stop avakiosc
```

### Via OSC or UDP (from a controller)

Send the `stop` command: the screen turns black and stays black, while AVAkiOSC and its browser keep running. `home`, `goto` or `start` show a page again.

```
OSC:  /stop
UDP:  stop
```

### Disable kiosk mode permanently (desktop app)

Set `kiosk: false` in your config file (see [Configuration](#configuration-file)) and restart the app. The window will be a normal resizable frame with a title bar — press `F12` to open DevTools. The Linux kiosk has no such mode.

---

## Web admin panel

The built-in HTTP admin panel runs on port **8080** by default (configurable).

**Access:** `http://<hostname>.local:8080`

Protected by HTTP Basic Auth — default credentials: `admin` / `changeme`.  
**Change these before deploying** via the config file (`web_user`, `web_pass`). On the Linux kiosk, a settings file without one of the two lets nobody in.

### What you can do from the admin panel

The panel is the same on every platform. A switch or button that this device does not have is shown switched off, with the reason next to it.

| Page | What it is for |
|---|---|
| **Kiosk** | What is on screen now, open another page or stream, reload, start page, black screen, clear browser data |
| **Apps** | Upload Node.js apps and Node-RED flows, show them on the kiosk, see their log and data |
| **Roomwire** | Import projects of Roomwire Studio, connect them to the Q-SYS Core, show a room on the kiosk or load it at every start |
| **Startup** | What loads at the start (a website, a stream or an app), and when the kiosk returns to it |
| **Schedule** | Times at which the page is loaded again, time server |
| **Display and input** | Screen rotation, mouse pointer, touch, keyboard, on-screen keyboard, test picture, and the [screensaver](#screensaver) with its pictures |
| **Network** | Name and addresses to copy, [IP settings](#ip-settings) |
| **System** | Device name, watchdog, start with the computer, always on top, restart, quit, the version of AVAkiOSC and [Update](#updating) |
| **Commands** | All OSC, UDP and HTTP commands with your own values, ready to copy into a control system |

Saved settings work at once, without a restart of AVAkiOSC or the browser. The page on the screen only changes when the start page changed.

---

## How the kiosk behaves

### Pages

- **Waiting:** while a server or an app is not ready, the screen shows a spinner and the reason, and the page appears as soon as it answers.
- **Errors:** a page that answers with error 404 or 5xx, or that is still loading after two minutes, is tried again, with growing pauses.
- **New windows:** `window.open` and links with `target=_blank` load their `http` or `https` address in the kiosk window. Nothing else opens.
- **Message boxes** are answered at once: `alert` is closed, `confirm` and `prompt` are cancelled, and leaving a page is allowed. `suppress_dialogs: false` in the configuration brings the boxes back.
- **Permissions:** pages are refused camera, microphone, location and notifications. In kiosk mode, downloads, printing and file dialogs do not open. The desktop app also refuses opening other programs, screen capture, access to files and reading the clipboard. It can allow what a page needs: `allowed_permissions: [media]` is camera and microphone, and the log names each refused permission once. MIDI, keeping the screen on and the logins of pages inside pages work without it. On the Linux kiosk this is a [policy file of the browser](INSTALL.md#only-the-page-on-the-screen).
- **Return:** after `reset_time` seconds without a command, the start page (or start app) is loaded again. A stream that is the start page is not interrupted.

### Stop, restart, reload, clear

| Command | What happens |
|---|---|
| `stop` | Black screen. The browser keeps running. No return to the start page and no screensaver until a command shows a page |
| `restart` | The browser (desktop app: the window) starts anew with the address, or the start page |
| `reload` | Loads the page again. Opens the browser if it is closed |
| `clear` | Deletes cache, cookies and everything that websites have stored, logins too. The page stays |

### Screensaver

A moving clock that appears after `screensaver_timeout` seconds without input (120, at least 10), with the start page loaded beneath. Any touch, click or key ends it and does nothing on the page, and so does a command that shows a page. It does not appear over a stream, on the test picture or on the black screen. Upload a logo of your own, or show none, and add full-screen backgrounds, which take turns every `screensaver_interval` seconds (60, at least 5).

It is **on** on the Linux kiosk and **off** in the desktop app until you switch it on, on the **Display and input** page.

### Mouse pointer, touch, keyboard

**Hide the mouse pointer** hides it everywhere on the page, also while it loads. Without the switch, the Linux kiosk with Chromium on X11 hides a pointer that does not move; elsewhere it stays as the system shows it. **Block touch** and **Block the keyboard** keep the page from reacting. All three are also OSC and UDP commands.

### IP settings

Under **Network**: DHCP, or an address, gateway and DNS servers of your own (IPv4). On the Linux kiosk, and in the desktop app on a Linux computer with NetworkManager, new settings are only **tried** for 3 minutes. The page moves to the new address; log in there and press **Keep**. With **Undo**, or without **Keep**, the old settings come back, also when AVAkiOSC or the computer starts again before that. Windows and macOS: change the address in the settings of the computer. Linux desktop: [what it needs](INSTALL.md#ip-settings-on-the-linux-desktop).

### Watchdog, crashes and memory

A program, browser or page that **crashes** is always started or loaded again. One that **hangs** for two minutes is too, while the watchdog is on (**System** page, or `watchdog: false`). A page that does this 3 times in 10 minutes is replaced by the start page. In the desktop app a small second process does this; if AVAkiOSC keeps crashing, the pause before the next start grows up to a minute. A program of which only one process is ended, for example in the task manager, comes back, so end it with **Quit** on the **System** page. It does not run with `--no-kiosk`. On the Linux kiosk, systemd does the same.

After a crash of the graphics process, such as during the update of a driver, the desktop app loads the page again, and starts again after several of them. The Linux kiosk with Chromium starts the browser again, at most once an hour, and otherwise only loads the page again.

Some pages need more and more memory over the weeks. When AVAkiOSC with its pages uses more than half of the memory (4 GB at most) and has run for a day, the desktop app starts again. The Linux kiosk starts the browser again when less than 7 % of the memory is free, at most every 6 hours. The desktop app also empties a cache on the disk that is larger than 500 MB.

When two devices take a Roomwire room from each other again and again, the **Roomwire** page says so: each room can only be shown by one device.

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
- A stream that is the start page is not interrupted by the return to the start page, and no screensaver covers a stream.
- **Formats:** H.264 plays everywhere. H.265 depends on the computer and does not play in the Chromium of Debian. The sound of HLS can be AAC or Opus. Browsers have no AAC in WebRTC: such a stream needs Opus, or has no sound.
- Browsers cannot play RTSP, SRT, RTMP or multicast. A server such as [MediaMTX](https://github.com/bluenviron/mediamtx) turns them into HLS and WebRTC.
- **Linux kiosk:** with the WPE browser, which the installer chooses for weak hardware, only HLS plays, and without sound. The server of the stream has to allow other websites (CORS), as most streaming servers do. The desktop app has neither limit.
- **ASUS Tinker Board (RK3288), Linux kiosk with Chromium on X11** (`BROWSER_ENGINE=chromium`, as `install-sbc.sh` does; not WPE or Cage): H.264 is decoded by the hardware, which shows 1080p60 smoothly. This also holds for videos in web pages. If the browser crashes with it, AVAkiOSC goes on without it by itself. Switch: WebAdmin → System → *Decode in the hardware*. How it works: [video/video-decoder.c](video/video-decoder.c).
- **Other small ARM boards:** Chromium decodes the video without the help of the hardware there. Use a stream with 1080p30 or 720p.

---

## Node.js apps and Node-RED flows

AVAkiOSC runs your own apps on the kiosk and shows their pages, on macOS, Windows and Linux. It takes the same projects as [BrightSign Pack](https://github.com/DHPKE/BrightsignApp), and its packages and backups too. The desktop app includes Node.js 24, and the setup script of the Linux kiosk installs it.

1. Open the web admin panel and switch on **Run apps** on the **Apps** page. It is off at first.
2. Choose a file or a folder, or paste flows from the clipboard, and press **Upload**.
3. Press **Show on kiosk** to show it now. **Load at start** is green while the app starts with AVAkiOSC and loads first. Press it again to switch that off: the app no longer starts by itself, and the website loads at the next start. The same choice is on the **Startup** page: **Load at start: Website / App**.

An app that only has to run in the background starts by itself while **Start with AVAkiOSC** is on.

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
- **Updates:** upload an app with the same name. The old version runs until the new one is installed, and is then running or stopped as before. If the update fails, the old version stays, and the app says why. Files that the app wrote into its own folder are lost. **Reinstall** runs the installation again and keeps those files; without internet the installed version stays. The Linux kiosk needs free space for both versions while it updates.
- **Crashes:** an app that ends is started again, after a pause that grows from 2 seconds to a minute. After three crashes in a row it shows as failed, and is still tried again. One that does not respond for two minutes is started again too, unless it needs a start script.
- **Data:** shows every variable that the app describes or uses (`process.env.NAME`, `env.get('NAME')` in function nodes, `${NAME}` in the fields of other nodes, `.env`). The inputs and outputs work as in [App data of BrightSign Pack](https://github.com/DHPKE/BrightsignApp/blob/main/docs/app-data.md): `brightsign` in `package.json`, empty variables in flow tabs, `process.on('brightsign-inputs')`, `process.emit('brightsign-output')` and `setOutput` in function nodes. You can add any other environment variable. They are stored as plain text.
- **Differences to a player:** modules with compiled code work here. What needs a BrightSign player, such as `@brightsign/...` modules, does not.
- **Security:** apps can do everything that AVAkiOSC may do on the computer, and whoever has the password of the web admin panel can upload them. Change the default password first.

Apps are stored in the folder `apps` of [userData](#where-is-userdata), on the Linux kiosk in `/opt/avakiosc/apps`.

---

## Roomwire

AVAkiOSC runs projects of Roomwire Studio, the tool for user interfaces of rooms, directly on the kiosk and connects them to a Q-SYS Core. This works in the desktop app and on the Linux kiosk (not tried on macOS yet), needs no other web server, and no switch on the **Apps** page.

### Set up a project

1. In Roomwire Studio, download the package for the web server.
2. Open the **Roomwire** page of the web admin and import the `.zip` as it is. On a Linux kiosk without Node.js, the page first offers to download it.
3. Under **Connection**, enter the IP address of the Core and save. The page then shows whether the Core and every room are connected.
4. Press **Show on kiosk** or **Load at start** next to a room. **Load at start** is green while it is on, and pressing it again switches it off. For panels that open the rooms from this kiosk while it shows something else, switch on **Start with AVAkiOSC**.

**Stop** ends a project until the next start of the device. To keep it off, also switch off **Start with AVAkiOSC** in its row.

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
| `/goto` | *(optional)* `string url` | Show the address, or play a [stream](#streams). Without one: the start page |
| `/start` | *(optional)* `string url` | The same as `/goto` |
| `/home` | — | Show the start page |
| `/stop` | — | Black screen |
| `/app` | `string name` | Show an uploaded app |
| `/reload` | — | Load the page again |
| `/restart` | *(optional)* `string url` | Start the browser anew with the address, or the start page |
| `/clear` | — | Delete cache, cookies and everything that websites have stored |
| `/set_reset_time` | `int seconds` | Return to the start page after this time (0 = never). Whole numbers only |
| `/status` | — | Write the status into the log |
| `/test_mode` | `1` or `0` | Test picture with the name, the IP addresses and the version |
| `/hide_cursor`, `/disable_touch`, `/disable_keyboard` | `1` or `0` | Hide the mouse pointer, block touch or the keyboard |
| `/always_on_top` | `1` or `0` | Bring the page back in front when another window opens |
| `/hardware_video` | `1` or `0` | Linux kiosk with Chromium on an ASUS Tinker Board: decode videos in the hardware. Starts the browser again |
| `/launch_at_login` | `1` or `0` | Start with the computer. The Linux kiosk always does |
| `/restart_app` | — | Restart AVAkiOSC, and the apps that start with it |
| `/sync_ntp` | — | Set the clock from the time server |

A switch without a value means **on**. `0`, `false`, `off` and `no` switch off. Arguments that a command does not need are ignored. Commands and values that cannot be used are written into the log. The watchdog and quitting need the password of the web admin, so OSC and UDP do not have them.

The **Commands** page of the web admin panel lists them ready to copy.

**Example** (from TouchOSC, QLab, or any OSC app):
- Target: `<hostname>.local` port `9000`
- Message: `/goto` with string arg `https://my-show-page.com`

**URLs** can start with `http://`, `https://` or `file://`. Without one of these, `http://` is added, so `example.com` and `localhost:3000` work. [Streams](#streams) can also start with `hls://`, `hlss://`, `whep://` or `wheps://`. Everything else except `about:blank` is refused. This also applies to UDP, the web admin panel and `start_url`.

OSC itself has no signature or password: `allowed_ips` in the [configuration](#configuration-file) is what protects it. Commands from the device itself are always accepted.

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
hide_cursor 1
```

The commands, their values and the rules for addresses are those of [OSC](#osc-command-reference).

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

## HTTP API

Control systems can also use the web admin: same port, HTTP Basic Auth with its user and password.

| Request | What it does |
|---|---|
| `POST /api/command` with `{"cmd": "goto", "params": {"url": "https://example.com"}}` | Any command of the OSC table, without the `/`. Parameters: `url`, `name` (for `app`), `seconds` (for `set_reset_time`), `value` (for switches). Also `watchdog`, and `quit_app` in the desktop app. `sync_ntp` answers with the real result |
| `GET /api/status` | What the device does now, see [below](#status) |
| `GET /api/config` | All settings with the values in use, without password and HMAC secret |
| `POST /api/config` | Changes settings: `start_mode`, `start_url`, `start_app`, `start_page`, `reset_time`, `mdns_name`, `hide_cursor`, `disable_touch`, `disable_keyboard`, `test_mode`, `always_on_top`, `launch_at_login`, `watchdog`, `screensaver_enabled`, `screensaver_timeout`, `screensaver_interval`, `ntp_server`, `reload_schedules`, `hardware_video`, in the desktop app also `kiosk`. One wrong value and nothing is saved |

The other requests of the web admin page:

| Request | What it does |
|---|---|
| `POST /api/input` with `{"disable_touch": true}` | `hide_cursor`, `disable_touch`, `disable_keyboard`: `true` or `false` |
| `GET`, `POST /api/screen` | Screen rotation: `{"rotation": "normal"}`, `left`, `right` or `inverted` (Linux kiosk) |
| `GET`, `POST /api/keyboard` | On-screen keyboard: `{"enabled": true}` (Linux kiosk) |
| `GET /api/network` | The network interfaces, and the settings that are being tried (`trial`) |
| `POST /api/network` | Tries settings: `{"device": "eth0", "mode": "manual", "address": "192.168.1.50", "prefix": 24, "gateway": "192.168.1.1", "dns": "192.168.1.1"}`, or `"mode": "auto"` |
| `POST /api/network/keep`, `/undo` | Keeps the tried settings, or goes back |
| `GET /api/screensaver` | Which logo, and the names of the backgrounds |
| `GET`, `POST /api/screensaver/logo` | The own logo. Send the picture as the body (PNG, JPEG or WebP) |
| `POST /api/screensaver/logo/standard`, `/none` | The usual logo, or none |
| `POST /api/screensaver/backgrounds` | Adds a background: the picture as the body |
| `GET`, `DELETE /api/screensaver/backgrounds/<name>` | Shows or removes one |
| `GET /api/update` | Installed and newest version, and how far an [update](#updating) is |
| `POST /api/update/check` | Asks for the newest version now |
| `POST /api/update/install` with `{"version": "x.y.z"}` | Installs the newest version that is known. The answer comes at once, `GET /api/update` says how far it is |
| `GET /api/apps` | The apps and their state |
| `POST /api/apps?filename=…&name=…&port=…` | Uploads an app: the file as the body. `kind=roomwire` for a project of Roomwire Studio |
| `POST /api/apps/<name>/<action>` | `start`, `stop`, `restart`, `reinstall` (or `retry`), `show`, `home`, `autostart`, `page`, `inputs` |
| `GET /api/apps/<name>/data`, `/log` | Inputs and outputs, and the log |
| `DELETE /api/apps/<name>` | Deletes the app |
| `POST /api/apps/-/enabled` with `{"enabled": true}`, `/-/runtime` | Switches apps on, installs Node.js. Also as `/api/apps/enabled` and `/runtime` |

To change anything under `/api/apps`, send the header `X-AVAkiOSC: 1` too: the desktop app requires it. Requests from another website are refused.

```bash
curl -u admin:changeme -H 'Content-Type: application/json' -d '{"cmd": "home"}' http://<hostname>.local:8080/api/command
```

An error answers with a status of 400 or higher and `{"error": "a sentence that says why"}`.

### Status

`GET /api/status` has the same keys on every platform:

| Keys | Meaning |
|---|---|
| `version`, `platform`, `browser` | Version of AVAkiOSC; `windows`, `mac`, `linux` or `kiosk`; such as `Chromium 148` |
| `active`, `url`, `screen`, `home` | Whether the browser is open, the address on the screen, `page`, `black`, `test` or `screensaver`, and the start page |
| `start_mode`, `start_url`, `start_app`, `reset_time` (`reset_interval`) | What loads at the start, and the return to it |
| `mdns_name`, `mdns`, `hostname`, `ip_addresses` | Device name, whether it is announced, host name, IPv4 addresses |
| `osc_port`, `udp_text_port`, `web_port`, `needs_signature` | Ports, and whether UDP text needs a signature |
| `hide_cursor`, `disable_touch`, `disable_keyboard`, `test_mode`, `always_on_top`, `launch_at_login`, `watchdog`, `hardware_video`, `hardware_video_active` | The switches, and whether videos are decoded in the hardware |
| `crashes` (`restarts`) | How often it had to be started again |
| `ntp_server`, `clock_synchronized`, `reload_schedules` | Time server, whether the clock is set (`null`: unknown), reload times |
| `screensaver_enabled`, `screensaver_timeout`, `screensaver_interval`, `node_apps_enabled` | Screensaver and apps |
| `features` | What this device can do: `true`, or a sentence that says why not |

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

The desktop app looks for a config file in this order:

1. Path in the `AVAKIOSC_CONFIG` environment variable
2. `<userData>/config.yaml` (writable app data folder)
3. `/etc/avakiosc/config.yaml` (Linux system-wide)

If none is found, built-in defaults are used. A file that is damaged is kept as `config.yaml.bad`, and the next one is used.

The Linux kiosk has one file, `/etc/avakiosc/config.yaml`, and keeps a copy of the last good one as `config.yaml.last`. A damaged file is kept as `config.yaml.bad` and replaced by that copy. Without a copy, what can still be read is kept; if the password of the web admin is lost with the file, a random one is written into the new file. More in [INSTALL.md](INSTALL.md#the-settings-file).

### Full config reference

```yaml
# What to load on startup and after auto-reset: website (start_url, also a stream) or app (start_app)
start_mode: website
start_url: "https://example.com"
start_app: ""            # name of an uploaded app

# Automatically load the website or app again after this many seconds without a command (0 = disabled)
reset_time: 3600

# mDNS device name — shown in OSC browser and web admin. Empty: the host name
mdns_name: ""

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

# Restrict OSC/UDP control to these addresses: a list, or one text with commas or spaces
# Leave empty ([]) to allow all. This computer is always allowed
allowed_ips: []
#  - "192.168.1.50"
#  - "10.0.0.1"

# Optional HMAC-SHA256 secret for UDP plaintext authentication
# Leave empty to disable
hmac_secret: ""

# Start kiosk browser on launch (desktop app; false: a command opens it)
autostart: true

hide_cursor: false
disable_touch: false
disable_keyboard: false
test_mode: false
always_on_top: false
watchdog: true           # start again what hangs
suppress_dialogs: true   # answer message boxes of pages at once

# Desktop app: start with the computer, and what pages may use, such as ["media"] for camera and microphone
launch_at_login: false
allowed_permissions: []

# Missing: on on the Linux kiosk, off in the desktop app
screensaver_enabled: false
screensaver_timeout: 120
screensaver_interval: 60

ntp_server: ""           # time server; empty: those of the system
reload_schedules: []     # times to load the page again, best set on the Schedule page

# Run uploaded Node.js apps and Node-RED flows
node_apps_enabled: false

# Desktop app: full-screen kiosk mode (false = windowed, for development)
kiosk: true
```

### Where is userData?

| OS | Path |
|---|---|
| macOS | `~/Library/Application Support/avakiosc/` |
| Windows | `%APPDATA%\avakiosc\` |
| Linux | `~/.config/avakiosc/` |

---

## What a platform cannot do

| Not there | Where | Reason, as the web admin gives it |
|---|---|---|
| Start with the computer can be switched off | Linux kiosk | This device always starts AVAkiOSC |
| Quit | Linux kiosk | This device always runs AVAkiOSC |
| Screen rotation | Desktop app | Turn the screen in the display settings of this computer |
| On-screen keyboard of AVAkiOSC | Desktop app | Use the on-screen keyboard of this computer |
| On-screen keyboard | Linux kiosk with Chromium on X11, installed without a touchscreen | Not installed, because no touchscreen was connected |
| On-screen keyboard | Linux kiosk with Cage or WPE | Not available with the browser of this device |
| Always on top | Linux kiosk with Cage or WPE | There are no other windows on this device |
| Hide the mouse pointer | Linux kiosk with WPE | Not available with the browser of this device |
| Block touch, block the keyboard | Linux kiosk with an old system (the kernel has no `inhibited` switch) | The system of this device is too old for this |
| IP settings | Windows, macOS | Change the IP address in the settings of this computer |
| IP settings | Linux desktop without NetworkManager | Needs NetworkManager |
| Switch for decoding videos in the hardware | Everything except the Linux kiosk with Chromium on X11 on an ASUS Tinker Board | The browser decides this by itself here |
| Install Node.js | Desktop app | Included in AVAkiOSC |
| Update | Desktop app that was not installed (started from the source) | Only an installed AVAkiOSC can update itself |
| Update | Linux `.deb` or Raspberry Pi app, for a user who may not install programs or without a desktop session | Update AVAkiOSC on this computer with its package, because this user may not install programs |
| Update | Linux `.deb` or Raspberry Pi app on a system without `pkexec` | This computer has no pkexec. Install the package pkexec for the Update button, or update AVAkiOSC with its package |
| Update | macOS, started from the disk image | Move AVAkiOSC to the Applications folder first |
| Update | Linux kiosk from an old installation without an install record | This kiosk was installed without an install record: update it with get-avakiosc.sh --update |

Also:

- **WPE** (the browser of weak hardware) cannot be looked into as Chromium can: errors 404 and 5xx of another computer, later errors and the two-minute limit of a load go unnoticed, and message boxes and new windows are left to the browser. It plays only HLS, without sound.
- **Windows** can only set the clock from the time server that is set in Windows. With another one, **Sync now** says so.

---

## What is new in 0.3.1

Version 0.3.1 has an **Update** button on every kind of device (see [Updating](#updating)), and makes the desktop app and the Linux kiosk behave the same. What you may notice after an update from 0.2.5 or older:

**Commands**
- A switch without a value now switches **on** (before: off).
- `stop` is a black screen that stays. It no longer returns to the start page by itself, and the Linux kiosk no longer closes its browser for it.
- `restart` starts the browser (desktop app: the window) anew.
- `goto` without an address goes to the start page. `set_reset_time` takes only whole numbers of seconds.
- Addresses are checked and completed on every platform: `example.com` works, `javascript:` or `rtsp:` are refused.
- `clear` now also deletes logins and everything that websites have stored.
- `allowed_ips` is matched exactly, and programs on the device itself are always allowed.
- Over HTTP, unknown commands, unknown or wrong settings and apps without a page are refused with a reason.

**On the screen**
- A waiting page with the reason instead of an empty or black screen. Pages that answer 404 are tried again.
- New windows and `target=_blank` links open in the kiosk window.
- Message boxes are answered at once, and pages are refused camera, microphone, location, notifications and more. The desktop app can [allow it](#pages).
- A crashed page always comes back, also with the watchdog off. A hang is ended after two minutes.
- The test picture shows the version, and "No network" when there is none.

**Web admin**
- One page for all platforms. Saving no longer restarts the Linux kiosk.
- The desktop app has the screensaver (off until you switch it on) and, on Linux with NetworkManager, the IP settings with **Keep** and **Undo**.

**Apps**
- The old version keeps running while an update installs. A crashing app is started again after 2 seconds, then after longer pauses.
- The Linux kiosk needs free space for two versions of an app while it updates.

**Linux kiosk:** when the browser does not start any more, the screen session and then the device are started again, and a device whose kernel stopped restarts by itself ([details](INSTALL.md#when-the-device-hangs)). The settings of a damaged `config.yaml` are taken from a copy, and deleted login or browser lines are filled in from it. How to update: [INSTALL.md](INSTALL.md#updating).

---

## Building from source

How a version is released: [docs/RELEASE.md](docs/RELEASE.md).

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
npm run build:mac      # → dist/*.dmg + *.zip
npm run build:linux    # → dist/*.deb + *.AppImage
npm run build:win      # → dist/*.exe
npm run build:all      # all three (on a Mac only)
```

The `.dmg` files can only be built on a Mac. The `.zip` packages for macOS can also be built on Linux (`scripts/build-mac-on-linux.sh`).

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

For a dedicated Debian/Ubuntu kiosk machine that boots straight into the browser, use the installer (it installs Chromium and the Python service). [INSTALL.md](INSTALL.md#3-dedicated-debianubuntu-kiosk-machine-python-installer) has the full instructions.

```bash
wget -O get-avakiosc.sh https://github.com/DHPKE/AVAkiOSC/releases/latest/download/get-avakiosc.sh &&
sudo bash get-avakiosc.sh
```

The Debian kiosk can also host **Node.js apps and Node-RED flows** and show them in the kiosk browser: upload them on the *Apps* page of the WebAdmin, and AVAkiOSC installs and runs them. Node.js and npm are installed by the setup script. See [INSTALL.md › Node.js apps](INSTALL.md#nodejs-apps).

On a Linux computer with a desktop, install the `.deb` from the [download page](https://github.com/DHPKE/AVAkiOSC/releases/latest) instead: see [INSTALL.md](INSTALL.md#1-macos--windows--ubuntu-desktop-electron-app) for how to start it at the login.
