#!/usr/bin/env python3
"""AVAkiOSC WebAdmin - HTTP admin panel for the AVAkiOSC service"""

import hmac
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from functools import wraps
from urllib.parse import unquote, urlparse
from urllib.error import HTTPError
from urllib.request import urlopen
from xml.sax.saxutils import escape

import yaml
from flask import Flask, Request, Response, jsonify, request
from pythonosc.udp_client import SimpleUDPClient

import nodeapps

# From setup-avakiosc.sh, the sudo rule allows them
NTP_TOOL = '/usr/local/sbin/avakiosc-ntp'
NETWORK_TOOL = '/usr/local/sbin/avakiosc-network'
# from setup-avakiosc.sh, for avahi-daemon; the service user may write into them
MDNS_FILES = {'osc': '/etc/avahi/services/avakiosc-osc.service', 'http': '/etc/avahi/services/avakiosc-admin.service'}
CONFIG_FILE = os.environ.get('AVAKIOSC_CONFIG', '/etc/avakiosc/config.yaml')
MAX_PICTURE_BYTES = 20 * 1024 * 1024
MAX_UPLOAD_BYTES = 1024 * 1024 * 1024  # Node.js app tarballs may ship node_modules


class UploadRequest(Request):
    # Spool uploads to disk next to the apps instead of /tmp, which is RAM-backed (tmpfs) on Debian 13.
    def _get_file_stream(self, total_content_length, content_type, filename=None, content_length=None):
        return tempfile.TemporaryFile(dir=nodeapps.upload_tmp_dir())


app = Flask(__name__)
app.request_class = UploadRequest
app.config['MAX_CONTENT_LENGTH'] = MAX_UPLOAD_BYTES


def read_config():
    with open(CONFIG_FILE) as f:
        return yaml.safe_load(f) or {}


def change_config(changes):
    return nodeapps.change_config(CONFIG_FILE, changes)


def send_osc(command, *args):
    cfg = read_config()
    client = SimpleUDPClient(
        cfg.get('osc_bind') if cfg.get('osc_bind') not in ('0.0.0.0', '', None) else '127.0.0.1',
        cfg.get('osc_port', 9000)
    )
    client.send_message(f"/{command}", list(args))


def restart_avakiosc_service():
    # Relies on the NOPASSWD sudoers rule installed by setup-avakiosc.sh
    subprocess.run(['sudo', 'systemctl', 'restart', 'avakiosc.service'], check=False)


def run_root_tool(tool, *args):
    if not os.path.exists(tool):
        raise nodeapps.AppError(f'Run setup-avakiosc.sh --update on the device first: it brings {os.path.basename(tool)}, which is needed for this')
    r = subprocess.run(['sudo', '-n', tool, *args], capture_output=True, text=True, timeout=90)
    if r.returncode:
        raise nodeapps.AppError((r.stderr or r.stdout).strip() or f'{os.path.basename(tool)} failed')
    return r.stdout


def run_ntp_tool(*args):
    """'set' and the time server of systemd-timesyncd (an empty one brings back those of the installation), or 'sync'"""
    run_root_tool(NTP_TOOL, *args)


def mdns_service(kind, name, cfg):
    """What avahi-daemon tells the network: the same as the desktop app"""
    if kind == 'osc':
        title, transport, port = f'AVAkiOSC ({name})', '_osc._udp', cfg.get('osc_port', 9000)
        texts = [f"udp_text_port={cfg.get('udp_text_port', 9100)}", 'app=avakiosc', 'version=2']
    else:
        title, transport, port = f'AVAkiOSC Admin ({name})', '_http._tcp', cfg.get('web_port', 8080)
        texts = ['path=/', 'app=avakiosc']
    records = ''.join(f'<txt-record>{escape(text)}</txt-record>' for text in texts)
    return ('<?xml version="1.0" standalone="no"?>\n<!DOCTYPE service-group SYSTEM "avahi-service.dtd">\n'
            f'<service-group><name>{escape(title)}</name>'
            f'<service><type>{transport}</type><port>{int(port)}</port>{records}</service></service-group>\n')


def announce(cfg):
    """Writes the name and ports for mDNS. avahi-daemon notices a changed file by itself."""
    for kind, path in MDNS_FILES.items():
        text = mdns_service(kind, cfg.get('mdns_name') or socket.gethostname(), cfg)
        try:
            with open(path, 'r+') as f:
                if f.read() != text:
                    f.seek(0)
                    f.write(text)
                    f.truncate()
        except OSError as e:
            print(f'mDNS: {e}', flush=True)


def is_announced():
    return os.path.exists('/run/avahi-daemon/socket') and all(os.path.exists(path) for path in MDNS_FILES.values())


def answer_watchdog(cfg):
    """systemd starts the WebAdmin again when it does not answer its own requests"""
    bind = cfg.get('web_bind', '0.0.0.0')
    address = f"http://{'127.0.0.1' if bind in ('0.0.0.0', '', None) else bind}:{cfg.get('web_port', 8080)}/"
    while True:
        try:
            with urlopen(address, timeout=10):
                pass
            answers = True
        except HTTPError:
            answers = True   # it asks for the password
        except OSError:
            answers = False
        if answers:
            nodeapps.sd_notify('WATCHDOG=1')
        time.sleep(15)


def is_clock_synchronized():
    try:
        out = subprocess.check_output(['timedatectl', 'show', '-p', 'NTPSynchronized', '--value'], text=True, timeout=3)
        return out.strip() == 'yes'
    except (OSError, subprocess.SubprocessError):
        return None


def get_service_restarts():
    """How often systemd had to start the kiosk again since it was last started on purpose"""
    try:
        out = subprocess.check_output(['systemctl', 'show', '-p', 'NRestarts', '--value', 'avakiosc.service'], text=True, timeout=3)
        return int(out.strip() or 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def get_shown_url(cfg):
    """The page on the screen, None if it cannot be told"""
    if is_wpe(cfg):
        return None
    try:
        with urlopen(f"http://127.0.0.1:{int(cfg.get('debug_port', 9222))}/json", timeout=2) as r:
            pages = [target.get('url', '') for target in json.load(r) if target.get('type') == 'page']
    except (OSError, ValueError):
        return None
    if not pages:
        return None
    if re.match(r'file://[^?]*/player\.html\?', pages[0]):   # a stream
        return unquote(pages[0].split('?', 1)[1])
    return 'Test picture' if pages[0].startswith('data:') else pages[0]


def get_ip_addresses():
    try:
        out = subprocess.check_output(['hostname', '-I'], text=True, timeout=2).strip()
        return out.split() if out else []
    except Exception:
        return []


def is_wpe(cfg):
    return cfg.get('browser_engine', 'chromium') == 'wpe'


def is_wayland(cfg):
    """Chromium on the Cage compositor instead of X11"""
    return not is_wpe(cfg) and cfg.get('display_server', 'x11') == 'wayland'


def has_x11(cfg):
    return not is_wpe(cfg) and not is_wayland(cfg)


def has_keyboard(cfg):
    """The on-screen keyboard needs X11, and is only installed for a touchscreen"""
    return has_x11(cfg) and shutil.which('onboard') is not None


def is_video_decoder_used():
    """Whether the browser was started with it. The kiosk service leaves it out when it crashed."""
    return subprocess.run(['pgrep', '-f', '--', '--enable-features=[^ ]*AcceleratedVideoDecoder,PreferV4L2'], stdout=subprocess.DEVNULL).returncode == 0


def is_chrome_active(cfg):
    if is_wpe(cfg):
        try:
            subprocess.check_output(['pgrep', '-x', 'cog'], timeout=2)
            return True
        except Exception:
            return False
    try:
        with socket.create_connection(('127.0.0.1', cfg.get('debug_port', 9222)), timeout=0.3):
            return True
    except OSError:
        return False


VALID_ROTATIONS = {'normal', 'left', 'right', 'inverted'}


def get_xrandr_output():
    try:
        out = subprocess.check_output(['xrandr', '--query'], text=True, timeout=3)
        for line in out.splitlines():
            if ' connected' in line:
                return line.split()[0]
    except Exception:
        pass
    return None


# Coordinate Transformation Matrix per rotation, so touch input stays aligned with the rotated display.
TOUCH_MATRIX = {
    'normal':   ('1', '0', '0', '0', '1', '0', '0', '0', '1'),
    'left':     ('0', '-1', '1', '1', '0', '0', '0', '0', '1'),
    'right':    ('0', '1', '0', '-1', '0', '1', '0', '0', '1'),
    'inverted': ('-1', '0', '1', '0', '-1', '1', '0', '0', '1'),
}


def get_touch_device_ids():
    ids = []
    try:
        out = subprocess.check_output(['xinput', 'list'], text=True, timeout=3)
        for line in out.splitlines():
            if 'slave  pointer' in line and 'XTEST' not in line and 'touch' in line.lower():
                m = re.search(r'id=(\d+)', line)
                if m:
                    ids.append(m.group(1))
    except Exception:
        pass
    return ids


def apply_touch_rotation(rotation):
    matrix = TOUCH_MATRIX.get(rotation, TOUCH_MATRIX['normal'])
    for dev_id in get_touch_device_ids():
        subprocess.run(
            ['xinput', 'set-prop', dev_id, 'Coordinate Transformation Matrix', *matrix],
            check=False, timeout=3
        )


def apply_rotation(rotation):
    output = get_xrandr_output()
    if not output:
        raise RuntimeError('No connected display output found')
    subprocess.run(['xrandr', '--output', output, '--rotate', rotation], check=True, timeout=5)
    apply_touch_rotation(rotation)


def is_onboard_running():
    try:
        subprocess.check_output(['pgrep', '-x', 'onboard'], timeout=2)
        return True
    except Exception:
        return False


def start_onboard():
    if is_onboard_running():
        return
    env = os.environ.copy()
    # Join the kiosk X session's real D-Bus session bus so onboard's AT-SPI focus
    # detection actually sees Chromium's accessibility events (instead of spawning
    # its own isolated private bus when DBUS_SESSION_BUS_ADDRESS is unset).
    bus_path = f"/run/user/{os.getuid()}/bus"
    if os.path.exists(bus_path):
        env['DBUS_SESSION_BUS_ADDRESS'] = f"unix:path={bus_path}"
    onboard = subprocess.Popen(['onboard'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    threading.Thread(target=onboard.wait, daemon=True).start()  # collects it when it ends


def stop_onboard():
    subprocess.run(['pkill', '-x', 'onboard'], check=False)


def same_secret(given, expected):
    """Compares a login value in constant time; a missing one never matches."""
    if given is None or expected is None:
        return False
    return hmac.compare_digest(str(given).encode(), str(expected).encode())


@app.before_request
def refuse_other_sites():
    """A browser sends the saved login along with requests of other pages too: those may not change anything"""
    origin = request.headers.get('Origin')
    if request.method not in ('GET', 'HEAD', 'OPTIONS') and origin is not None \
            and urlparse(origin).netloc != request.host:
        return jsonify({'error': 'Request from another site refused'}), 403


def require_auth(handler):
    @wraps(handler)
    def wrapped(*args, **kwargs):
        cfg = read_config()
        auth = request.authorization
        if not auth or not same_secret(auth.username, cfg.get('web_user')) \
                or not same_secret(auth.password, cfg.get('web_pass')):
            return Response(
                'Unauthorized', 401,
                {'WWW-Authenticate': 'Basic realm="AVAkiOSC Admin"'}
            )
        return handler(*args, **kwargs)
    return wrapped


PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>AVAkiOSC</title>
  <link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='7' fill='%230b6a63'/%3E%3Cg fill='%23fff' stroke='%23fff' stroke-width='2'%3E%3Cpath d='M16 16L7 7M16 16l5-10M16 16l11-2M16 16l7 9M16 16l-6 8'/%3E%3Crect x='9' y='11' width='14' height='10' rx='2'/%3E%3Ccircle cx='7' cy='7' r='1.6'/%3E%3Ccircle cx='21' cy='6' r='1'/%3E%3Ccircle cx='27' cy='14' r='1'/%3E%3Ccircle cx='23' cy='25' r='1.6'/%3E%3Ccircle cx='10' cy='24' r='1'/%3E%3C/g%3E%3Cpath d='M14 13v6l5-3z' fill='%230b6a63'/%3E%3C/svg%3E">
  <style>
    /*
     * The look of AvaScan: dark, after Apple's Human Interface Guidelines, with a source-list sidebar and a title bar.
     * The same in both web admins: electron/webadmin/index.html and app/webadmin.py (a test compares them).
     */
    :root {
      color-scheme: dark;
      --font: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI Variable Text", "Segoe UI", Inter, Ubuntu, system-ui, sans-serif;
      --mono: "SF Mono", ui-monospace, Menlo, "Cascadia Mono", Consolas, "DejaVu Sans Mono", monospace;
      /* Fills carry white text; the lighter blue and red are for text on dark */
      --blue: #0071e3; --blue-text: #6cb6ff; --green: #30d158; --orange: #ff9f0a; --red: #d70015; --red-text: #ff6961;
      --label: rgba(255, 255, 255, .88); --label-secondary: rgba(235, 235, 245, .65); --mark: rgba(235, 235, 245, .35);
      --separator: rgba(255, 255, 255, .08); --fill: rgba(120, 120, 128, .24); --fill-secondary: rgba(120, 120, 128, .16); --fill-hover: rgba(255, 255, 255, .05);
      --bg-window: #1c1c1e; --bg-sidebar: #232325; --bg-elevated: #2c2c2e; --bg-control: #3a3a3c;
      --radius: 10px; --toolbar-height: 52px; --sidebar-width: 232px;
    }
    *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
    [hidden] { display: none !important; }
    body {
      display: grid; grid-template-columns: var(--sidebar-width) minmax(0, 1fr); height: 100vh; height: 100dvh; overflow: hidden;
      background: var(--bg-window); color: var(--label); font: 13px/1.4 var(--font); -webkit-font-smoothing: antialiased;
    }
    button, input, select, textarea { font: inherit; color: inherit; }
    button { border: 0; background: none; }
    a { color: var(--blue-text); }
    code, .mono { font-family: var(--mono); font-size: 12px; }
    ::placeholder { color: var(--label-secondary); opacity: 1; }
    :focus-visible { outline: 2px solid var(--blue-text); outline-offset: 1px; }
    .symbol { width: 16px; height: 16px; flex: none; fill: none; stroke: currentColor; stroke-width: 1.6; stroke-linecap: round; stroke-linejoin: round; }

    /* Sidebar */
    .sidebar { display: flex; flex-direction: column; min-height: 0; background: var(--bg-sidebar); border-right: 1px solid rgba(0, 0, 0, .5); }
    .brand { display: flex; align-items: center; gap: 8px; flex: none; height: var(--toolbar-height); padding: 0 16px; font-size: 14px; font-weight: 600; letter-spacing: -.01em; }
    .brand svg { width: 22px; height: 22px; }
    .source-list { flex: 1; overflow-y: auto; padding: 0 10px 12px; }
    .source-list h2 { margin: 10px 0 2px; padding: 3px 8px; color: var(--label-secondary); font-size: 11px; font-weight: 600; }
    .source-list a { display: flex; align-items: center; gap: 8px; height: 28px; padding: 0 8px; border-radius: 6px; color: inherit; text-decoration: none; }
    .source-list a:hover { background: var(--fill-hover); }
    .source-list a[aria-current] { background: var(--fill); }
    .source-list a:focus-visible { outline-offset: -2px; }
    .source-list .symbol { color: var(--blue-text); }
    .sidebar-footer { display: flex; align-items: center; gap: 8px; padding: 10px 16px; border-top: 1px solid var(--separator); color: var(--label-secondary); font-size: 11px; }
    .dot { width: 8px; height: 8px; flex: none; border-radius: 50%; background: var(--mark); }
    .dot.active { background: var(--green); }

    /* Title bar */
    main { display: flex; flex-direction: column; min-width: 0; min-height: 0; }
    .toolbar { display: flex; align-items: center; gap: 10px; flex: none; height: var(--toolbar-height); padding: 0 20px; border-bottom: 1px solid var(--separator); }
    .toolbar h1 { font-size: 15px; font-weight: 600; white-space: nowrap; }
    .subtitle { color: var(--label-secondary); font-size: 12px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .nav-toggle, .nav-backdrop { display: none; }

    /* A page: groups of rows with the name on the left and the control on the right */
    .view { flex: 1; overflow: auto; min-height: 0; padding: 20px 20px 72px; }
    .view > section { max-width: 820px; }
    .view h3 { margin: 20px 16px 6px; color: var(--label-secondary); font-size: 12px; font-weight: 600; }
    .view section > h3:first-child { margin-top: 0; }
    .group { border-radius: var(--radius); background: var(--bg-elevated); }
    .group > * + *, .part > * + * { border-top: 1px solid var(--separator); }
    .row { display: flex; align-items: center; gap: 6px 16px; min-height: 42px; padding: 6px 16px; }
    .row > :first-child { flex: 1 1 180px; min-width: 0; font-weight: 500; }
    .row small, .note { display: block; color: var(--label-secondary); font-size: 11px; font-weight: 400; }
    .row > .value { flex: 0 1 auto; min-width: 0; text-align: right; overflow-wrap: anywhere; color: var(--label-secondary); }
    .row > .control { flex: 0 1 380px; min-width: 0; display: flex; align-items: center; justify-content: flex-end; gap: 8px; }
    .note { padding: 6px 16px 0; }
    .actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
    .group > .actions { padding: 8px 16px; }
    .save { margin-top: 12px; justify-content: flex-end; }
    .muted { color: var(--label-secondary); font-size: 12px; }

    /* Controls */
    .btn { height: 28px; padding: 0 14px; border-radius: 7px; background: var(--bg-control); font-weight: 500; white-space: nowrap; }
    .btn:hover { background: #48484a; }
    .btn-primary { background: var(--blue); color: white; }
    .btn-primary:hover { background: #0068d1; }
    .btn-danger { color: var(--red-text); }
    .btn-danger:hover { background: var(--red); color: white; }
    .btn:disabled { background: var(--fill-secondary); color: var(--label-secondary); opacity: .7; }
    .btn[aria-pressed=true] { background: var(--green); color: black; }
    .icon-button { place-items: center; width: 30px; height: 28px; flex: none; border-radius: 7px; color: var(--label-secondary); }
    .icon-button:hover { background: var(--fill-secondary); color: var(--label); }
    .end { margin-left: auto; }
    input:not([type=checkbox]):not([type=radio]), select, textarea { width: 100%; min-width: 0; height: 28px; padding: 0 8px; border: 0; border-radius: 6px; background: var(--fill); }
    select option { background: var(--bg-elevated); }
    input[type=file] { padding: 2px; }
    input[type=file]::file-selector-button { height: 24px; margin-right: 8px; padding: 0 10px; border: 0; border-radius: 5px; background: var(--bg-control); color: inherit; font: inherit; font-weight: 500; }
    input[type=number].short { width: 100px; flex: none; }
    input[type=time] { width: 100px !important; flex: none; }
    textarea { height: 90px !important; padding: 6px 8px !important; resize: vertical; font: 12px var(--mono); }
    .switch { appearance: none; flex: none; position: relative; width: 38px; height: 22px; border-radius: 11px; background: var(--fill); transition: background .2s; }
    .switch::after { content: ''; position: absolute; top: 2px; left: 2px; width: 18px; height: 18px; border-radius: 50%; background: white; transition: transform .2s; }
    .switch:checked { background: var(--green); }
    .switch:checked::after { transform: translateX(16px); }
    .switch:disabled { opacity: .5; }
    .segments { display: inline-flex; gap: 2px; flex: none; padding: 2px; border-radius: 8px; background: var(--fill-secondary); }
    .segments label { position: relative; }
    .segments input { position: absolute; inset: 0; opacity: 0; }
    .segments span, .seg { display: flex; align-items: center; height: 26px; padding: 0 14px; border-radius: 6px; color: var(--label-secondary); font-weight: 500; }
    .segments span:hover, .seg:hover { color: var(--label); }
    .segments input:checked + span, .seg.active { background: #636366; color: var(--label); }
    .segments input:focus-visible + span { outline: 2px solid var(--blue-text); }

    /* Schedules */
    .days { display: flex; flex-wrap: wrap; gap: 4px; }
    .day { min-width: 38px; height: 26px; border-radius: 6px; background: var(--fill); color: var(--label-secondary); }
    .day[aria-pressed=true] { background: var(--blue); color: white; font-weight: 600; }

    /* Apps */
    summary { padding: 11px 16px; font-weight: 500; }
    details > .part { border-top: 1px solid var(--separator); }
    .app { padding: 12px 16px; }
    .project { margin-top: 20px; }
    .project .row { padding-inline: 0; }
    .app-head { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 8px; margin-bottom: 8px; }
    .app-head strong { font-size: 13px; font-weight: 600; }
    .pill { padding: 0 8px; border-radius: 10px; background: var(--fill-secondary); color: var(--label-secondary); font-size: 11px; }
    .pill.ok { background: var(--green); color: black; }
    .pill.warn { background: var(--orange); color: black; }
    .pill.bad { background: var(--red); color: white; }
    .app-err, .app-note { margin-bottom: 8px; color: var(--orange); font-size: 12px; overflow-wrap: anywhere; }
    .app-err { color: var(--red-text); }
    .app-panel { margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--separator); }
    .view .app-panel h3 { margin: 14px 0 6px; }
    .view .app-panel h3:first-child { margin-top: 0; }
    .data-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 10px; }
    .field label { display: block; margin-bottom: 3px; }
    .field label, .field small { color: var(--label-secondary); font-size: 12px; }
    .log-box { max-height: 320px; margin: 8px 0; padding: 8px 12px; overflow: auto; border-radius: var(--radius); background: var(--bg-elevated); font: 12px/1.6 var(--mono); white-space: pre-wrap; overflow-wrap: anywhere; }
    .app .log-box { background: var(--bg-window); }
    .outputs { width: 100%; border-collapse: collapse; }
    .outputs td { height: 28px; padding: 4px 8px 4px 0; border-top: 1px solid var(--separator); overflow-wrap: anywhere; }

    /* Commands */
    .command { padding: 8px 16px; }
    .command strong { font-weight: 500; }
    .lines { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
    .copy { display: inline-flex; align-items: center; gap: 10px; max-width: 100%; min-height: 28px; padding: 3px 10px; border-radius: 6px; background: var(--fill); text-align: left; }
    .copy:hover { background: var(--bg-control); }
    .copy code { overflow-wrap: anywhere; }
    .copy span { color: var(--label-secondary); font-size: 11px; white-space: nowrap; }
    .copy .symbol { width: 14px; height: 14px; color: var(--blue-text); }

    #toast {
      position: fixed; bottom: 20px; left: 50%; z-index: 9; width: max-content; max-width: min(560px, calc(100vw - 32px)); padding: 10px 16px; transform: translateX(-50%);
      border: 1px solid rgba(255, 255, 255, .1); border-radius: var(--radius); background: var(--bg-control); box-shadow: 0 8px 30px rgba(0, 0, 0, .45); opacity: 0; visibility: hidden; transition: opacity .2s, visibility .2s;
    }
    #toast.show { opacity: 1; visibility: visible; }
    #toast.error { background: var(--red); color: white; }

    ::-webkit-scrollbar { width: 10px; height: 10px; }
    ::-webkit-scrollbar-thumb { border: 3px solid transparent; border-radius: 5px; background: rgba(255, 255, 255, .2) padding-box; }
    ::-webkit-scrollbar-corner { background: transparent; }

    /* Narrow windows: the sidebar slides in */
    @media (max-width: 900px) {
      body { grid-template-columns: minmax(0, 1fr); }
      .toolbar { padding: 0 10px; }
      .nav-toggle { display: grid; }
      .sidebar { position: fixed; z-index: 5; inset: 0 auto 0 0; width: min(280px, 85vw); visibility: hidden; transform: translateX(-100%); transition: transform .2s ease, visibility .2s; }
      .nav-open .sidebar { visibility: visible; transform: none; box-shadow: 0 8px 30px rgba(0, 0, 0, .45); }
      .nav-open .nav-backdrop { display: block; position: fixed; z-index: 4; inset: 0; background: rgba(0, 0, 0, .4); }
    }
    /* Phones: the control below its name */
    @media (max-width: 640px) {
      .view { padding: 12px 12px 72px; }
      .row { flex-wrap: wrap; }
      .row:has(> .value) { flex-wrap: nowrap; }
      .row:has(> .value) > :first-child { flex-basis: 90px; }
      .row > .control { flex: 1 1 100%; justify-content: flex-start; }
    }
    @media (pointer: coarse) {
      .btn, .copy, .day, .segments span, .seg, .source-list a, input:not([type=checkbox]):not([type=radio]), select { height: auto; min-height: 40px; }
      input[type=file]::file-selector-button { height: 34px; }
      .icon-button { width: 40px; height: 40px; }
      input, select, textarea { font-size: 16px !important; } /* smaller text makes iOS zoom in on focus */
    }
    @media (prefers-reduced-motion: reduce) { * { transition: none !important; } }
  </style>
</head>
<body>

<aside class="sidebar" id="sidebar">
  <div class="brand"><svg viewBox="0 0 32 32" aria-hidden="true"><rect width="32" height="32" rx="7" fill="#0b6a63"/><g fill="#fff" stroke="#fff" stroke-width="2"><path d="M16 16L7 7M16 16l5-10M16 16l11-2M16 16l7 9M16 16l-6 8"/><rect x="9" y="11" width="14" height="10" rx="2"/><circle cx="7" cy="7" r="1.6"/><circle cx="21" cy="6" r="1"/><circle cx="27" cy="14" r="1"/><circle cx="23" cy="25" r="1.6"/><circle cx="10" cy="24" r="1"/></g><path d="M14 13v6l5-3z" fill="#0b6a63"/></svg>AVAkiOSC</div>
  <nav class="source-list" aria-label="Pages">
    <h2>Show</h2>
    <a href="#kiosk"><svg class="symbol" viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/></svg>Kiosk</a>
    <a href="#apps"><svg class="symbol" viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="4" width="7" height="7" rx="1.5"/><rect x="13" y="4" width="7" height="7" rx="1.5"/><rect x="4" y="13" width="7" height="7" rx="1.5"/><rect x="13" y="13" width="7" height="7" rx="1.5"/></svg>Apps</a>
    <a href="#roomwire"><svg class="symbol" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 21V5l9-2v18M13 6h6v15M2 21h20M9.5 12v1"/></svg>Roomwire</a>
    <a href="#startup"><svg class="symbol" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v9M6.3 7a8 8 0 1 0 11.4 0"/></svg>Startup</a>
    <a href="#schedule"><svg class="symbol" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>Schedule</a>
    <h2>Device</h2>
    <a href="#display"><svg class="symbol" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M5 5l2 2M17 17l2 2M5 19l2-2M17 7l2-2"/></svg>Display and input</a>
    <a href="#network"><svg class="symbol" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c5 5 5 13 0 18M12 3c-5 5-5 13 0 18"/></svg>Network</a>
    <a href="#system"><svg class="symbol" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h9M19 7h1M4 17h1M11 17h9"/><circle cx="16" cy="7" r="3"/><circle cx="8" cy="17" r="3"/></svg>System</a>
    <h2>Control</h2>
    <a href="#commands"><svg class="symbol" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 6l5 6-5 6M12 18h8"/></svg>Commands</a>
  </nav>
  <footer class="sidebar-footer"><span class="dot" id="hdr-dot"></span><span id="hdr-status">connecting…</span></footer>
</aside>
<div class="nav-backdrop" onclick="toggleMenu(false)"></div>

<main>
  <header class="toolbar">
    <button class="icon-button nav-toggle" id="nav-toggle" aria-label="Pages" aria-controls="sidebar" aria-expanded="false" onclick="toggleMenu()"><svg class="symbol" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M4 12h16M4 17h16"/></svg></button>
    <h1 id="view-title"></h1>
    <span class="subtitle" id="hdr-hostname"></span>
  </header>
  <div class="view" id="view">
  <div class="group" id="net-trial" role="status" style="margin-bottom:20px;max-width: 820px" hidden>
    <div class="row"><span><span id="net-trial-title"></span><small id="net-trial-text"></small></span><div class="control" id="net-trial-buttons"><button class="btn" onclick="endTrial('undo')">Undo</button><button class="btn btn-primary" onclick="endTrial('keep')">Keep</button></div></div>
  </div>
  <section data-page="kiosk">
    <div class="group">
      <div class="row"><span>On the screen</span><span class="value" id="status-url">—</span></div>
      <div class="row"><span>Start page</span><span class="value" id="status-home">—</span></div>
      <div class="row"><span>Returns to the start page</span><span class="value" id="status-reset">—</span></div>
      <div class="row"><span>Browser</span><span class="value" id="status-engine">—</span></div>
    </div>
    <h3>Control</h3>
    <div class="group">
      <div class="row"><label for="nav-url">Open a page or stream</label><form class="control" onsubmit="sendNav();return false"><input type="url" id="nav-url" placeholder="https://…" autocomplete="off"><button class="btn btn-primary">Open</button></form></div>
      <div class="actions">
        <button class="btn" onclick="cmd('reload', 'Loading again')">Reload</button>
        <button class="btn" onclick="cmd('start', 'Starting the browser')">Start browser</button>
        <button class="btn" onclick="cmd('restart', 'Restarting the browser')">Restart browser</button>
        <button class="btn" onclick="cmd('stop', 'Closing the browser')">Close browser</button>
        <button class="btn btn-danger end" onclick="clearBrowser()">Clear browser data…</button>
      </div>
    </div>
  </section>

  <section data-page="apps" hidden>
    <div class="group">
      <div class="row"><label for="apps-toggle">Run apps<small id="apps-runtime"></small></label><button class="btn" id="apps-runtime-btn" hidden onclick="installRuntime()">Install Node.js</button><input type="checkbox" role="switch" class="switch" id="apps-toggle" onchange="setAppsEnabled(this.checked)"></div>
    </div>
    <pre class="log-box" id="apps-runtime-log" hidden></pre>
    <div id="apps-body" hidden>
      <h3>Node.js and Node-RED</h3>
    <div class="group">
      <details id="app-add"><summary>Add or replace an app</summary>
        <div class="part">
          <div class="row"><label for="app-file">File<small>Flows (.json), project, Node-RED folder, Roomwire project or BrightSign Pack package (.zip, .tgz), script (.js)</small></label><div class="control"><input type="file" id="app-file" accept=".json,.zip,.tgz,.gz,.tar,.txz,.xz,.tbz2,.bz2,.js,.cjs,.mjs" onchange="clearOther('app-folder')"></div></div>
          <div class="row"><label for="app-folder">or a whole folder</label><div class="control"><input type="file" id="app-folder" webkitdirectory onchange="clearOther('app-file')"></div></div>
          <div class="row"><label for="app-paste">or paste flows<small>Node-RED: Menu → Export → Copy to clipboard</small></label><div class="control"><textarea id="app-paste" spellcheck="false"></textarea></div></div>
          <div class="row"><label for="app-name">Name<small>Optional. An app with the same name is replaced and keeps its port and data</small></label><div class="control"><input type="text" id="app-name" placeholder="from the file" autocomplete="off"></div></div>
          <div class="row"><label for="app-port">Port<small>Optional</small></label><input type="number" class="short" id="app-port" min="1024" max="65535" placeholder="auto"></div>
          <div class="row"><small>Apps can do everything that AVAkiOSC may do on this computer. Only upload what you trust.</small><button class="btn btn-primary" id="app-upload-btn" onclick="uploadApp()">Upload</button></div>
        </div>
      </details>
    </div>
      <h3>Your apps</h3>
      <div class="group" id="apps-rows"></div>
      <p class="note" id="apps-empty" hidden>No apps yet. Add one above.</p>

    </div>
  </section>

  <section data-page="roomwire" hidden>
    <div class="group" id="room-runtime" style="margin-bottom:20px" hidden>
      <div class="row"><span>Node.js<small id="room-runtime-text"></small></span><button class="btn btn-primary" id="room-runtime-btn" onclick="installRuntime()">Install Node.js</button></div>
    </div>
    <div class="group">
      <details id="room-add"><summary>Import a project</summary>
        <div class="part">
          <div class="row"><label for="room-file">Package from Roomwire Studio<small>The .zip for the web server, as it is. It replaces a project with the same name, and the connection to the Core stays</small></label><div class="control"><input type="file" id="room-file" accept=".zip,.tgz,.gz,.tar"></div></div>
          <div class="row"><small>The package contains programs, which can do everything that AVAkiOSC may do on this computer. Only import what you trust.</small><button class="btn btn-primary" id="room-import" onclick="importProject()">Import</button></div>
        </div>
      </details>
    </div>
    <div id="rooms-list"></div>
    <p class="note" id="rooms-empty" hidden>No project yet. Import one above. Its rooms then run on this kiosk, with their own connection to the Q-SYS Core.</p>
  </section>

  <section data-page="startup" hidden>
    <div class="group">
      <div class="row"><span>Load at start</span>
        <div class="segments" role="radiogroup" aria-label="Load at start">
          <label><input type="radio" name="start-mode" value="website" checked onchange="showStartMode()"><span>Website or stream</span></label>
          <label><input type="radio" name="start-mode" value="app" onchange="showStartMode()"><span>App</span></label>
        </div>
      </div>
      <div class="row" id="start-website"><label for="cfg-start-url">Address<small>Of a page, or of an HLS (….m3u8) or WebRTC (…/whep) stream</small></label><div class="control"><input type="url" id="cfg-start-url" placeholder="https://example.com"></div></div>
      <div class="part" id="start-app" hidden>
        <div class="row"><label for="cfg-start-app">App</label><div class="control"><select id="cfg-start-app" onchange="showStartPage()"></select></div></div>
        <div class="row"><label for="cfg-start-page">Page of the app<small id="start-app-hint"></small></label><div class="control"><input type="text" id="cfg-start-page" placeholder="/dashboard" autocomplete="off"></div></div>
      </div>
      <div class="row"><label for="cfg-reset-time">Return to this page after<small>Seconds after the last command, 0 = never</small></label><input type="number" class="short" id="cfg-reset-time" min="0" step="60"></div>
    </div>
    <div class="actions save"><span class="muted">The screen goes dark for a moment</span><button class="btn btn-primary" onclick="saveSettings()">Save and restart the kiosk</button></div>
  </section>

  <section data-page="schedule" hidden>
    <h3>Load the page again at a set time</h3>
    <div class="group" id="sched-list"></div>
    <div class="actions" style="margin-top:8px"><button class="btn" onclick="addSchedule()">Add a time</button></div>
    <h3>Clock</h3>
    <div class="group">
      <div class="row"><label for="cfg-ntp">Time server (NTP)<small><span id="clock-state">Empty = the servers of the installation</span></small></label><div class="control"><input type="text" id="cfg-ntp" placeholder="pool.ntp.org" autocomplete="off"><button class="btn" onclick="syncNtpNow()">Sync now</button></div></div>
    </div>
    <div class="actions save"><button class="btn btn-primary" onclick="saveSchedulerNtp()">Save</button></div>
  </section>

  <section data-page="display" hidden>
    <div class="group">
      <div class="row"><label for="cfg-rotation">Rotation</label><div class="control"><select id="cfg-rotation">
        <option value="normal">Normal (0°)</option>
        <option value="left">Left (90° counterclockwise)</option>
        <option value="right">Right (90° clockwise)</option>
        <option value="inverted">Upside down (180°)</option>
      </select><button class="btn" onclick="applyRotation()">Apply</button></div></div>
      <div class="row"><label for="tog-hide-cursor">Hide the mouse pointer<small>On the screen of the kiosk</small></label><input type="checkbox" role="switch" class="switch" id="tog-hide-cursor" onchange="setInput('hide_cursor', this.checked)"></div>
      <div class="row"><label for="tog-disable-touch">Block touch<small>The page does not react to the touchscreen</small></label><input type="checkbox" role="switch" class="switch" id="tog-disable-touch" onchange="setInput('disable_touch', this.checked)"></div>
      <div class="row"><label for="tog-disable-keyboard">Block the keyboard<small>The page does not react to keys</small></label><input type="checkbox" role="switch" class="switch" id="tog-disable-keyboard" onchange="setInput('disable_keyboard', this.checked)"></div>
      <div class="row"><label for="tog-test-mode">Test picture<small>Shows the name and IP addresses instead of the page</small></label><input type="checkbox" role="switch" class="switch" id="tog-test-mode" onchange="setSwitch('test_mode', 'Test picture', this.checked)"></div>
      <div class="row"><label for="tog-keyboard">On-screen keyboard<small><span id="kbd-label">Appears when somebody taps a text field</span></small></label><input type="checkbox" role="switch" class="switch" id="tog-keyboard" onchange="setKeyboard(this.checked)"></div>
    </div>
    <h3>Screensaver</h3>
    <div class="group">
      <div class="row"><label for="cfg-screensaver-enabled">Show a clock when nobody uses the kiosk</label><input type="checkbox" role="switch" class="switch" id="cfg-screensaver-enabled"></div>
      <div class="row"><label for="cfg-screensaver-timeout">After<small>Seconds, at least 10</small></label><input type="number" class="short" id="cfg-screensaver-timeout" min="10" step="10"></div>
      <div class="row"><label for="cfg-screensaver-interval">Next background after<small>Seconds, when there are several</small></label><input type="number" class="short" id="cfg-screensaver-interval" min="5" step="5"></div>
    </div>
    <div class="actions save"><span class="muted">The screen goes dark for a moment</span><button class="btn btn-primary" onclick="saveScreensaver()">Save and restart the kiosk</button></div>
    <h3>Pictures of the screensaver</h3>
    <div class="group">
      <div class="row"><span>Logo<small id="saver-logo-text"></small></span><div class="control">
        <img id="saver-logo" alt="Logo of the screensaver" style="max-width:120px;max-height:36px;background:#000;border-radius:4px" hidden>
        <button class="btn" onclick="$('saver-logo-file').click()">Upload…</button>
        <button class="btn" id="saver-logo-standard" onclick="saverCall('POST', 'logo/standard', 'The usual logo is back')">Standard</button>
        <button class="btn" id="saver-logo-none" onclick="saverCall('POST', 'logo/none', 'No logo')">None</button>
      </div></div>
      <div class="row"><span>Backgrounds<small>Fill the whole screen behind the clock. Several take turns</small></span><div class="control"><button class="btn" id="saver-add" onclick="$('saver-files').click()">Add pictures…</button></div></div>
      <div class="row" id="saver-backgrounds" style="flex-wrap:wrap;justify-content:flex-start;gap:12px" hidden></div>
    </div>
    <p class="note">Pictures are used at once, without a restart. This browser makes large ones smaller before it sends them.</p>
    <input type="file" id="saver-logo-file" accept="image/*" aria-label="Logo of the screensaver" onchange="uploadLogo(this)" hidden>
    <input type="file" id="saver-files" accept="image/*" aria-label="Backgrounds of the screensaver" onchange="uploadBackgrounds(this)" multiple hidden>
  </section>

  <section data-page="network" hidden>
    <div class="group">
      <div class="row"><span>Name</span><span class="value mono" id="mdns-hostname">—</span><button class="btn" data-from="mdns-hostname" aria-label="Copy the name">Copy</button></div>
      <div class="row"><span>IP addresses</span><span class="value mono" id="ip-list">—</span><button class="btn" data-from="ip-list" aria-label="Copy the IP addresses">Copy</button></div>
      <div class="row"><span>OSC (UDP)</span><span class="value mono" id="addr-osc">—</span><button class="btn" data-from="addr-osc" aria-label="Copy the OSC address">Copy</button></div>
      <div class="row"><span>Text commands (UDP)</span><span class="value mono" id="addr-udp">—</span><button class="btn" data-from="addr-udp" aria-label="Copy the UDP address">Copy</button></div>
      <div class="row"><span>This web admin</span><span class="value mono" id="addr-web">—</span><button class="btn" data-from="addr-web" aria-label="Copy the address of the web admin">Copy</button></div>
    </div>
    <h3>IP settings</h3>
    <p class="note" id="net-unsupported" style="display:none;padding-top:0"></p>
    <div id="net-ui">
      <div class="group">
        <div class="row"><label for="net-iface">Interface</label><div class="control"><select id="net-iface" onchange="showNetInterface(parseInt(this.value))"></select></div></div>
        <div class="row"><span>Address</span><div class="segments" role="group" aria-label="Address"><button class="seg" id="net-mode-dhcp" onclick="setNetMode('auto')">Automatic (DHCP)</button><button class="seg" id="net-mode-static" onclick="setNetMode('manual')">Manual</button></div></div>
        <div class="part" id="net-static-fields">
          <div class="row"><label for="net-address">IP address / prefix</label><div class="control"><input type="text" id="net-address" placeholder="192.168.1.100" autocomplete="off"><span>/</span><input type="number" class="short" id="net-prefix" min="1" max="32" value="24" aria-label="Prefix" style="width:70px"></div></div>
          <div class="row"><label for="net-gateway">Gateway</label><div class="control"><input type="text" id="net-gateway" placeholder="192.168.1.1" autocomplete="off"></div></div>
          <div class="row"><label for="net-dns">DNS</label><div class="control"><input type="text" id="net-dns" placeholder="8.8.8.8" autocomplete="off"></div></div>
        </div>
      </div>
      <p class="note">New settings are tried for 3 minutes first. The old ones come back if you do not press Keep, or if the device restarts. For that, this browser has to reach the new address.</p>
      <div class="actions save"><button class="btn btn-primary" id="net-apply" onclick="saveNetwork()">Try</button></div>
    </div>
  </section>

  <section data-page="system" hidden>
    <div class="group">
      <div class="row"><label for="cfg-mdns-name">Device name<small id="mdns-state">Shown to OSC apps that search the network (mDNS)</small></label><form class="control" onsubmit="saveName();return false"><input type="text" id="cfg-mdns-name" autocomplete="off"><button class="btn">Save</button></form></div>
    </div>
    <h3>Keep the kiosk running</h3>
    <div class="group">
      <div class="row"><label for="tog-watchdog">Watchdog<small id="watchdog-text">Starts AVAkiOSC or the browser again when it hangs</small></label><input type="checkbox" role="switch" class="switch" id="tog-watchdog" onchange="setWatchdog(this.checked)"></div>
      <div class="row"><label for="tog-always-on-top">Always on top<small id="on-top-text">Brings the page back in front if another window opens</small></label><input type="checkbox" role="switch" class="switch" id="tog-always-on-top" onchange="setSwitch('always_on_top', 'Always on top', this.checked)"></div>
    </div>
    <div id="video-group" hidden>
      <h3>Videos and streams</h3>
      <div class="group">
        <div class="row"><label for="tog-hardware-video">Decode in the hardware<small id="hardware-video-text"></small></label><input type="checkbox" role="switch" class="switch" id="tog-hardware-video" onchange="setSwitch('hardware_video', 'Decode in the hardware', this.checked)"></div>
      </div>
    </div>
    <h3>AVAkiOSC</h3>
    <div class="group"><div class="actions">
      <button class="btn" onclick="confirmRestart()">Restart…</button>
    </div></div>
  </section>

  <section data-page="commands" hidden>
    <p class="muted" style="margin:0 16px 12px">Everything that a control system can send to this device. Click a command to copy it.</p>
    <div class="group">
      <div class="row"><span>Protocol</span>
        <div class="segments" role="radiogroup" aria-label="Protocol">
          <label><input type="radio" name="protocol" value="osc" checked onchange="renderCommands()"><span>OSC</span></label>
          <label><input type="radio" name="protocol" value="udp" onchange="renderCommands()"><span>UDP text</span></label>
          <label><input type="radio" name="protocol" value="http" onchange="renderCommands()"><span>HTTP</span></label>
        </div>
      </div>
      <div class="row"><label for="target-host">Send to</label><div class="control"><select id="target-host" onchange="renderCommands()"></select><button class="btn" onclick="this.dataset.copy = $('target-host').value">Copy</button></div></div>
      <div class="row"><span>Port</span><span class="value mono" id="target-port">—</span><button class="btn" data-from="target-port" aria-label="Copy the port">Copy</button></div>
      <div class="row" id="target-url-row" hidden><span>URL</span><span class="value mono" id="target-url"></span><button class="btn" data-from="target-url" aria-label="Copy the URL">Copy</button></div>
    </div>
    <p class="note" id="target-note"></p>
    <h3>Your values, used in the commands below</h3>
    <div class="group">
      <div class="row"><label for="sample-url">Page</label><div class="control"><input type="url" id="sample-url" placeholder="https://example.com" autocomplete="off" oninput="renderCommands()"></div></div>
      <div class="row"><label for="sample-app">App</label><div class="control"><input type="text" id="sample-app" list="app-names" placeholder="my-app" autocomplete="off" oninput="renderCommands()"><datalist id="app-names"></datalist></div></div>
      <div class="row"><label for="sample-seconds">Seconds</label><div class="control"><input type="number" class="short" id="sample-seconds" min="0" value="300" oninput="renderCommands()"></div></div>
    </div>
    <div id="commands-list"></div>
    <div class="actions save"><button class="btn" id="commands-all">Copy all as a list</button></div>
  </section>
  </div>
</main>

<div id="toast" role="status"></div>

<script>
  async function apiFetch(method, pathname, body) {
    const opts = { method, headers: {} }
    if (body !== undefined) {
      opts.body = JSON.stringify(body)
      opts.headers['Content-Type'] = 'application/json'
    }
    const r = await fetch(pathname, opts)
    const data = await r.json()
    if (!r.ok || data.error) throw new Error(data.error || `HTTP ${r.status}`)
    return data
  }

  function $(id) { return document.getElementById(id) }

  // ── The same in both web admins (a test compares them) ─────────────────
  /** Shows the page of the menu that the address names, such as #apps. */
  function showSection () {
    const sections = [...document.querySelectorAll('.view > section')]
    const current = sections.find(s => '#' + s.dataset.page === location.hash) || sections[0]
    for (const s of sections) s.hidden = s !== current
    for (const a of document.querySelectorAll('.source-list a')) {
      const isCurrent = a.hash === '#' + current.dataset.page
      if (isCurrent) {
        a.setAttribute('aria-current', 'page')
        $('view-title').textContent = a.textContent
        document.title = a.textContent + ' – AVAkiOSC'
      } else a.removeAttribute('aria-current')
    }
    toggleMenu(false)
    $('view').scrollTop = 0
    for (const box of current.querySelectorAll('.log-box')) box.scrollTop = box.scrollHeight // is forgotten while hidden
  }

  /** The menu of narrow windows */
  function toggleMenu (isOpen = !document.body.classList.contains('nav-open')) {
    const wasOpen = document.body.classList.contains('nav-open')
    document.body.classList.toggle('nav-open', isOpen)
    $('nav-toggle').setAttribute('aria-expanded', isOpen)
    if (isOpen) document.querySelector('.source-list [aria-current]').focus()
    else if (wasOpen) $('nav-toggle').focus()
  }
  addEventListener('keydown', (e) => { if (e.key === 'Escape') toggleMenu(false) })
  addEventListener('hashchange', showSection)

  let toastTimer = null
  function toast (message, isError) {
    const el = $('toast')
    el.textContent = message
    el.className = 'show' + (isError ? ' error' : '')
    clearTimeout(toastTimer)
    toastTimer = setTimeout(() => { el.className = '' }, isError ? 7000 : 2500)
  }
  const fail = (message) => toast(message, true)

  // Buttons with data-copy copy that text, those with data-from the text of another element
  document.addEventListener('click', async (e) => {
    const button = e.target.closest('[data-copy], [data-from]')
    if (!button) return
    const text = button.dataset.copy || $(button.dataset.from).textContent
    if (await copyText(text, button)) toast(text.length > 80 ? 'Copied' : 'Copied: ' + text)
    else fail('The browser does not allow copying. Select the text instead')
  })

  async function copyText (text, button) {
    try {
      await navigator.clipboard.writeText(text)
      return true
    } catch { /* browsers only allow this with https or on the device itself */ }
    const field = document.createElement('textarea')
    field.value = text
    field.style.cssText = 'position:fixed;top:0;opacity:0'
    document.body.append(field)
    field.select()
    const isCopied = document.execCommand('copy')
    field.remove()
    button.focus()
    return isCopied
  }

  // ── Commands for a control system ──────────────────────────────────────
  const COPY_SYMBOL = '<svg class="symbol" viewBox="0 0 24 24" aria-label="Copy"><rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/></svg>'
  let device = null // the last answer of /api/status

  const getProtocol = () => document.querySelector('[name=protocol]:checked').value

  /** What a command needs, as the control system has to send it: { label, text } */
  function commandLines ({ cmd, param, values }, protocol) {
    const samples = { url: $('sample-url').value.trim() || 'https://example.com', name: $('sample-app').value.trim() || 'my-app', seconds: Number($('sample-seconds').value) || 0 }
    const sent = !param ? [undefined] : values || [samples[param]]
    if (protocol === 'udp') return sent.map(value => ({ text: value === undefined ? cmd : `${cmd} ${value}` }))
    if (protocol === 'http') return sent.map(value => ({ text: JSON.stringify({ cmd, params: value === undefined ? undefined : { [param]: value } }) }))
    if (!param) return [{ label: 'address', text: '/' + cmd }]
    return [{ label: 'address', text: '/' + cmd }, ...sent.map(value => ({
      label: values ? `integer: ${value ? 'on' : 'off'}` : param === 'seconds' ? 'integer' : 'string', text: String(value)
    }))]
  }

  function renderCommands () {
    if (!device) return
    const protocol = getProtocol()
    const hosts = [...new Set([...(device.ip_addresses || []), device.hostname + '.local', device.hostname])]
    const hostHtml = hosts.map(h => `<option>${esc(h)}</option>`).join('')
    const select = $('target-host')
    if (select.dataset.html !== hostHtml) {
      const chosen = select.value || location.hostname
      select.innerHTML = select.dataset.html = hostHtml
      if (hosts.includes(chosen)) select.value = chosen
    }
    const isHttp = protocol === 'http'
    $('target-port').textContent = isHttp ? device.web_port : protocol === 'osc' ? device.osc_port : device.udp_text_port
    $('target-url-row').hidden = !isHttp
    $('target-url').textContent = `http://${select.value}:${device.web_port}/api/command`
    $('target-note').textContent = isHttp ? 'Send each command as the body of a POST request, with Basic authentication: the user and password of this web admin.'
      : protocol === 'osc' ? 'Send OSC over UDP. Enter the address and the value separately. OSC has no password.'
        : device.needs_signature ? 'Send plain text over UDP. This device needs a signature (HMAC-SHA256, hex) after every command, because hmac_secret is set.'
          : 'Send plain text over UDP, one command in each packet.'
    const list = COMMANDS.filter(c => !isHttp || !c.isNotHttp)
    const html = [...new Set(list.map(c => c.group))].map(group => `<h3>${group}</h3><div class="group">${list.filter(c => c.group === group).map(c =>
      `<div class="command"><strong>${c.title}</strong><small class="muted"> ${c.text}</small><div class="lines">${commandLines(c, protocol).map(({ label, text }) =>
        `<button class="copy" data-copy="${esc(text)}" title="Copy"><code>${esc(text)}</code>${label ? `<span>${label}</span>` : ''}${COPY_SYMBOL}</button>`).join('')}</div></div>`).join('')}</div>`).join('')
    const box = $('commands-list')
    if (box.dataset.html !== html) box.innerHTML = box.dataset.html = html
    $('commands-all').dataset.copy = [`${$('target-host').value} ${protocol.toUpperCase()} port ${$('target-port').textContent}`,
      ...list.map(c => `${c.title}: ${commandLines(c, protocol).map(l => l.text).join(protocol === 'osc' ? ' ' : ' | ')}`)].join(String.fromCharCode(10))
  }
  // ── End of the same part ───────────────────────────────────────────────

  const COMMANDS = [
    { group: 'Pages', cmd: 'goto', param: 'url', title: 'Show a page or stream', text: 'A stream is HLS (….m3u8) or WebRTC (…/whep). Stays until the next command or the return to the start page.' },
    { group: 'Pages', cmd: 'app', param: 'name', title: 'Show an app', text: 'One of the uploaded apps, by its name.' },
    { group: 'Pages', cmd: 'home', title: 'Start page', text: 'What loads at the start.' },
    { group: 'Pages', cmd: 'reload', title: 'Reload', text: 'Loads the page again.' },
    { group: 'Browser', cmd: 'start', title: 'Start the browser', text: 'Shows the start page. OSC and UDP can add another address.' },
    { group: 'Browser', cmd: 'restart', title: 'Restart the browser', text: 'Closes it and shows the start page. OSC and UDP can add another address.' },
    { group: 'Browser', cmd: 'stop', title: 'Close the browser', text: 'The screen stays dark until the browser is started.' },
    { group: 'Browser', cmd: 'clear', title: 'Clear browser data', text: 'Deletes the cache and cookies.' },
    { group: 'Settings', cmd: 'test_mode', param: 'value', values: [1, 0], title: 'Test picture', text: '1 = shows the name and IP addresses, 0 = off.' },
    { group: 'Settings', cmd: 'set_reset_time', param: 'seconds', title: 'Return to the start page', text: 'After this many seconds, 0 = never.' },
    { group: 'Settings', cmd: 'hide_cursor', param: 'value', values: [1, 0], title: 'Hide the mouse pointer', text: '1 = hidden, 0 = visible.' },
    { group: 'Settings', cmd: 'disable_touch', param: 'value', values: [1, 0], title: 'Block touch', text: '1 = blocked, 0 = allowed.' },
    { group: 'Settings', cmd: 'disable_keyboard', param: 'value', values: [1, 0], title: 'Block the keyboard', text: '1 = blocked, 0 = allowed.' },
    { group: 'Settings', cmd: 'always_on_top', param: 'value', values: [1, 0], title: 'Always on top', text: '1 = in front of all other windows, 0 = off.' },
    { group: 'Settings', cmd: 'hardware_video', param: 'value', values: [1, 0], title: 'Decode videos in the hardware', text: '1 = with the video decoder of the device, 0 = off. Only for the ASUS Tinker Board.' },
    { group: 'Maintenance', cmd: 'restart_app', title: 'Restart AVAkiOSC', text: 'Closes it and starts it again.' },
    { group: 'Maintenance', cmd: 'sync_ntp', title: 'Set the clock', text: 'Asks the time server now.' }
  ]

  async function refresh() {
    try {
      const s = device = await apiFetch('GET', '/api/status')
      const name = s.hostname + (s.mdns ? '.local' : '') // only mDNS knows .local
      $('hdr-hostname').textContent = name
      $('hdr-status').textContent = s.active ? 'Running' : 'Browser is closed'
      $('hdr-dot').className = 'dot' + (s.active ? ' active' : '')

      $('addr-osc').textContent = `${name}:${s.osc_port}`
      $('addr-udp').textContent = `${name}:${s.udp_text_port}`
      $('addr-web').textContent = `http://${name}:${s.web_port}`
      $('ip-list').textContent = (s.ip_addresses && s.ip_addresses.length) ? s.ip_addresses.join(', ') : '—'

      $('mdns-hostname').textContent = name
      $('status-url').textContent = s.url || '—'
      $('status-home').textContent = s.home || '—'
      $('tog-test-mode').checked = !!s.test_mode
      $('tog-watchdog').checked = !!s.watchdog
      $('watchdog-text').textContent = 'Starts AVAkiOSC or the browser again when it hangs. After a crash they always start again' + (s.restarts ? `. Restarts so far: ${s.restarts}` : '')
      $('tog-always-on-top').checked = !!s.always_on_top || !s.can_be_on_top
      $('tog-always-on-top').disabled = !s.can_be_on_top
      if (!s.can_be_on_top) $('on-top-text').textContent = 'There are no other windows on this device'
      $('video-group').hidden = !s.has_video_decoder
      $('tog-hardware-video').checked = !!s.hardware_video
      $('hardware-video-text').textContent = 'Smooth H.264 up to 1080p60, with less load. The page is loaded again' +
        (!s.hardware_video || !s.active || s.hardware_video_active ? ''
          : s.has_video_helper ? '. Not in use now, because the browser crashed with it. Off and on tries it again'
            : '. Not in use now, because a file is missing: run setup-avakiosc.sh --update once more')
      $('mdns-state').textContent = s.mdns ? 'Shown to OSC apps that search the network (mDNS)' : 'The network does not see it: avahi-daemon is not installed or not running'
      $('clock-state').textContent = 'Empty = the servers of the installation' + (s.clock_synchronized == null ? '' : s.clock_synchronized ? '. The clock is right' : '. The clock is not set yet')
      $('status-reset').textContent = s.reset_time > 0 ? `after ${s.reset_time} seconds` : 'never'
      const engine = s.browser_engine === 'wpe' ? 'WPE WebKit (DRM/KMS)' : 'Chromium'
      $('status-engine').textContent = s.browser_profile ? `${engine} · ${s.browser_profile}` : engine
      renderCommands()
    } catch (e) {
      $('hdr-status').textContent = 'offline'
      $('hdr-dot').className = 'dot'
    }
  }

  async function loadSettings() {
    try {
      const c = await apiFetch('GET', '/api/status')
      loadStart(c)
      $('cfg-reset-time').value = c.reset_time != null ? c.reset_time : 3600
      $('cfg-rotation').value   = c.screen_rotation || 'normal'
      $('tog-hide-cursor').checked      = !!c.hide_cursor
      $('tog-hide-cursor').disabled     = c.browser_engine === 'wpe'
      $('tog-disable-touch').checked    = !!c.disable_touch
      $('tog-disable-keyboard').checked = !!c.disable_keyboard
      $('cfg-ntp').value = c.ntp_server || ''
      $('cfg-mdns-name').value = c.mdns_name || ''
      renderSchedules(c.reload_schedules || [])
      $('cfg-screensaver-enabled').checked = c.screensaver_enabled !== false
      $('cfg-screensaver-timeout').value = c.screensaver_timeout != null ? c.screensaver_timeout : 120
      $('cfg-screensaver-interval').value = c.screensaver_interval || 60
    } catch (e) { /* ignore */ }
  }

  // ── What loads at the start ────────────────────────────────────────────
  let startApp = ''      // the saved choice, which may be an app that was deleted
  let startPageOf = null // the app that the page field belongs to

  const getStartMode = () => document.querySelector('[name=start-mode]:checked').value

  function loadStart (c) {
    startApp = c.start_app || ''
    startPageOf = null
    $('cfg-start-url').value = c.start_url || ''
    document.querySelector(`[name=start-mode][value=${c.start_mode === 'app' ? 'app' : 'website'}]`).checked = true
    $('cfg-start-app').innerHTML = ''
    showStartMode()
  }

  function showStartMode () {
    $('start-website').hidden = getStartMode() === 'app'
    $('start-app').hidden = getStartMode() !== 'app'
    renderStartApps()
  }

  /** Runs whenever the list of apps was loaded, and keeps what is chosen. */
  function renderStartApps () {
    if (!appsState) return
    const select = $('cfg-start-app')
    const chosen = select.value || startApp
    const names = appsState.apps.map(a => a.name)
    const isThere = (n) => appsState.apps.find(a => a.name === n)
    if (chosen && !names.includes(chosen)) names.unshift(chosen)
    const html = names.map(n => `<option value="${esc(n)}">${esc(n)}${!isThere(n) ? ' (deleted)' : isThere(n).roomwire ? ' (Roomwire)' : ''}</option>`).join('')
    if (select.dataset.html !== html || !select.options.length) {
      select.innerHTML = select.dataset.html = html
      if (chosen) select.value = chosen
    }
    $('start-app-hint').textContent = (isThere(select.value) || {}).roomwire ? 'A room, such as /office. / shows the list of rooms.' : !appsState.enabled ? 'Apps are switched off. Switch them on under Apps.'
      : !names.length ? 'Add an app under Apps first.'
        : 'The page is found automatically if the app has a dashboard. Otherwise enter it, such as /hello.'
    showStartPage()
  }

  function showStartPage () {
    const name = $('cfg-start-app').value
    const app = appsState.apps.find(a => a.name === name)
    const field = $('cfg-start-page')
    const isEdited = name === startPageOf && field.value !== field.dataset.old
    if (isEdited) return
    if (!app) {
      // Deleted, or there is none yet: nothing to save, so that the other settings can be saved
      startPageOf = null
      field.value = field.dataset.old = ''
      return
    }
    startPageOf = name
    field.value = field.dataset.old = pageOf(app)
  }

  /** The page as somebody would enter it: without the address if it is a page of the app itself. */
  const pageOf = (app) => (app.url || '').replace(/^http:\\/\\/localhost:\\d+/, '')

  /** What the form says about the start */
  function readStart () {
    const start = { start_mode: getStartMode(), start_url: $('cfg-start-url').value.trim() }
    if (start.start_mode === 'website') return start
    start.start_app = $('cfg-start-app').value
    if (!start.start_app) throw new Error('Choose an app')
    const field = $('cfg-start-page')
    if (field.value.trim() !== field.dataset.old) start.start_page = field.value.trim()
    return start
  }

  async function sendNav() {
    const url = $('nav-url').value.trim()
    if (!url) return
    try {
      await apiFetch('POST', '/api/command', { cmd: 'goto', params: { url } })
    } catch (e) { return fail(e.message) }
    toast('Loading ' + url)
    $('nav-url').value = ''
    setTimeout(refresh, 600)
  }

  async function cmd(name, done) {
    try {
      await apiFetch('POST', '/api/command', { cmd: name })
    } catch (e) { return fail(e.message) }
    toast(done)
    setTimeout(refresh, 600)
  }

  async function clearBrowser() {
    if (confirm('Delete the cache and cookies of all pages on the kiosk?')) await cmd('clear', 'Browser data cleared')
  }

  async function saveSettings() {
    try {
      await saveAndRestart({ ...readStart(), reset_time: parseInt($('cfg-reset-time').value, 10) || 0 })
    } catch (e) { fail('Save failed: ' + e.message) }
  }

  async function saveScreensaver() {
    try {
      await saveAndRestart({ screensaver_enabled: $('cfg-screensaver-enabled').checked, screensaver_timeout: parseInt($('cfg-screensaver-timeout').value, 10) || 120, screensaver_interval: parseInt($('cfg-screensaver-interval').value, 10) || 60 })
    } catch (e) { fail('Save failed: ' + e.message) }
  }

  // ── Pictures of the screensaver ────────────────────────────────────────
  async function loadScreensaver () {
    try {
      const { logo, backgrounds } = await apiFetch('GET', '/api/screensaver')
      $('saver-logo').hidden = logo !== 'own'
      if (logo === 'own') $('saver-logo').src = '/api/screensaver/logo?' + Date.now()
      $('saver-logo-text').textContent = { own: 'Your own', standard: 'The usual one', none: 'None, only the clock' }[logo]
      $('saver-logo-standard').disabled = logo === 'standard'
      $('saver-logo-none').disabled = logo === 'none'
      $('saver-backgrounds').hidden = !backgrounds.length
      $('saver-backgrounds').innerHTML = backgrounds.map((name, idx) => `<div style="position:relative;flex:none">
        <img src="/api/screensaver/backgrounds/${name}" alt="Background ${idx + 1}" loading="lazy" style="display:block;width:160px;height:100px;object-fit:cover;border-radius:6px">
        <button class="btn" style="position:absolute;top:6px;right:6px" aria-label="Delete background ${idx + 1}" onclick="deleteBackground('${name}')">Delete</button>
      </div>`).join('')
    } catch (e) { fail(e.message) }
  }

  async function saverCall (method, path, message) {
    try {
      await apiFetch(method, '/api/screensaver/' + path)
      toast(message)
    } catch (e) { fail(e.message) }
    loadScreensaver()
  }

  function deleteBackground (name) {
    if (confirm('Delete this background?')) saverCall('DELETE', 'backgrounds/' + name, 'Deleted')
  }

  /** Any picture that this browser can read, as one that the kiosk can. Drawings (SVG) become as large as allowed. */
  async function toPicture (file, maxWidth, maxHeight, type) {
    const url = URL.createObjectURL(file)
    try {
      const img = new Image()
      img.src = url
      await img.decode().catch(() => { throw new Error(`${file.name}: this browser cannot read the picture`) })
      const fit = Math.min(maxWidth / img.naturalWidth, maxHeight / img.naturalHeight)
      const scale = file.type === 'image/svg+xml' ? fit : Math.min(fit, 1)
      const canvas = document.createElement('canvas')
      canvas.width = Math.max(Math.round(img.naturalWidth * scale), 1)
      canvas.height = Math.max(Math.round(img.naturalHeight * scale), 1)
      canvas.getContext('2d').drawImage(img, 0, 0, canvas.width, canvas.height)
      return await new Promise(resolve => canvas.toBlob(resolve, type, 0.88))
    } finally { URL.revokeObjectURL(url) }
  }

  async function sendPicture (path, picture) {
    const r = await fetch('/api/screensaver/' + path, { method: 'POST', body: picture })
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || `HTTP ${r.status}`)
  }

  async function uploadLogo (input) {
    try {
      await sendPicture('logo', await toPicture(input.files[0], 1200, 600, 'image/png'))
      toast('Logo saved')
    } catch (e) { fail(e.message) }
    input.value = ''
    loadScreensaver()
  }

  async function uploadBackgrounds (input) {
    const files = [...input.files]
    const problems = []
    $('saver-add').disabled = true
    for (const [idx, file] of files.entries()) {
      $('saver-add').textContent = `Sending ${idx + 1} of ${files.length}…`
      try { await sendPicture('backgrounds', await toPicture(file, 3840, 3840, 'image/jpeg')) } catch (e) { problems.push(e.message) }
    }
    $('saver-add').disabled = false
    $('saver-add').textContent = 'Add pictures…'
    input.value = ''
    if (problems.length) fail(problems.join('. '))
    else toast(files.length === 1 ? 'Background added' : `${files.length} backgrounds added`)
    loadScreensaver()
  }

  async function saveAndRestart(settings) {
    await apiFetch('POST', '/api/config', settings)
    toast('Saved, the kiosk restarts…')
    setTimeout(() => { refresh(); loadSettings(); loadApps() }, 1500)
  }

  async function applyRotation() {
    const rotation = $('cfg-rotation').value
    try {
      const r = await apiFetch('POST', '/api/screen', { rotation })
      toast(r.warning || 'Rotation applied')
    } catch (e) {
      fail(e.message)
    }
  }

  async function setInput(name, value) {
    try {
      await apiFetch('POST', '/api/input', { [name]: value })
      toast('Saved')
    } catch (e) {
      fail(e.message)
    }
    loadSettings()
  }

  async function setSwitch(name, label, value) {
    try {
      await apiFetch('POST', '/api/command', { cmd: name, params: { value: value ? 1 : 0 } })
      toast(label + (value ? ': on' : ': off'))
    } catch (e) { fail(e.message) }
    setTimeout(refresh, 1000)
  }

  async function setWatchdog(value) {
    try {
      await apiFetch('POST', '/api/config', { watchdog: value })
      toast(value ? 'Watchdog: on' : 'Watchdog: off')
    } catch (e) { fail(e.message) }
    refresh()
  }

  async function saveName() {
    try {
      await apiFetch('POST', '/api/config', { mdns_name: $('cfg-mdns-name').value.trim() })
      toast('Name saved')
    } catch (e) { fail('Save failed: ' + e.message) }
    loadSettings()
  }

  async function confirmRestart() {
    if (confirm('Restart AVAkiOSC now? The screen is dark for a few seconds.')) await cmd('restart_app', 'Restarting…')
  }

  // ── Reload Scheduler + NTP ─────────────────────────────────────────────
  const DAY_NAMES = ['Sun','Mon','Tue','Wed','Thu','Fri','Sat']
  let schedules = []

  function renderSchedules (list) {
    schedules = list.map(e => ({ ...e }))  // deep copy
    const container = $('sched-list')
    if (!schedules.length) {
      container.innerHTML = '<div class="row muted">No times yet</div>'
      return
    }
    container.innerHTML = schedules.map((entry, idx) => `
      <div class="row" id="sched-${idx}" style="flex-wrap:wrap">
        <div class="actions">
          <input type="time" aria-label="Time" value="${esc(entry.time || '08:00')}" onchange="updateSchedField(${idx},'time',this.value)">
          <select aria-label="How often" style="width:auto" onchange="updateSchedField(${idx},'type',this.value)">
            <option value="daily" ${entry.type === 'daily' ? 'selected' : ''}>Every day</option>
            <option value="weekly" ${entry.type === 'weekly' ? 'selected' : ''}>On these days</option>
          </select>
          <div class="days" id="sched-days-${idx}" style="${entry.type === 'weekly' ? '' : 'display:none'}">${dayButtons(idx)}</div>
        </div>
        <input type="checkbox" role="switch" class="switch" aria-label="Use this time" ${entry.enabled ? 'checked' : ''} onchange="toggleSchedEnabled(${idx},this.checked)">
        <button class="btn btn-danger" onclick="deleteSchedule(${idx})">Remove</button>
      </div>`).join('')
  }

  const dayButtons = (idx) => DAY_NAMES.map((name, day) =>
    `<button class="day" aria-pressed="${(schedules[idx].days || []).includes(day)}" onclick="toggleDay(${idx},${day})">${name}</button>`).join('')

  function addSchedule () {
    schedules.push({ enabled: true, time: '08:00', type: 'daily', days: [1,2,3,4,5] })
    renderSchedules(schedules)
  }

  function deleteSchedule (idx) {
    schedules.splice(idx, 1)
    renderSchedules(schedules)
  }

  function toggleSchedEnabled (idx, val) {
    schedules[idx].enabled = val
  }

  function updateSchedField (idx, key, val) {
    schedules[idx][key] = val
    if (key === 'type') {
      const daysRow = $(`sched-days-${idx}`)
      if (daysRow) daysRow.style.display = val === 'weekly' ? '' : 'none'
    }
  }

  function toggleDay (idx, day) {
    const days = schedules[idx].days || []
    const pos = days.indexOf(day)
    if (pos >= 0) days.splice(pos, 1); else days.push(day)
    schedules[idx].days = days
    const box = $(`sched-days-${idx}`)
    box.innerHTML = dayButtons(idx)
    box.children[day].focus()
  }

  async function saveSchedulerNtp () {
    try {
      await apiFetch('POST', '/api/config', {
        ntp_server:       $('cfg-ntp').value.trim(),
        reload_schedules: schedules
      })
      toast('Saved')
    } catch (e) {
      fail('Save failed: ' + e.message)
    }
  }

  async function syncNtpNow () {
    try {
      await apiFetch('POST', '/api/command', { cmd: 'sync_ntp' })
      toast('Setting the clock…')
    } catch (e) {
      fail('Sync failed: ' + e.message)
    }
  }

  async function loadKeyboard() {
    try {
      const k = await apiFetch('GET', '/api/keyboard')
      $('tog-keyboard').checked = k.enabled
      $('tog-keyboard').disabled = k.available === false
      if (k.available === false) $('kbd-label').textContent = 'Not installed, because no touchscreen was connected'
    } catch (e) { /* ignore */ }
  }

  async function setKeyboard(enabled) {
    try {
      await apiFetch('POST', '/api/keyboard', { enabled })
      toast(enabled ? 'On-screen keyboard: on' : 'On-screen keyboard: off')
    } catch (e) {
      fail(e.message)
    }
    loadKeyboard()
  }

  function esc(v) {
    return String(v == null ? '' : v).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))
  }

  let appsState = null
  let appsShown = false
  let openPanel = null   // { name, kind: 'log' | 'data' }

  function appStatePill(a) {
    if (a.status === 'installing') return '<span class="pill warn">installing…</span>'
    if (a.status === 'failed') return '<span class="pill bad">install failed</span>'
    if (a.state === 'active') return '<span class="pill ok">running</span>'
    if (a.state === 'auto-restart') return '<span class="pill bad">exited, restarting…</span>'
    if (a.state === 'activating' || a.state === 'reloading') return '<span class="pill warn">starting…</span>'
    if (a.state === 'failed') return '<span class="pill bad">crashed</span>'
    if (a.state === 'unknown') return '<span class="pill">unknown</span>'
    return '<span class="pill">stopped</span>'
  }

  function renderAppsPages() {
    const d = appsState
    if (!d) return
    const rt = d.runtime
    $('apps-runtime').textContent = rt.installing ? 'Installing Node.js…'
      : rt.installed ? `Node.js ${rt.node_version} · npm ${rt.npm_version || '?'}`
      : 'Node.js is not installed'
    const rtBtn = $('apps-runtime-btn')
    rtBtn.hidden = (rt.installed && !rt.install_failed) || rt.installing
    rtBtn.textContent = rt.install_failed ? 'Try again' : 'Install Node.js'
    const rtLog = $('apps-runtime-log')
    rtLog.hidden = !rt.log
    rtLog.textContent = rt.log || ''
    $('apps-toggle').checked = d.enabled
    $('apps-body').hidden = !d.enabled
    const projects = d.apps.filter(a => a.roomwire)
    const others = d.apps.filter(a => !a.roomwire)
    if (!appsShown) { // later they stay as the user left them
      $('app-add').open = !others.length
      $('room-add').open = !projects.length
    }
    appsShown = true
    $('apps-empty').hidden = !!others.length
    $('apps-rows').hidden = !others.length
    $('rooms-empty').hidden = !!projects.length
    $('room-import').disabled = !rt.installed || uploading
    $('room-runtime').hidden = rt.installed && !rt.installing
    $('room-runtime-text').textContent = rt.installing ? 'Is being downloaded…' : rt.install_failed ? 'The download failed. Its log is on the Apps page' : 'Rooms need it. It is downloaded from nodejs.org'
    $('room-runtime-btn').hidden = rt.installing
    $('app-upload-btn').disabled = !rt.installed || uploading

    $('app-names').innerHTML = d.apps.map(a => `<option value="${esc(a.name)}">`).join('')
    if (!$('sample-app').value && document.activeElement !== $('sample-app') && d.apps.length) $('sample-app').value = d.apps[0].name

    renderApps($('apps-rows'), others, 'app', appHead)
    renderApps($('rooms-list'), projects, 'app group project', projectHead)
  }

  /** Only the head of each app is drawn again, so that a form stays as it is while somebody types. */
  function renderApps (list, apps, look, head) {
    for (const el of [...list.children]) if (!apps.some(a => 'approw-' + a.name === el.id)) el.remove()
    for (const a of apps) {
      let el = $('approw-' + a.name)
      if (!el) {
        el = document.createElement('div')
        el.className = look
        el.id = 'approw-' + a.name
        el.innerHTML = '<div class="app-top"></div><div class="app-panel" hidden></div>'
        list.append(el)
      }
      const html = head(a)
      const top = el.firstElementChild
      if (top.dataset.html !== html) top.innerHTML = top.dataset.html = html // keeps the focus while nothing changes
    }
  }

  /** The app that loads at the start */
  const isHome = (a) => appsState.home === a.name

  /** Green while it is on. An app that lost its page can still be switched off. */
  function startButton (a, isReady, page) {
    const isOn = isHome(a) && (page === undefined || pageOf(a) === page)
    return `<button class="btn" aria-pressed="${isOn}" ${isOn || isReady ? '' : 'disabled'} onclick="${esc(`loadAtStart('${a.name}', ${!isOn}, ${JSON.stringify(page)})`)}">Load at start</button>`
  }

  async function loadAtStart (name, enabled, page) {
    if (enabled && !confirm('Load this at every start, and restart the kiosk now?')) return
    if (await appsCall(`${name}/home`, { enabled, page })) toast(enabled ? 'Loads at the start now' : 'No longer starts by itself. The website loads at the next start')
    await loadSettings()
    loadApps()
  }

  const autostartSwitch = (a) => `<label class="actions muted end" ${isHome(a) ? 'title="Always on for what loads at the start"' : ''}>Autostart <input type="checkbox" role="switch" class="switch" ${a.autostart || isHome(a) ? 'checked' : ''} ${isHome(a) ? 'disabled' : ''} onchange="appAction('${a.name}', 'autostart', {enabled: this.checked})"></label>`

  function appHead(a) {
    const n = esc(a.name)
    const running = ['active', 'activating', 'auto-restart'].includes(a.state)
    const ready = a.status === 'ready'
    const link = a.url && a.url.replace('//localhost:', `//${location.hostname}:`)
    const sub = [a.kind === 'node-red' ? 'Node-RED' : 'Node.js', a.version ? 'v' + a.version : '', 'port ' + a.port, a.description || ''].filter(Boolean).join(' · ')
    const act = (action, label, on, look = '') => `<button class="btn ${look}" ${on ? '' : 'disabled'} onclick="appAction('${n}', '${action}')">${label}</button>`
    return `<div class="app-head"><strong>${n}</strong>${appStatePill(a)}<span class="muted">${esc(sub)}</span>
        ${link && a.state === 'active' ? `<a href="${esc(link)}" target="_blank" rel="noopener">Open here</a>` : ''}</div>
      ${a.error ? `<div class="app-err">${esc(a.error)}</div>` : ''}${a.note ? `<div class="app-note">${esc(a.note)}</div>` : ''}${ready && !a.url ? '<div class="app-note">No page found. To show the app on the kiosk, enter its page under Data.</div>' : ''}
      <div class="actions">
        ${act('show', 'Show on kiosk', running && a.url, 'btn-primary')}
        ${running ? act('stop', 'Stop', true) : act('start', 'Start', ready)}
        ${act('restart', 'Restart', ready)}
        ${startButton(a, ready && !!a.url)}
        <button class="btn" onclick="togglePanel('${n}', 'data')">Data</button>
        <button class="btn" onclick="togglePanel('${n}', 'log')">Log</button>
        ${act('reinstall', 'Reinstall', a.status !== 'installing')}
        ${autostartSwitch(a)}
        <button class="btn btn-danger" ${a.status === 'installing' ? 'disabled' : ''} onclick="deleteApp('${n}')">Delete…</button>
      </div>`
  }

  // ── Roomwire ───────────────────────────────────────────────────────────
  function projectHead (a) {
    const { title, rooms, core } = a.roomwire
    const isOn = ['active', 'activating', 'auto-restart'].includes(a.state)
    const isReady = a.status === 'ready' && !!a.url
    const button = (code, label, on = true, look = '') => `<button class="btn ${look}" ${on ? '' : 'disabled'} onclick="${esc(code)}">${label}</button>`
    const act = (action, label, on) => button(`appAction('${a.name}', '${action}')`, label, on)
    const row = (page, name, note) => `<div class="row"><span>${esc(name)}${note ? `<small>${esc(note)}</small>` : ''}</span><span class="control">
        ${button(`showRoom('${a.name}', ${JSON.stringify(page)})`, 'Show on kiosk', isReady, 'btn-primary')}
        ${startButton(a, isReady, page)}</span></div>`
    const pages = rooms.map(r => ['/' + encodeURIComponent(r.id), r.title === r.id ? 'Room ' + r.id : r.title])
    if (rooms.length > 1) pages.push(['/', 'List of rooms', 'To choose a room on the screen'])
    // Another page may have been entered under Startup. It needs a button too, to switch it off
    if (isHome(a) && !pages.some(([page]) => page === pageOf(a))) pages.push([pageOf(a), 'Page ' + pageOf(a)])
    return `<div class="app-head"><strong>${esc(title || a.name)}</strong>${appStatePill(a)}</div>
      ${a.error ? `<div class="app-err">${esc(a.error)}</div>` : ''}${a.note ? `<div class="app-note">${esc(a.note)}</div>` : ''}
      <div class="row"><span>Q-SYS Core</span><span class="value">${esc(core || (isOn ? 'connecting…' : '—'))}</span></div>
      ${pages.map(page => row(...page)).join('')}
      <div class="actions">
        ${button(`togglePanel('${a.name}', 'data')`, 'Connection')}
        ${button(`togglePanel('${a.name}', 'log')`, 'Log')}
        ${a.status === 'failed' ? act('reinstall', 'Try again') : isOn ? act('stop', 'Stop') + act('restart', 'Restart', isReady) : act('start', 'Start', isReady)}
        ${autostartSwitch(a)}
        <button class="btn btn-danger" onclick="deleteApp('${a.name}')">Delete…</button>
      </div>`
  }

  async function showRoom (name, page) {
    if (await appsCall(`${name}/show`, { page })) toast('Shown on the kiosk')
  }

  function importProject () {
    const file = $('room-file').files[0]
    if (!file) return fail('Choose the package from Roomwire Studio')
    upload(file, { kind: 'roomwire' }, $('room-import'), 'Import', () => {
      $('room-file').value = ''
      $('room-add').open = false
      return 'Imported. Enter the address of the Q-SYS Core under Connection'
    }, 'data')
  }

  async function loadApps() {
    try {
      appsState = await apiFetch('GET', '/api/apps')
      renderAppsPages()
      renderStartApps()
      renderCommands()
      if (openPanel && openPanel.kind === 'log') loadLog()
      if (openPanel && openPanel.kind === 'data') loadOutputs()
    } catch (e) { /* ignore */ }
  }

  async function setAppsEnabled(enabled) {
    try {
      await apiFetch('POST', '/api/apps/enabled', { enabled })
      toast(enabled ? 'Apps switched on' : 'All apps stopped')
    } catch (e) { fail(e.message) }
    loadApps()
  }

  async function installRuntime() {
    try {
      await apiFetch('POST', '/api/apps/runtime')
      toast('Downloading Node.js…')
    } catch (e) { fail(e.message) }
    loadApps()
  }

  async function appAction(name, action, body) {
    try {
      await apiFetch('POST', `/api/apps/${encodeURIComponent(name)}/${action}`, body || {})
      toast(`${name}: ${action === 'show' ? 'showing in kiosk' : action === 'autostart' ? 'autostart saved' : action + ' ok'}`)
    } catch (e) { fail(`${name}: ${e.message}`) }
    loadApps()
  }

  async function deleteApp(name) {
    if (!confirm(`Delete ${name}? This stops it and removes its files.`)) return
    try {
      await apiFetch('DELETE', `/api/apps/${encodeURIComponent(name)}`)
      toast(`${name} deleted`)
      if (openPanel && openPanel.name === name) openPanel = null
    } catch (e) { fail(`${name}: ${e.message}`) }
    loadApps()
  }

  // ── Folders ────────────────────────────────────────────────────────────
  /** Puts the files of a chosen folder into a .tar, which both kiosks can open. The files are only read during the upload. */
  function packFolder (files) {
    const paths = files.map(f => f.webkitRelativePath)
    const top = paths[0].split('/')[0]
    // Like the kiosk, which opens the only folder in a folder
    const wanted = paths.filter(name => !/\\/\\.git\\/|[\\x00-\\x1f]|\\.DS_Store$/.test(name))
    const isWanted = new Set(wanted)
    let root = `${top}/`
    for (let next; wanted.length; root = next) {
      next = root + wanted[0].slice(root.length).split('/')[0] + '/'
      if (!wanted.every(name => name.startsWith(next))) break
    }
    const has = name => paths.includes(root + name)
    // The browser cannot pass on which files are programs or links, so npm has to install the modules again.
    // Packages of BrightSign Pack and finished projects of Roomwire are not installed, they need theirs.
    const skipsModules = has('package.json') && !has('brightsign-start.js') && !has('ui/.output/public/index.html')
    const encoder = new TextEncoder()
    const parts = []
    const add = (name, content, size, type) => {
      const header = new Uint8Array(512)
      const put = (text, at) => header.set(encoder.encode(text), at)
      const octal = (number, length) => number.toString(8).padStart(length, '0')
      put(name, 0)
      put('0000755\\0' + '0000000\\0' + '0000000\\0' + octal(size, 11) + '\\0' + octal(Math.floor(Date.now() / 1000), 11) + '\\0' + '        ' + type, 100)
      put('ustar\\0' + '00' + 'avakiosc', 257) // the last is the owner, by which the kiosk knows these files
      put(octal(header.reduce((sum, byte) => sum + byte, 0), 6) + '\\0 ', 148)
      parts.push(header, content, new Uint8Array((512 - size % 512) % 512))
    }
    files.forEach((file, i) => {
      const name = paths[i]
      if (!isWanted.has(name) || (skipsModules && name.startsWith(`${root}node_modules/`))) return
      if (/^[\\x20-\\x7e]{1,100}$/.test(name)) return add(name, file, file.size, '0')
      // Long names and other characters go into a record of their own, which starts with its own length
      const record = encoder.encode(` path=${name}\\n`)
      let length = record.length
      while (String(length).length + record.length !== length) length = String(length).length + record.length
      const pax = encoder.encode(`${length} path=${name}\\n`)
      add('pax', pax, pax.length, 'x')
      add(`file${i}`, file, file.size, '0')
    })
    parts.push(new Uint8Array(1024))
    return new File(parts, `${top}.tar`)
  }

  /** Only one of the two can be uploaded. */
  function clearOther (id) {
    if ($(id).value) $(id).value = ''
  }

  let uploading = false
  function uploadApp() {
    const folder = [...$('app-folder').files]
    const pasted = $('app-paste').value.trim()
    const file = $('app-file').files[0] || (folder.length && packFolder(folder)) || (pasted && new File([pasted], 'flows.json'))
    if (!file) return fail('Choose a file or a folder, or paste flows')
    upload(file, { name: $('app-name').value.trim(), port: $('app-port').value.trim() }, $('app-upload-btn'), 'Upload', (r) => {
      for (const id of ['app-file', 'app-folder', 'app-name', 'app-port', 'app-paste']) $(id).value = ''
      $('app-add').open = false
      return `${r.name} ${r.replaced ? 'replaced' : 'uploaded'} on port ${r.port}, installing…`
    }, 'log')
  }

  /** onDone returns what to say, and then the panel of the app opens. */
  function upload (file, fields, button, label, onDone, panel) {
    const form = new FormData()
    for (const [name, value] of Object.entries(fields)) form.append(name, value)
    form.append('file', file)
    uploading = button.disabled = true
    const xhr = new XMLHttpRequest()
    xhr.open('POST', '/api/apps')
    xhr.upload.onprogress = e => { button.textContent = e.loaded < e.total ? Math.floor(100 * e.loaded / e.total) + ' %' : 'Unpacking…' }
    xhr.onloadend = async () => {
      uploading = button.disabled = false
      button.textContent = label
      let r = {}
      try { r = JSON.parse(xhr.responseText) } catch (e) { /* ignore */ }
      if (xhr.status !== 200 || !r.ok) {
        fail('Upload failed: ' + (r.error || `HTTP ${xhr.status || 'connection lost'}`))
        return loadApps()
      }
      toast(onDone(r))
      await loadApps()
      if (!openPanel || openPanel.name !== r.name || openPanel.kind !== panel) togglePanel(r.name, panel)
    }
    xhr.send(form)
  }

  function inputField (i) {
    const attributes = Object.entries(i.attributes || {}).map(([k, v]) => v === true ? k : v === false ? '' : `${k}="${esc(v)}"`).join(' ')
    const common = `aria-label="${esc(i.label)}" data-input="${esc(i.name)}" data-type="${esc(i.type)}" data-old="${esc(i.value || '')}" data-found="${i.is_found ? 1 : ''}"`
    let field
    if (i.type === 'select') {
      // Without a valid value nothing is chosen, so that saving does not choose the first one
      const isKnown = Object.hasOwn(i.options || {}, i.value)
      field = `<select ${isKnown ? common : common.replace(/data-old="[^"]*"/, 'data-old=""')}>${isKnown ? '' : '<option value="" selected></option>'}${Object.entries(i.options || {}).map(([k, v]) => `<option value="${esc(k)}" ${k === i.value ? 'selected' : ''}>${esc(v)}</option>`).join('')}</select>`
    } else if (i.type === 'secret') {
      field = `<input type="password" autocomplete="new-password" ${common} ${attributes.replace('required', '')} placeholder="${i.is_set ? '•••••• (set, leave empty to keep)' : 'not set'}">`
    } else {
      field = `<input type="${i.type === 'number' ? 'number' : 'text'}" ${i.type === 'number' && !/step=/.test(attributes) ? 'step="any"' : ''} ${common} value="${esc(i.value || '')}" ${attributes}>`
    }
    const reset = i.is_entered ? ` <a href="#" onclick="removeInput('${esc(i.name)}');return false">${i.is_extra ? 'remove' : 'reset'}</a>` : ''
    return `<div class="field"><label>${esc(i.label)}${reset}</label>${field}${i.hint ? `<small>${esc(i.hint)}</small>` : ''}</div>`
  }

  async function appsCall(action, body) {
    try {
      await apiFetch('POST', '/api/apps/' + action, body)
      return true
    } catch (e) {
      fail(e.message)
      return false
    }
  }

  function togglePanel (name, kind) {
    const isSame = openPanel && openPanel.name === name && openPanel.kind === kind
    if (openPanel && $('approw-' + openPanel.name)) $('approw-' + openPanel.name).lastElementChild.hidden = true
    openPanel = isSame ? null : { name, kind }
    if (isSame) return
    const panel = $('approw-' + name).lastElementChild
    panel.hidden = false
    panel.innerHTML = kind === 'log' ? '<pre class="log-box"></pre>' : ''
    if (kind === 'log') loadLog(); else loadData()
  }

  async function loadLog () {
    const { name } = openPanel
    try {
      const { log } = await apiFetch('GET', `/api/apps/${name}/log`)
      const box = $('approw-' + name).querySelector('.log-box')
      if (!box || box.textContent === log) return
      const atEnd = box.scrollTop + box.clientHeight >= box.scrollHeight - 20
      box.textContent = log
      if (atEnd) box.scrollTop = box.scrollHeight
    } catch { /* deleted meanwhile */ }
  }

  async function loadData () {
    const { name } = openPanel
    let d
    try { d = await apiFetch('GET', `/api/apps/${name}/data`) } catch (e) { return fail(e.message) }
    const panel = $('approw-' + name).lastElementChild
    const { roomwire } = appsState.apps.find(a => a.name === name) || {}
    panel.innerHTML = roomwire ? projectForm(d) : `<form onsubmit="saveData();return false">
      <h3>Inputs</h3>
      <div class="data-grid">${d.inputs.map(inputField).join('') || '<span class="muted">This app does not ask for any.</span>'}</div>
      <h3>Add a variable (process.env)</h3>
      <div class="data-grid"><input type="text" id="new-name" aria-label="Name of the variable" placeholder="NAME" autocomplete="off"><input type="text" id="new-value" aria-label="Value of the variable" placeholder="Value" autocomplete="off"></div>
      <h3>Page on the kiosk</h3>
      <input type="text" id="app-page" aria-label="Page on the kiosk" data-old="${esc(d.page)}" value="${esc(d.page)}" placeholder="${esc(d.found_page || 'none found, such as /dashboard')}" autocomplete="off">
      <div class="actions save"><button class="btn btn-primary">Save</button></div>
    </form><h3>Outputs</h3><table class="outputs"><tbody id="app-outputs"></tbody></table>`
    renderOutputs(d.outputs)
  }

  const projectForm = (d) => `<form onsubmit="saveData();return false">
      <div class="data-grid">${d.inputs.map(inputField).join('')}</div>
      <div class="actions save"><button class="btn btn-primary">Save</button></div>
    </form><h3>State</h3><table class="outputs"><tbody id="app-outputs"></tbody></table>`

  function renderOutputs (outputs) {
    const text = (v) => v === undefined ? '—' : typeof v === 'string' ? v : JSON.stringify(v)
    $('app-outputs').innerHTML = outputs.map(o => `<tr><td>${esc(o.label)}</td><td>${esc(text(o.value))}</td></tr>`).join('') || '<tr><td class="muted">None yet.</td></tr>'
  }

  async function loadOutputs () {
    try {
      const { outputs } = await apiFetch('GET', `/api/apps/${openPanel.name}/data`)
      if ($('app-outputs')) renderOutputs(outputs)
    } catch { /* deleted meanwhile */ }
  }

  async function saveData () {
    const { name } = openPanel
    const fields = [...$('approw-' + name).querySelectorAll('[data-input]')].filter(f => f.value !== f.dataset.old)
    // Empty means "the default of the app" for a variable that was only found in it, and that is not an empty text
    const inputs = fields.map(f => f.dataset.found && !f.value ? { name: f.dataset.input, remove: true } : { name: f.dataset.input, value: f.value, type: f.dataset.type })
    if ($('new-name') && $('new-name').value.trim()) inputs.push({ name: $('new-name').value.trim(), value: $('new-value').value })
    const page = $('app-page')
    if (page && page.value !== page.dataset.old && !await appsCall(`${name}/page`, { page: page.value })) return
    if (inputs.length && !await appsCall(`${name}/inputs`, { inputs })) return
    toast('Saved')
    loadData()
  }

  async function removeInput (input) {
    if (await appsCall(`${openPanel.name}/inputs`, { inputs: [{ name: input, remove: true }] })) loadData()
  }

  // ── IP settings ────────────────────────────────────────────────────────
  let netInterfaces = []
  let netMode = 'auto'
  let netTrial = null   // { device, mode, address, before, is_applied, seconds, ending: '', 'keep' or 'undo' }

  async function loadNetwork () {
    try {
      const data = await apiFetch('GET', '/api/network')
      netInterfaces = data.interfaces
      if (!netInterfaces.length) throw new Error('This device manages its network with another program than systemd-networkd, NetworkManager or /etc/network/interfaces. Change its address there.')
      const selected = $('net-iface').value
      $('net-iface').innerHTML = netInterfaces.map((iface, idx) => `<option value="${idx}">${esc(iface.device)} — ${esc(iface.connection)}${iface.is_up ? '' : ' (not connected)'}</option>`).join('')
      const idx = netInterfaces[selected] ? selected : Math.max(netInterfaces.findIndex(i => i.is_up), 0)
      $('net-iface').value = idx
      showNetInterface(idx)
      if (data.trial && !netTrial) followTrial(data.trial)
    } catch (e) {
      $('net-ui').style.display = 'none'
      $('net-unsupported').style.display = 'block'
      $('net-unsupported').textContent = e.message
    }
  }

  function showNetInterface (idx) {
    const iface = netInterfaces[idx]
    setNetMode(iface.mode)
    $('net-address').value = iface.address
    $('net-prefix').value  = iface.prefix
    $('net-gateway').value = iface.gateway
    $('net-dns').value     = iface.dns
  }

  function setNetMode (mode) {
    netMode = mode
    for (const [id, value] of [['net-mode-dhcp', 'auto'], ['net-mode-static', 'manual']]) {
      $(id).setAttribute('aria-pressed', mode === value)
      $(id).className = 'seg' + (mode === value ? ' active' : '')
    }
    $('net-static-fields').style.display = mode === 'manual' ? '' : 'none'
  }

  async function saveNetwork () {
    const { device } = netInterfaces[$('net-iface').value]
    const settings = {
      device,
      mode:    netMode,
      address: $('net-address').value.trim(),
      prefix:  $('net-prefix').value.trim(),
      gateway: $('net-gateway').value.trim(),
      dns:     $('net-dns').value.trim()
    }
    $('net-apply').disabled = true
    try {
      const { seconds } = await apiFetch('POST', '/api/network', settings)
      followTrial({ device, mode: netMode, address: netMode === 'manual' ? settings.address : '', is_applied: false, seconds })
    } catch (e) {
      $('net-apply').disabled = false
      fail(e.message)
    }
  }

  /** Asks this address and the new one in turn until the trial is over, and moves to the new one as soon as it answers. */
  async function followTrial (trial) {
    netTrial = { ending: '', ...trial }
    let end = Date.now() + trial.seconds * 1000
    let isReached = true
    const port = location.port ? ':' + location.port : ''
    const pageAt = (host) => `http://${host}${port}/`
    const next = pageAt(trial.address || $('addr-web').textContent.replace('http://', '').split(':')[0])
    const show = () => {
      const left = Math.max(Math.round((end - Date.now()) / 1000), 0)
      const time = `${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}`
      const canKeep = isReached && netTrial.is_applied && !netTrial.ending
      $('net-trial').hidden = false
      $('net-apply').disabled = true
      $('net-trial-buttons').style.display = canKeep ? '' : 'none'
      $('net-trial-title').textContent = canKeep ? 'Keep the new IP settings?' : netTrial.ending ? 'Going back to the old IP settings…' : 'Trying the new IP settings…'
      $('net-trial-text').textContent = netTrial.ending ? '' : canKeep
        ? `${trial.device}: ${trial.address || 'automatic (DHCP)'}. The old settings come back in ${time}`
        : `This page moves to ${next} when it answers there; log in again and press Keep. Otherwise the old settings come back in ${time}`
    }
    show()
    const clock = setInterval(show, 1000)
    try {
      while (true) {
        await new Promise(resolve => setTimeout(resolve, 1500))
        try {
          const r = await fetch('/api/network', { signal: AbortSignal.timeout(4000) })
          const data = await r.json()
          isReached = true
          if (!data.trial) break
          Object.assign(netTrial, data.trial)
          end = Date.now() + data.trial.seconds * 1000
        } catch {
          isReached = false
          const pages = [next, ...netTrial.before ? [pageAt(netTrial.before)] : []]
          for (const page of pages.filter(page => page !== location.origin + '/')) {
            // Without the login: any answer will do
            if (await fetch(page, { mode: 'no-cors', signal: AbortSignal.timeout(3000) }).then(() => true, () => false)) {
              location.href = page + '#network'
              return
            }
          }
          if (Date.now() > end + 60000) {
            clearInterval(clock)
            $('net-trial-title').textContent = 'No answer'
            $('net-trial-text').textContent = 'The old settings should be back: open the web admin at the address from before.'
            return
          }
        }
      }
    } finally { clearInterval(clock) }
    if (netTrial.ending !== 'keep') toast('The old IP settings are back')
    netTrial = null
    $('net-trial').hidden = true
    $('net-apply').disabled = false
    loadNetwork()
  }

  async function endTrial (action) {
    try {
      await apiFetch('POST', '/api/network/' + action)
      netTrial.ending = action   // followTrial does the rest
      $('net-trial-buttons').style.display = 'none'
      if (action === 'keep') toast('The new IP settings stay')
    } catch (e) { fail(e.message) }
  }

  showSection()
  refresh()
  loadNetwork()
  loadScreensaver()
  loadSettings()
  loadKeyboard()
  loadApps()
  setInterval(refresh, 5000)
  setInterval(loadApps, 5000)
</script>
</body>
</html>
"""


@app.route('/')
@require_auth
def index():
    return PAGE_TEMPLATE


@app.route('/api/status')
@require_auth
def status():
    cfg = read_config()
    safe = {k: v for k, v in cfg.items() if k not in ('web_pass', 'hmac_secret')}
    safe['needs_signature'] = bool(cfg.get('hmac_secret'))
    safe['hostname'] = socket.gethostname()
    safe['ip_addresses'] = get_ip_addresses()
    safe['active'] = is_chrome_active(cfg)
    safe['home'] = nodeapps.home_url(cfg)
    safe['url'] = get_shown_url(cfg) if safe['active'] else None
    safe['restarts'] = get_service_restarts()
    safe['mdns'] = is_announced()
    safe['mdns_name'] = cfg.get('mdns_name') or safe['hostname']
    safe['watchdog'] = cfg.get('watchdog', True)
    safe['can_be_on_top'] = has_x11(cfg)
    safe['has_video_decoder'] = has_x11(cfg) and nodeapps.has_video_decoder()
    if safe['has_video_decoder']:
        safe['hardware_video'] = cfg.get('hardware_video', True)
        safe['hardware_video_active'] = is_video_decoder_used()
        safe['has_video_helper'] = os.path.isfile(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'video-decoder.so'))
    safe['clock_synchronized'] = is_clock_synchronized()
    return jsonify(safe)


@app.route('/api/command', methods=['POST'])
@require_auth
def command():
    body = request.get_json(force=True, silent=True) or {}
    cmd = body.get('cmd')
    if not isinstance(cmd, str):
        return jsonify({'error': 'cmd must be a string'}), 400
    params = body.get('params') or {}
    # Not through the kiosk service: it may hang, and would not say whether this worked
    if cmd == 'restart_app':
        restart_avakiosc_service()
        return jsonify({'ok': True})
    if cmd == 'sync_ntp':
        run_ntp_tool('sync')
        return jsonify({'ok': True})
    check_address(params.get('url'))
    args = [params['url']] if cmd in ('start', 'restart', 'goto') and params.get('url') else []
    if cmd in SWITCHES and 'value' in params:
        args = [str(params['value'])]
    if cmd == 'app':
        nodeapps.url(str(params.get('name') or ''))  # refuses an app that is not there, or has no page
        args = [str(params['name'])]
    if cmd == 'set_reset_time':
        if not re.fullmatch(r'\d{1,9}', str(params.get('seconds'))):
            return jsonify({'error': 'set_reset_time needs a number of seconds'}), 400
        args = [int(params['seconds'])]
    send_osc(cmd, *args)
    return jsonify({'ok': True})


def check_address(url):
    """People try the address that they use in other players"""
    scheme = re.match(r'(rtsps?|rtmps?|srt|udp|rtp|mms)://', str(url or '').strip(), re.I)
    if scheme:
        raise nodeapps.AppError(f'A browser cannot play {scheme[1].upper()}. Use the HLS (….m3u8) or WebRTC (…/whep) address of the stream')


def set_home(cfg, body, force=False):
    """Returns the settings for what loads at the start. An app has to have a page, and starts at boot from now on.
    The one that loaded there before no longer does, unless the address of the website is its page."""
    home = {key: body.get(key, cfg.get(key, default))
            for key, default in (('start_mode', 'website'), ('start_app', ''), ('start_url', ''))}
    if home['start_mode'] not in ('website', 'app'):
        raise nodeapps.AppError('start_mode must be website or app')
    if home['start_mode'] == 'website':
        check_address(home['start_url'])
    changed = force or any(home[key] != cfg.get(key) for key in ('start_mode', 'start_app'))
    if home['start_mode'] == 'app' and (changed or 'start_page' in body):
        name = home['start_app']
        old_page = nodeapps.page(name)
        if 'start_page' in body:
            nodeapps.set_page(name, body['start_page'])
        try:
            nodeapps.url(name)  # refuses an app without a page
        except nodeapps.AppError:
            nodeapps.set_page(name, old_page)
            raise
        nodeapps.set_autostart(name, True)
        if nodeapps.may_run(name):
            try:
                nodeapps.start(name)
            except nodeapps.AppError:
                pass  # still being installed, starts afterwards
    before = home_app(cfg)
    after = home['start_app'] if home['start_mode'] == 'app' else nodeapps.find(home['start_url'])
    if before and before != after and nodeapps.exists(before):
        nodeapps.set_autostart(before, False)
    return home


def home_app(cfg):
    """The name of the app that loads at the start, if one does"""
    return cfg.get('start_app') if cfg.get('start_mode') == 'app' else None


def check_schedules(entries):
    """The times to reload the page, with nothing else in them"""
    if not isinstance(entries, list) or len(entries) > 100:
        raise nodeapps.AppError('reload_schedules must be a list')
    clean = []
    for entry in entries:
        time = entry.get('time') if isinstance(entry, dict) else None
        if not isinstance(time, str) or not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', time):
            raise nodeapps.AppError('Every schedule needs a time such as 08:00')
        days = entry.get('days') or []
        if entry.get('type', 'daily') not in ('daily', 'weekly') or not all(type(day) is int and 0 <= day <= 6 for day in days):
            raise nodeapps.AppError('A schedule is daily, or weekly with days from 0 (Sunday) to 6')
        clean.append({'enabled': bool(entry.get('enabled')), 'time': time, 'type': entry.get('type', 'daily'), 'days': sorted(set(days))})
    return clean


# Changes of these need a restart of the kiosk; the times and the time server do not
RESTART_KEYS = ('start_mode', 'start_url', 'start_app', 'start_page', 'reset_time', 'screensaver_enabled', 'screensaver_timeout', 'screensaver_interval')


@app.route('/api/config', methods=['POST'])
@require_auth
def update_config():
    body = request.get_json(force=True, silent=True) or {}
    for key, minimum in (('reset_time', 0), ('screensaver_timeout', 10), ('screensaver_interval', 5)):
        if key in body and (type(body[key]) is not int or body[key] < minimum):
            return jsonify({'error': f'{key} must be a whole number of at least {minimum}'}), 400
    if not isinstance(body.get('screensaver_enabled', True), bool):
        return jsonify({'error': 'screensaver_enabled must be a boolean'}), 400
    if not isinstance(body.get('watchdog', True), bool):
        return jsonify({'error': 'watchdog must be a boolean'}), 400
    cfg = read_config()
    changes = {key: body[key] for key in ('reset_time', 'screensaver_enabled', 'screensaver_timeout', 'screensaver_interval') if key in body}
    if 'watchdog' in body:
        changes['watchdog'] = body['watchdog']
    if 'mdns_name' in body:
        name = str(body['mdns_name'] or '').strip()
        if len(name.encode()) > 40 or not name.isprintable():   # 63 bytes with the text around it
            return jsonify({'error': 'The name is too long, or has characters that cannot be shown'}), 400
        changes['mdns_name'] = name
    if 'reload_schedules' in body:
        changes['reload_schedules'] = check_schedules(body['reload_schedules'])
    if 'ntp_server' in body and str(body['ntp_server'] or '').strip() != (cfg.get('ntp_server') or ''):
        server = str(body['ntp_server'] or '').strip()
        if server and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.:-]{0,252}', server):
            return jsonify({'error': 'The time server must be a name or an IP address'}), 400
        run_ntp_tool('set', server)
        changes['ntp_server'] = server
    needs_restart = any(key in body for key in RESTART_KEYS)
    if needs_restart:
        changes.update(set_home(cfg, body))
    cfg = change_config(changes)
    if 'mdns_name' in body:
        announce(cfg)
    if needs_restart:
        restart_avakiosc_service()
    return jsonify({'ok': True})


@app.route('/api/network', methods=['GET'])
@require_auth
def get_network():
    return jsonify(json.loads(run_root_tool(NETWORK_TOOL, 'show')))


@app.route('/api/network', methods=['POST'])
@require_auth
def try_network():
    """Only a trial: without /api/network/keep the settings from before come back"""
    body = request.get_json(force=True, silent=True) or {}
    text = lambda key: str(body.get(key) or '').strip()
    args = [text('device'), text('mode')]
    if args[1] == 'manual':
        args += [f"{text('address')}/{text('prefix') or 24}", text('gateway'), text('dns')]
    return jsonify(json.loads(run_root_tool(NETWORK_TOOL, 'try', *args)))


@app.route('/api/network/<any(keep, undo):action>', methods=['POST'])
@require_auth
def end_network_trial(action):
    return jsonify(json.loads(run_root_tool(NETWORK_TOOL, action)))


# ── Pictures of the screensaver ───────────────────────────────────────────────
# Files of their own, which the kiosk service looks at while it shows them: no restart needed

def save_picture(path):
    if (request.content_length or 0) > MAX_PICTURE_BYTES:
        raise nodeapps.AppError('The picture is too large, 20 MB at most')
    data = request.get_data()
    if not nodeapps.picture_type(data):
        raise nodeapps.AppError('Only PNG, JPEG and WebP pictures')
    os.makedirs(nodeapps.SCREENSAVER_DIR, exist_ok=True)
    with open(path + '.tmp', 'wb') as f:
        f.write(data)
    os.replace(path + '.tmp', path)


def find_background(name):
    if name not in nodeapps.screensaver_backgrounds():
        raise nodeapps.AppError('This picture is not there any more')
    return os.path.join(nodeapps.SCREENSAVER_DIR, name)


def send_picture(path):
    with open(path, 'rb') as f:
        data = f.read()
    return Response(data, mimetype=nodeapps.picture_type(data) or 'application/octet-stream',
                    headers={'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'private, no-cache'})


@app.route('/api/screensaver', methods=['GET'])
@require_auth
def get_screensaver():
    try:
        logo = 'own' if os.path.getsize(nodeapps.SCREENSAVER_LOGO) else 'none'
    except OSError:
        logo = 'standard'
    return jsonify({'logo': logo, 'backgrounds': nodeapps.screensaver_backgrounds()})


@app.route('/api/screensaver/logo', methods=['GET', 'POST'])
@require_auth
def screensaver_logo():
    if request.method == 'POST':
        save_picture(nodeapps.SCREENSAVER_LOGO)
        return jsonify({'ok': True})
    if not os.path.isfile(nodeapps.SCREENSAVER_LOGO):
        raise nodeapps.AppError('There is no logo of your own')
    return send_picture(nodeapps.SCREENSAVER_LOGO)


@app.route('/api/screensaver/logo/<any(standard, none):choice>', methods=['POST'])
@require_auth
def choose_screensaver_logo(choice):
    if choice == 'none':
        os.makedirs(nodeapps.SCREENSAVER_DIR, exist_ok=True)
        open(nodeapps.SCREENSAVER_LOGO, 'wb').close()
    elif os.path.exists(nodeapps.SCREENSAVER_LOGO):
        os.remove(nodeapps.SCREENSAVER_LOGO)
    return jsonify({'ok': True})


@app.route('/api/screensaver/backgrounds', methods=['POST'])
@require_auth
def add_screensaver_background():
    save_picture(os.path.join(nodeapps.SCREENSAVER_DIR, f'background-{time.time_ns()}'))
    return jsonify({'ok': True})


@app.route('/api/screensaver/backgrounds/<name>', methods=['GET', 'DELETE'])
@require_auth
def screensaver_background(name):
    path = find_background(name)
    if request.method == 'DELETE':
        os.remove(path)
        return jsonify({'ok': True})
    return send_picture(path)


@app.route('/api/screen', methods=['GET'])
@require_auth
def get_screen():
    cfg = read_config()
    return jsonify({
        'rotation': cfg.get('screen_rotation', 'normal'),
        'output': get_xrandr_output() if has_x11(cfg) else None
    })


@app.route('/api/screen', methods=['POST'])
@require_auth
def set_screen():
    body = request.get_json(force=True, silent=True) or {}
    rotation = body.get('rotation')
    if rotation not in VALID_ROTATIONS:
        return jsonify({'error': f'rotation must be one of {sorted(VALID_ROTATIONS)}'}), 400
    cfg = read_config()
    change_config({'screen_rotation': rotation})
    if not has_x11(cfg):
        # WPE and Cage get the rotation when the browser is launched: restart it
        restart_avakiosc_service()
        return jsonify({'ok': True, 'warning': 'Rotation saved, restarting the browser'})
    try:
        apply_rotation(rotation)
    except Exception as e:
        return jsonify({'ok': True, 'warning': f'Saved, but live apply failed: {e}'})
    return jsonify({'ok': True})


INPUT_OPTIONS = ('hide_cursor', 'disable_touch', 'disable_keyboard')
SWITCHES = (*INPUT_OPTIONS, 'test_mode', 'always_on_top', 'hardware_video')


@app.route('/api/input', methods=['POST'])
@require_auth
def set_input():
    """Mouse pointer, touch and keyboard of the kiosk: saved, and applied without a restart"""
    body = request.get_json(force=True, silent=True) or {}
    changes = {key: body[key] for key in INPUT_OPTIONS if key in body}
    if not changes or not all(isinstance(value, bool) for value in changes.values()):
        return jsonify({'error': f'send true or false for one of {", ".join(INPUT_OPTIONS)}'}), 400
    change_config(changes)
    for key, value in changes.items():
        send_osc(key, int(value))
    return jsonify({'ok': True})


@app.route('/api/keyboard', methods=['GET'])
@require_auth
def get_keyboard():
    cfg = read_config()
    return jsonify({
        'available': has_keyboard(cfg),
        'enabled': cfg.get('virtual_keyboard', True) and has_keyboard(cfg),
        'running': is_onboard_running()
    })


@app.route('/api/keyboard', methods=['POST'])
@require_auth
def set_keyboard():
    body = request.get_json(force=True, silent=True) or {}
    enabled = body.get('enabled')
    if not isinstance(enabled, bool):
        return jsonify({'error': 'enabled must be a boolean'}), 400
    cfg = read_config()
    if not has_keyboard(cfg):
        return jsonify({'error': 'The on-screen keyboard is not installed on this device'}), 400
    change_config({'virtual_keyboard': enabled})
    if enabled:
        start_onboard()
    else:
        stop_onboard()
    return jsonify({'ok': True})


# ── Node.js apps ───────────────────────────────────────────────────────────────

def node_apps_enabled():
    return bool(read_config().get('node_apps_enabled', False))


def reserved_ports():
    cfg = read_config()
    return {cfg.get('osc_port', 9000), cfg.get('udp_text_port', 9100),
            cfg.get('web_port', 8080), cfg.get('debug_port', 9222)}


nodeapps.configure(node_apps_enabled, reserved_ports)
nodeapps.init()
if not node_apps_enabled():
    try:
        nodeapps.apply_enabled(False)  # e.g. config.yaml rewritten by the installer: keep apps in line
    except nodeapps.AppError:
        pass


@app.errorhandler(nodeapps.AppError)
def app_error(e):
    return jsonify({'error': str(e)}), 400


@app.errorhandler(413)
def too_large(e):
    return jsonify({'error': f'Upload too large (max {MAX_UPLOAD_BYTES // (1024 * 1024)} MB)'}), 413


@app.route('/api/apps', methods=['GET'])
@require_auth
def apps_list():
    return jsonify({
        'enabled': node_apps_enabled(),
        'runtime': nodeapps.runtime_info(),
        'home': home_app(read_config()),
        'apps': nodeapps.list_apps(),
    })


@app.route('/api/apps/enabled', methods=['POST'])
@require_auth
def apps_set_enabled():
    body = request.get_json(force=True, silent=True) or {}
    enabled = body.get('enabled')
    if not isinstance(enabled, bool):
        return jsonify({'error': 'enabled must be a boolean'}), 400
    change_config({'node_apps_enabled': enabled})
    nodeapps.apply_enabled(enabled)
    return jsonify({'ok': True})


@app.route('/api/apps/runtime', methods=['POST'])
@require_auth
def apps_install_runtime():
    nodeapps.install_runtime()
    return jsonify({'ok': True})


@app.route('/api/apps', methods=['POST'])
@require_auth
def apps_upload():
    upload = request.files.get('file')
    if upload is None or not upload.filename:
        return jsonify({'error': 'No file uploaded'}), 400
    port = request.form.get('port', '').strip()
    if port and not port.isdigit():
        return jsonify({'error': 'Port must be a number'}), 400
    result = nodeapps.install_upload(upload.stream, upload.filename,
                                     name=request.form.get('name', '').strip() or None,
                                     port=int(port) if port else None,
                                     is_roomwire=request.form.get('kind') == 'roomwire')
    return jsonify(dict(result, ok=True))


@app.route('/api/apps/<name>/<action>', methods=['POST'])
@require_auth
def apps_action(name, action):
    body = request.get_json(force=True, silent=True) or {}
    if action == 'start':
        nodeapps.start(name)
    elif action == 'stop':
        nodeapps.stop(name)
    elif action == 'restart':
        nodeapps.restart(name)
    elif action == 'reinstall':
        nodeapps.reinstall(name)
    elif action == 'autostart':
        nodeapps.set_autostart(name, bool(body.get('enabled')))
    elif action == 'inputs':
        nodeapps.set_inputs(name, body.get('inputs'))
    elif action == 'page':
        nodeapps.set_page(name, body.get('page'))
    elif action == 'show':
        send_osc('goto', nodeapps.url(name, body.get('page')))
    elif action == 'home' and body.get('enabled') is False:
        cfg = read_config()
        if home_app(cfg) == name:   # from the next start on: what is on the screen now stays there
            change_config(set_home(cfg, {'start_mode': 'website'}))
    elif action == 'home':
        home = {'start_mode': 'app', 'start_app': name}
        if body.get('page') is not None:
            nodeapps.url(name, body['page'])   # refuses what is not a page of the app
            home['start_page'] = body['page']
        change_config(set_home(read_config(), home, force=True))
        restart_avakiosc_service()
    else:
        return jsonify({'error': f'Unknown action: {action}'}), 400
    return jsonify({'ok': True})


@app.route('/api/apps/<name>', methods=['DELETE'])
@require_auth
def apps_delete(name):
    nodeapps.delete(name)
    return jsonify({'ok': True})


@app.route('/api/apps/<name>/data', methods=['GET'])
@require_auth
def apps_data(name):
    return jsonify(nodeapps.app_data(name))


@app.route('/api/apps/<name>/log', methods=['GET'])
@require_auth
def apps_log(name):
    return jsonify({'log': nodeapps.log(name)})


if __name__ == '__main__':
    cfg = read_config()
    announce(cfg)
    threading.Thread(target=answer_watchdog, args=(cfg,), daemon=True).start()
    app.run(host=cfg.get('web_bind', '0.0.0.0'), port=cfg.get('web_port', 8080))
