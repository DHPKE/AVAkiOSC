#!/usr/bin/env python3
"""AVAkiOSC WebAdmin - HTTP admin panel for the AVAkiOSC service"""

import hmac
import os
import re
import socket
import subprocess
import tempfile
import threading
from functools import wraps
from urllib.parse import urlparse

import yaml
from flask import Flask, Request, Response, jsonify, request
from pythonosc.udp_client import SimpleUDPClient

import nodeapps

CONFIG_FILE = os.environ.get('AVAKIOSC_CONFIG', '/etc/avakiosc/config.yaml')
LOGO_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'pke-logo.svg')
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


def write_config(cfg):
    """Replaces the file in one step, so that a power cut cannot leave half of it. It holds
    the password: readable for the service user only."""
    path = os.path.realpath(CONFIG_FILE)
    text = yaml.safe_dump(cfg, default_flow_style=False)
    try:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.config-')
    except PermissionError:
        # the folder belongs to somebody else: only the file itself can be written
        with open(path, 'w') as f:
            f.write(text)
        return
    try:
        with open(fd, 'w') as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def send_osc(command, *args):
    cfg = read_config()
    client = SimpleUDPClient(
        cfg.get('osc_bind') if cfg.get('osc_bind') not in ('0.0.0.0', '') else '127.0.0.1',
        cfg.get('osc_port', 9000)
    )
    client.send_message(f"/{command}", list(args))


def restart_avakiosc_service():
    # Relies on the NOPASSWD sudoers rule installed by setup-avakiosc.sh
    subprocess.run(['sudo', 'systemctl', 'restart', 'avakiosc.service'], check=False)


def get_ip_addresses():
    try:
        out = subprocess.check_output(['hostname', '-I'], text=True, timeout=2).strip()
        return out.split() if out else []
    except Exception:
        return []


def is_wpe(cfg):
    return cfg.get('browser_engine', 'chromium') == 'wpe'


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
<title>AVAkiOSC Admin</title>
<style>
*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }

:root {
  --bg:       #0d1117;
  --surface:  #161b22;
  --border:   #253040;
  --accent:   #128FCF;
  --accent2:  #4bb8f0;
  --danger:   #f87171;
  --text:     #e5e7eb;
  --muted:    #7d9ab5;
  --radius:   10px;
}

body {
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
  background: var(--bg);
  color: var(--text);
  min-height: 100vh;
  padding: 0 0 40px;
}

header {
  background: var(--surface);
  border-bottom: 1px solid var(--border);
  padding: 18px 28px;
  display: flex;
  align-items: center;
  gap: 16px;
}
header h1 { font-size: 1.25rem; font-weight: 700; color: var(--accent); letter-spacing: -0.5px; }
header .dot { width: 10px; height: 10px; border-radius: 50%; background: var(--muted); flex-shrink: 0; transition: background 0.3s; }
header .dot.active { background: var(--accent); box-shadow: 0 0 8px var(--accent); }
header .status-text { font-size: 0.85rem; color: var(--muted); }
header .spacer { flex: 1; }
header .hostname { font-size: 0.85rem; color: var(--accent2); font-family: 'SF Mono', 'Fira Code', monospace; }

main {
  max-width: 1100px;
  margin: 28px auto;
  padding: 0 20px;
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
  gap: 20px;
}

.card { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius); padding: 22px 24px; }
.card.wide { grid-column: 1 / -1; }
.card h2 { font-size: 0.7rem; font-weight: 600; text-transform: uppercase; letter-spacing: 1px; color: var(--muted); margin-bottom: 16px; }

.mdns-name { font-size: 1.5rem; font-weight: 700; color: var(--accent); font-family: 'SF Mono', 'Fira Code', monospace; margin-bottom: 16px; word-break: break-all; }
.addr-table { width: 100%; border-collapse: collapse; }
.addr-table td { padding: 6px 8px; font-size: 0.85rem; border-bottom: 1px solid var(--border); }
.addr-table td:first-child { color: var(--muted); width: 90px; }
.addr-table td:last-child { font-family: 'SF Mono', 'Fira Code', monospace; }
.addr-table tr:last-child td { border-bottom: none; }
.addr-table .copy-btn { float: right; background: none; border: 1px solid var(--border); color: var(--muted); padding: 1px 7px; border-radius: 4px; font-size: 0.72rem; cursor: pointer; }
.addr-table .copy-btn:hover { color: var(--accent); border-color: var(--accent); }
.ip-row { margin-top: 12px; font-size: 0.8rem; color: var(--muted); }
.ip-row span { color: var(--text); font-family: 'SF Mono', 'Fira Code', monospace; }

.status-badge { display: inline-flex; align-items: center; gap: 8px; padding: 6px 14px; border-radius: 20px; font-size: 0.82rem; font-weight: 600; margin-bottom: 14px; background: rgba(107,114,128,0.15); color: var(--muted); border: 1px solid var(--border); }
.status-badge.active { background: rgba(52,211,153,0.1); color: var(--accent); border-color: rgba(52,211,153,0.3); }
.status-badge .led { width: 7px; height: 7px; border-radius: 50%; background: currentColor; }
.current-url { font-size: 0.83rem; color: var(--muted); word-break: break-all; margin-bottom: 4px; }
.current-url strong { color: var(--text); font-weight: 400; }

.url-row { display: flex; gap: 8px; margin-bottom: 12px; }
input[type="url"], input[type="text"], input[type="number"] {
  background: var(--bg); border: 1px solid var(--border); border-radius: 6px; color: var(--text);
  padding: 9px 12px; font-size: 0.88rem; width: 100%; outline: none; transition: border-color 0.2s;
}
input:focus { border-color: var(--accent2); }
.btn { padding: 9px 18px; border-radius: 6px; border: none; font-size: 0.88rem; font-weight: 600; cursor: pointer; white-space: nowrap; transition: opacity 0.15s; }
.btn:hover { opacity: 0.85; }
.btn-primary   { background: var(--accent);  color: #111; }
.btn-secondary { background: var(--border);  color: var(--text); }
.btn-danger    { background: rgba(248,113,113,0.15); color: var(--danger); border: 1px solid rgba(248,113,113,0.3); }
.action-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(100px, 1fr)); gap: 8px; }

.field { margin-bottom: 14px; }
.field label { display: block; font-size: 0.78rem; color: var(--muted); margin-bottom: 5px; }

.apps-table { width: 100%; border-collapse: collapse; margin-top: 16px; font-size: 0.85rem; }
.apps-table th { text-align: left; font-size: 0.7rem; font-weight: 600; text-transform: uppercase; letter-spacing: 0.5px; color: var(--muted); padding: 6px 8px; border-bottom: 1px solid var(--border); }
.apps-table td { padding: 8px; border-bottom: 1px solid var(--border); vertical-align: middle; }
.apps-table tr:last-child td { border-bottom: none; }
.apps-table .app-name { font-weight: 600; }
.apps-table .app-sub { color: var(--muted); font-size: 0.75rem; margin-top: 2px; }
.apps-table .app-err { color: var(--danger); font-size: 0.75rem; margin-top: 2px; }
.apps-table .app-note { color: #facc15; font-size: 0.75rem; margin-top: 2px; }
.mono { font-family: 'SF Mono', 'Fira Code', monospace; font-size: 0.92em; }
.btn:disabled { opacity: 0.35; cursor: not-allowed; }
.data-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; }
.data-grid select, .data-grid input[type=password] { width: 100%; background: var(--bg); color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 9px 12px; }
.data-grid small, .data-grid a { color: var(--muted); font-size: 0.74rem; }
.apps-table .btns { display: flex; flex-wrap: wrap; gap: 6px; }
.btn-sm { padding: 5px 10px; font-size: 0.76rem; }
.pill { display: inline-block; padding: 2px 9px; border-radius: 10px; font-size: 0.75rem; font-weight: 600; background: rgba(107,114,128,0.15); color: var(--muted); }
.pill.ok   { background: rgba(18,143,207,0.15); color: var(--accent2); }
.pill.warn { background: rgba(250,204,21,0.12); color: #facc15; }
.pill.bad  { background: rgba(248,113,113,0.15); color: var(--danger); }
.start-switch { display:grid; grid-template-columns:1fr 1fr; border:1px solid var(--border); border-radius:6px; overflow:hidden; }
.start-switch label { margin:0; cursor:pointer; }
.start-switch input { position:absolute; opacity:0; width:auto; }
.start-switch span { display:block; padding:9px; text-align:center; font-size:0.88rem; color:var(--muted); background:var(--bg); }
.start-switch input:checked + span { background:var(--accent); color:#fff; font-weight:600; }
.start-switch input:focus-visible + span { outline:2px solid var(--accent2); outline-offset:-2px; }
#start-app select { width: 100%; background: var(--bg); color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 9px 12px; }
.upload-row { display: grid; grid-template-columns: 2fr 1fr 110px auto; gap: 8px; align-items: end; }
.upload-row .field { margin-bottom: 0; }
input[type="file"] { color: var(--muted); font-size: 0.82rem; width: 100%; }
.log-box { background: var(--bg); border: 1px solid var(--border); border-radius: 6px; padding: 10px 12px; margin-top: 12px; max-height: 320px; overflow: auto; font: 0.75rem/1.45 'SF Mono', 'Fira Code', monospace; white-space: pre-wrap; word-break: break-all; color: var(--text); }
.muted { color: var(--muted); font-size: 0.82rem; }
.progress { height: 4px; background: var(--border); border-radius: 2px; margin-top: 10px; overflow: hidden; display: none; }
.progress > div { height: 100%; width: 0; background: var(--accent); transition: width 0.2s; }
@media (max-width: 700px) { .upload-row { grid-template-columns: 1fr; } }

#toast {
  position: fixed; bottom: 24px; left: 50%; transform: translateX(-50%) translateY(20px);
  background: #1a1a2e; border: 1px solid var(--accent); color: var(--accent); padding: 10px 24px;
  border-radius: 24px; font-size: 0.85rem; font-weight: 500; pointer-events: none; opacity: 0;
  transition: opacity 0.25s, transform 0.25s; z-index: 999;
}
#toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }
</style>
</head>
<body>

<header>
  <img src="/pke-logo.svg" alt="PKE" style="height:26px;width:auto;flex-shrink:0" onerror="this.style.display='none'">
  <div style="width:1px;height:22px;background:var(--border);flex-shrink:0"></div>
  <div class="dot" id="hdr-dot"></div>
  <h1>AVAkiOSC</h1>
  <span class="status-text" id="hdr-status">connecting…</span>
  <div class="spacer"></div>
  <span class="hostname" id="hdr-hostname"></span>
</header>

<main>

  <div class="card wide">
    <h2>Find this device on the network</h2>
    <table class="addr-table">
      <tbody>
        <tr><td>OSC (UDP)</td><td id="addr-osc">—</td></tr>
        <tr><td>UDP Text</td><td id="addr-udp">—</td></tr>
        <tr><td>Web Admin</td><td id="addr-web">—</td></tr>
      </tbody>
    </table>
    <div class="ip-row">IP addresses: <span id="ip-list">—</span></div>
  </div>

  <div class="card">
    <h2>Status</h2>
    <div class="status-badge" id="status-badge">
      <span class="led"></span>
      <span id="status-label">Inactive</span>
    </div>
    <p class="current-url">Home: <strong id="status-home">—</strong></p>
    <p class="current-url" style="margin-top:6px">Auto-reset: <strong id="status-reset">—</strong></p>
    <p class="current-url" style="margin-top:6px">Browser: <strong id="status-engine">—</strong></p>
  </div>

  <div class="card">
    <h2>Navigate</h2>
    <div class="url-row">
      <input type="url" id="nav-url" placeholder="https://…" autocomplete="off">
      <button class="btn btn-primary" onclick="sendNav()">Go</button>
    </div>
    <div class="action-grid">
      <button class="btn btn-secondary" onclick="cmd('reload')">Reload</button>
      <button class="btn btn-secondary" onclick="cmd('start')">Start</button>
      <button class="btn btn-secondary" onclick="cmd('restart')">Restart</button>
      <button class="btn btn-secondary" onclick="cmd('stop')">Stop</button>
      <button class="btn btn-danger"    onclick="cmd('clear')">Clear Cache</button>
    </div>
  </div>

  <div class="card">
    <h2>Settings</h2>
    <div class="field">
      <label>Load at start</label>
      <div class="start-switch">
        <label><input type="radio" name="start-mode" value="website" checked onchange="showStartMode()"><span>Website</span></label>
        <label><input type="radio" name="start-mode" value="app" onchange="showStartMode()"><span>App</span></label>
      </div>
    </div>
    <div class="field" id="start-website">
      <label>Website URL</label>
      <input type="url" id="cfg-start-url" placeholder="https://example.com">
    </div>
    <div id="start-app" hidden>
      <div class="field">
        <label>App</label>
        <select id="cfg-start-app" onchange="showStartPage()"></select>
      </div>
      <div class="field">
        <label>Page of the app</label>
        <input type="text" id="cfg-start-page" placeholder="/dashboard" autocomplete="off">
      </div>
      <p class="muted" id="start-app-hint" style="margin-bottom:12px"></p>
    </div>
    <div class="field">
      <label>Auto-reset timer (seconds, 0 = disabled)</label>
      <input type="number" id="cfg-reset-time" min="0" step="60">
    </div>
    <button class="btn btn-primary" style="width:100%" onclick="saveSettings()">Save &amp; restart service</button>
  </div>

  <div class="card">
    <h2>Screensaver</h2>
    <div class="field">
      <label>Enabled</label>
      <select id="cfg-screensaver-enabled">
        <option value="true">Enabled</option>
        <option value="false">Disabled</option>
      </select>
    </div>
    <div class="field">
      <label>Idle timeout (seconds)</label>
      <input type="number" id="cfg-screensaver-timeout" min="10" step="10">
    </div>
    <button class="btn btn-primary" style="width:100%" onclick="saveSettings()">Save &amp; restart service</button>
  </div>

  <div class="card">
    <h2>Display</h2>
    <div class="field">
      <label>Screen rotation</label>
      <select id="cfg-rotation">
        <option value="normal">Normal (0&deg;)</option>
        <option value="left">Left (90&deg; CCW)</option>
        <option value="right">Right (90&deg; CW)</option>
        <option value="inverted">Inverted (180&deg;)</option>
      </select>
    </div>
    <button class="btn btn-primary" style="width:100%" onclick="applyRotation()">Apply rotation</button>
  </div>

  <div class="card">
    <h2>Virtual Keyboard</h2>
    <div class="status-badge" id="kbd-badge">
      <span class="led"></span>
      <span id="kbd-label">Unknown</span>
    </div>
    <p class="current-url" style="margin-bottom:12px">Shows an on-screen keyboard automatically when a text field is focused in the kiosk browser.</p>
    <div class="action-grid">
      <button class="btn btn-primary" onclick="setKeyboard(true)">Enable</button>
      <button class="btn btn-secondary" onclick="setKeyboard(false)">Disable</button>
    </div>
  </div>

  <div class="card wide" id="apps-card">
    <h2>Apps: Node.js and Node-RED</h2>
    <div style="display:flex;flex-wrap:wrap;gap:12px;align-items:center;margin-bottom:6px">
      <div class="status-badge" id="apps-badge" style="margin-bottom:0">
        <span class="led"></span>
        <span id="apps-label">Unknown</span>
      </div>
      <span class="muted" id="apps-runtime">Runtime: —</span>
      <div class="spacer" style="flex:1"></div>
      <button class="btn btn-secondary btn-sm" id="apps-runtime-btn" style="display:none" onclick="installRuntime()">Install Node.js runtime</button>
      <button class="btn btn-primary btn-sm" id="apps-enable-btn" onclick="setAppsEnabled(true)">Enable</button>
      <button class="btn btn-secondary btn-sm" id="apps-disable-btn" onclick="setAppsEnabled(false)">Disable</button>
    </div>
    <p class="current-url" style="margin:10px 0 14px">Upload Node-RED flows (.json), a Node.js project or Node-RED user folder (.zip, .tgz, .tar.xz ...), a package or backup of BrightSign Pack (.zip), or a script (.js). AVAkiOSC installs the modules, runs the app with <span class="mono">PORT</span> set and finds its page. Uploading an existing name replaces that app.</p>
    <pre class="log-box" id="apps-runtime-log" style="display:none"></pre>

    <div id="apps-body" style="display:none">
      <div class="upload-row">
        <div class="field">
          <label>App or flows</label>
          <input type="file" id="app-file" accept=".json,.zip,.js,.cjs,.mjs,.tar,.tgz,.gz,.txz,.xz,.tbz2,.bz2" onchange="clearOther('app-folder')">
          <label style="margin-top:8px">or a whole folder: project, Node-RED folder, package</label>
          <input type="file" id="app-folder" webkitdirectory onchange="clearOther('app-file')">
        </div>
        <div class="field">
          <label>Name (optional)</label>
          <input type="text" id="app-name" placeholder="my-app" autocomplete="off">
        </div>
        <div class="field">
          <label>Port (optional)</label>
          <input type="number" id="app-port" min="1024" max="65535" placeholder="auto">
        </div>
        <button class="btn btn-primary" id="app-upload-btn" onclick="uploadApp()">Upload</button>
      </div>
      <div class="progress" id="app-progress"><div></div></div>

      <table class="apps-table">
        <thead><tr><th>App</th><th>Port</th><th>State</th><th>Autostart</th><th>Actions</th></tr></thead>
        <tbody id="apps-rows"><tr><td colspan="5" class="muted">No apps uploaded yet.</td></tr></tbody>
      </table>

      <form id="app-data-wrap" style="display:none;margin-top:16px" onsubmit="saveData();return false">
        <div style="display:flex;align-items:center;gap:8px;margin-bottom:10px">
          <span class="muted">Data: <strong id="app-data-name" style="color:var(--text)"></strong></span>
          <div style="flex:1"></div>
          <button type="button" class="btn btn-secondary btn-sm" onclick="closeData()">Close</button>
        </div>
        <div class="data-grid" id="app-inputs"></div>
        <div class="data-grid">
          <div class="field"><label>Add a variable (process.env)</label><input type="text" id="new-name" placeholder="NAME" autocomplete="off"></div>
          <div class="field"><label>Its value</label><input type="text" id="new-value" autocomplete="off"></div>
          <div class="field"><label>Page on the kiosk</label><input type="text" id="app-page" autocomplete="off"></div>
        </div>
        <button class="btn btn-primary btn-sm">Save</button>
        <table class="apps-table"><thead><tr><th>Output</th><th>Value</th></tr></thead><tbody id="app-outputs"></tbody></table>
      </form>

      <div id="app-log-wrap" style="display:none">
        <div style="display:flex;align-items:center;gap:8px;margin-top:16px">
          <span class="muted">Log: <strong id="app-log-name" style="color:var(--text)"></strong></span>
          <div style="flex:1"></div>
          <button class="btn btn-secondary btn-sm" onclick="loadLog()">Refresh</button>
          <button class="btn btn-secondary btn-sm" onclick="closeLog()">Close</button>
        </div>
        <pre class="log-box" id="app-log"></pre>
      </div>
    </div>
  </div>

</main>

<div id="toast"></div>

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

  async function refresh() {
    try {
      const s = await apiFetch('GET', '/api/status')
      $('hdr-hostname').textContent = s.hostname || ''
      $('hdr-status').textContent = s.active ? 'Active' : 'Inactive'
      $('hdr-dot').className = 'dot' + (s.active ? ' active' : '')

      $('addr-osc').textContent = `${s.hostname}:${s.osc_port}`
      $('addr-udp').textContent = `${s.hostname}:${s.udp_text_port}`
      $('addr-web').textContent = `http://${s.hostname}:${s.web_port}`
      $('ip-list').textContent = (s.ip_addresses && s.ip_addresses.length) ? s.ip_addresses.join(', ') : '—'

      const badge = $('status-badge')
      badge.className = 'status-badge' + (s.active ? ' active' : '')
      $('status-label').textContent = s.active ? 'Active' : 'Inactive'
      $('status-home').textContent = s.home || '—'
      $('status-reset').textContent = s.reset_time > 0 ? `${s.reset_time}s` : 'disabled'
      const engine = s.browser_engine === 'wpe' ? 'WPE WebKit (DRM/KMS)' : 'Chromium'
      $('status-engine').textContent = s.browser_profile ? `${engine} · ${s.browser_profile}` : engine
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
      $('cfg-screensaver-enabled').value = (c.screensaver_enabled !== false) ? 'true' : 'false'
      $('cfg-screensaver-timeout').value = c.screensaver_timeout != null ? c.screensaver_timeout : 120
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
    if (chosen && !names.includes(chosen)) names.unshift(chosen)
    const html = names.map(n => `<option value="${esc(n)}">${esc(n)}${appsState.apps.some(a => a.name === n) ? '' : ' (deleted)'}</option>`).join('')
    if (select.dataset.html !== html || !select.options.length) {
      select.innerHTML = select.dataset.html = html
      if (chosen) select.value = chosen
    }
    $('start-app-hint').textContent = !appsState.enabled ? 'Apps are switched off. Switch them on in the Apps card.'
      : !names.length ? 'Upload an app in the Apps card first.'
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
    await apiFetch('POST', '/api/command', { cmd: 'goto', params: { url } })
    toast('Navigating…')
    $('nav-url').value = ''
    setTimeout(refresh, 600)
  }

  async function cmd(name) {
    await apiFetch('POST', '/api/command', { cmd: name })
    toast(name + '…')
    setTimeout(refresh, 600)
  }

  async function saveSettings() {
    try {
      await apiFetch('POST', '/api/config', {
        ...readStart(),
        reset_time: parseInt($('cfg-reset-time').value, 10) || 0,
        screensaver_enabled: $('cfg-screensaver-enabled').value === 'true',
        screensaver_timeout: parseInt($('cfg-screensaver-timeout').value, 10) || 120
      })
      toast('Settings saved, restarting service…')
      setTimeout(() => { refresh(); loadSettings() }, 1500)
    } catch (e) {
      toast('Save failed: ' + e.message)
    }
  }

  async function applyRotation() {
    const rotation = $('cfg-rotation').value
    try {
      const r = await apiFetch('POST', '/api/screen', { rotation })
      toast(r.warning || 'Rotation applied')
    } catch (e) {
      toast('Failed: ' + e.message)
    }
  }

  async function loadKeyboard() {
    try {
      const k = await apiFetch('GET', '/api/keyboard')
      $('kbd-badge').className = 'status-badge' + (k.enabled ? ' active' : '')
      $('kbd-label').textContent = k.available === false ? 'Not available (WPE engine)' : k.enabled ? 'Enabled' : 'Disabled'
      document.querySelectorAll('#kbd-badge ~ .action-grid .btn').forEach(b => { b.disabled = k.available === false })
    } catch (e) { /* ignore */ }
  }

  async function setKeyboard(enabled) {
    try {
      await apiFetch('POST', '/api/keyboard', { enabled })
      toast(enabled ? 'Virtual keyboard enabled' : 'Virtual keyboard disabled')
      loadKeyboard()
    } catch (e) {
      toast('Failed: ' + e.message)
    }
  }

  function esc(v) {
    return String(v == null ? '' : v).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))
  }

  let appsState = null
  let logApp = null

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

  function renderApps() {
    const d = appsState
    if (!d) return
    const rt = d.runtime
    $('apps-badge').className = 'status-badge' + (d.enabled ? ' active' : '')
    $('apps-label').textContent = d.enabled ? 'Enabled' : 'Disabled'
    $('apps-runtime').textContent = rt.installing ? 'Runtime: installing Node.js…'
      : rt.installed ? `Runtime: Node.js ${rt.node_version} · npm ${rt.npm_version || '?'}`
      : 'Runtime: Node.js not installed'
    const rtBtn = $('apps-runtime-btn')
    rtBtn.style.display = (!rt.installed || rt.install_failed) && !rt.installing ? '' : 'none'
    rtBtn.textContent = rt.install_failed ? 'Retry Node.js install' : 'Install Node.js runtime'
    const rtLog = $('apps-runtime-log')
    rtLog.style.display = rt.log ? '' : 'none'
    rtLog.textContent = rt.log || ''
    $('apps-enable-btn').disabled = d.enabled
    $('apps-disable-btn').disabled = !d.enabled
    $('apps-body').style.display = d.enabled ? '' : 'none'
    $('app-upload-btn').disabled = !rt.installed

    const rows = d.apps.map(a => {
      const n = esc(a.name)
      const running = ['active', 'activating', 'auto-restart'].includes(a.state)
      const ready = a.status === 'ready'
      const sub = [a.kind === 'node-red' ? 'Node-RED' : '', a.version ? 'v' + a.version : '', a.description || ''].filter(Boolean).join(' · ')
      return `<tr>
        <td><div class="app-name">${n}</div>${sub ? `<div class="app-sub">${esc(sub)}</div>` : ''}${a.error ? `<div class="app-err">${esc(a.error)}</div>` : ''}${a.note ? `<div class="app-note">${esc(a.note)}</div>` : ''}${ready && !a.url ? '<div class="app-note">No page found. To show the app on the kiosk, enter its page under Data or in the Settings.</div>' : ''}</td>
        <td class="mono">${esc(a.port)}</td>
        <td>${appStatePill(a)}</td>
        <td><input type="checkbox" ${a.autostart ? 'checked' : ''} onchange="appAction('${n}', 'autostart', {enabled: this.checked})"></td>
        <td><div class="btns">
          <button class="btn btn-primary btn-sm" ${running && a.url ? '' : 'disabled'} onclick="appAction('${n}', 'show')">Show in kiosk</button>
          ${running
            ? `<button class="btn btn-secondary btn-sm" onclick="appAction('${n}', 'stop')">Stop</button>`
            : `<button class="btn btn-secondary btn-sm" ${ready ? '' : 'disabled'} onclick="appAction('${n}', 'start')">Start</button>`}
          <button class="btn btn-secondary btn-sm" ${ready ? '' : 'disabled'} onclick="appAction('${n}', 'restart')">Restart</button>
          <button class="btn btn-secondary btn-sm" onclick="openLog('${n}')">Log</button>
          <button class="btn btn-secondary btn-sm" onclick="openData('${n}')">Data</button>
          <button class="btn btn-secondary btn-sm" ${ready && a.url ? '' : 'disabled'} onclick="setAppHome('${n}')">Load at start</button>
          <button class="btn btn-secondary btn-sm" ${a.status === 'installing' ? 'disabled' : ''} onclick="appAction('${n}', 'reinstall')">Reinstall</button>
          <button class="btn btn-danger btn-sm" ${a.status === 'installing' ? 'disabled' : ''} onclick="deleteApp('${n}')">Delete</button>
        </div></td>
      </tr>`
    })
    $('apps-rows').innerHTML = rows.length ? rows.join('') : '<tr><td colspan="5" class="muted">No apps uploaded yet.</td></tr>'
  }

  async function loadApps() {
    try {
      appsState = await apiFetch('GET', '/api/apps')
      renderApps()
      renderStartApps()
      if (logApp) loadLog()
      if (dataApp) loadOutputs()
    } catch (e) { /* ignore */ }
  }

  async function setAppsEnabled(enabled) {
    try {
      await apiFetch('POST', '/api/apps/enabled', { enabled })
      toast(enabled ? 'Node.js apps enabled' : 'Node.js apps disabled, all apps stopped')
    } catch (e) { toast('Failed: ' + e.message) }
    loadApps()
  }

  async function installRuntime() {
    try {
      await apiFetch('POST', '/api/apps/runtime')
      toast('Downloading Node.js…')
    } catch (e) { toast('Failed: ' + e.message) }
    loadApps()
  }

  async function appAction(name, action, body) {
    try {
      await apiFetch('POST', `/api/apps/${encodeURIComponent(name)}/${action}`, body || {})
      toast(`${name}: ${action === 'show' ? 'showing in kiosk' : action === 'autostart' ? 'autostart saved' : action + ' ok'}`)
    } catch (e) { toast(`${name}: ${e.message}`) }
    loadApps()
  }

  async function setAppHome(name) {
    const { url } = appsState.apps.find(a => a.name === name)
    if (!confirm(`Load ${url} at every start, and restart the kiosk now?`)) return
    await appAction(name, 'home')
    loadSettings()
  }

  async function deleteApp(name) {
    if (!confirm(`Delete ${name}? This stops it and removes its files.`)) return
    try {
      await apiFetch('DELETE', `/api/apps/${encodeURIComponent(name)}`)
      toast(`${name} deleted`)
      if (logApp === name) closeLog()
      if (dataApp === name) closeData()
    } catch (e) { toast(`${name}: ${e.message}`) }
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
    // Packages of BrightSign Pack are not installed, they need theirs.
    const skipsModules = has('package.json') && !has('brightsign-start.js')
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

  function uploadApp() {
    const folder = [...$('app-folder').files]
    const file = $('app-file').files[0] || (folder.length && packFolder(folder))
    if (!file) { toast('Choose a file or a folder first'); return }
    const form = new FormData()
    form.append('file', file)
    form.append('name', $('app-name').value.trim())
    form.append('port', $('app-port').value.trim())
    const bar = $('app-progress'), btn = $('app-upload-btn')
    bar.style.display = 'block'
    bar.firstElementChild.style.width = '0'
    btn.disabled = true
    const xhr = new XMLHttpRequest()
    xhr.open('POST', '/api/apps')
    xhr.upload.onprogress = e => { if (e.lengthComputable) bar.firstElementChild.style.width = (100 * e.loaded / e.total) + '%' }
    xhr.onloadend = () => {
      bar.style.display = 'none'
      btn.disabled = false
      let data = {}
      try { data = JSON.parse(xhr.responseText) } catch (e) { /* ignore */ }
      if (xhr.status === 200 && data.ok) {
        toast(`${data.name} ${data.replaced ? 'replaced' : 'uploaded'} on port ${data.port}, installing…`)
        $('app-file').value = ''
        $('app-folder').value = ''
        $('app-name').value = ''
        $('app-port').value = ''
        openLog(data.name)
      } else {
        toast('Upload failed: ' + (data.error || `HTTP ${xhr.status || 'connection lost'}`))
      }
      loadApps()
    }
    xhr.send(form)
  }

  function inputField (i) {
    const attributes = Object.entries(i.attributes || {}).map(([k, v]) => v === true ? k : v === false ? '' : `${k}="${esc(v)}"`).join(' ')
    const common = `data-input="${esc(i.name)}" data-type="${esc(i.type)}" data-old="${esc(i.value || '')}"`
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

  let dataApp = null

  function openData(name) {
    dataApp = name
    $('app-data-name').textContent = name
    $('app-data-wrap').style.display = ''
    loadData()
  }

  function closeData() {
    dataApp = null
    $('app-data-wrap').style.display = 'none'
  }

  async function loadData() {
    try {
      const d = await apiFetch('GET', `/api/apps/${encodeURIComponent(dataApp)}/data`)
      $('app-inputs').innerHTML = d.inputs.map(inputField).join('') || '<span class="muted">This app does not ask for any inputs.</span>'
      $('new-name').value = $('new-value').value = ''
      $('app-page').value = $('app-page').dataset.old = d.page
      $('app-page').placeholder = d.found_page || 'none found, such as /dashboard'
      renderOutputs(d.outputs)
    } catch (e) { toast(e.message); closeData() }
  }

  function renderOutputs(outputs) {
    const text = v => v === undefined ? '—' : typeof v === 'string' ? v : JSON.stringify(v)
    $('app-outputs').innerHTML = outputs.map(o => `<tr><td>${esc(o.label)}</td><td class="mono">${esc(text(o.value))}</td></tr>`).join('') || '<tr><td colspan="2" class="muted">None yet.</td></tr>'
  }

  async function loadOutputs() {
    try { renderOutputs((await apiFetch('GET', `/api/apps/${encodeURIComponent(dataApp)}/data`)).outputs) } catch (e) { /* ignore */ }
  }

  async function saveData() {
    const fields = [...document.querySelectorAll('#app-inputs [data-input]')].filter(f => f.value !== f.dataset.old)
    const inputs = fields.map(f => ({ name: f.dataset.input, value: f.value, type: f.dataset.type }))
    if ($('new-name').value.trim()) inputs.push({ name: $('new-name').value.trim(), value: $('new-value').value })
    const base = `/api/apps/${encodeURIComponent(dataApp)}/`
    try {
      if ($('app-page').value !== $('app-page').dataset.old) await apiFetch('POST', base + 'page', { page: $('app-page').value })
      if (inputs.length) await apiFetch('POST', base + 'inputs', { inputs })
      toast('Saved')
      loadData()
    } catch (e) { toast(e.message) }
  }

  async function removeInput(input) {
    try {
      await apiFetch('POST', `/api/apps/${encodeURIComponent(dataApp)}/inputs`, { inputs: [{ name: input, remove: true }] })
      loadData()
    } catch (e) { toast(e.message) }
  }

  function openLog(name) {
    logApp = name
    $('app-log-name').textContent = name
    $('app-log-wrap').style.display = ''
    loadLog()
  }

  function closeLog() {
    logApp = null
    $('app-log-wrap').style.display = 'none'
  }

  async function loadLog() {
    if (!logApp) return
    try {
      const r = await apiFetch('GET', `/api/apps/${encodeURIComponent(logApp)}/log`)
      const box = $('app-log')
      const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 20
      box.textContent = r.log
      if (atBottom) box.scrollTop = box.scrollHeight
    } catch (e) { $('app-log').textContent = e.message }
  }

  function toast(msg) {
    const el = $('toast')
    el.textContent = msg
    el.classList.add('show')
    clearTimeout(el._t)
    el._t = setTimeout(() => el.classList.remove('show'), 2500)
  }

  refresh()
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


@app.route('/pke-logo.svg')
@require_auth
def logo():
    if not os.path.isfile(LOGO_FILE):
        return '', 404
    with open(LOGO_FILE, 'rb') as f:
        return Response(f.read(), mimetype='image/svg+xml')


@app.route('/api/status')
@require_auth
def status():
    cfg = read_config()
    safe = {k: v for k, v in cfg.items() if k not in ('web_pass', 'hmac_secret')}
    safe['hostname'] = socket.gethostname()
    safe['ip_addresses'] = get_ip_addresses()
    safe['active'] = is_chrome_active(cfg)
    safe['home'] = nodeapps.home_url(cfg)
    return jsonify(safe)


@app.route('/api/command', methods=['POST'])
@require_auth
def command():
    body = request.get_json(force=True, silent=True) or {}
    cmd = body.get('cmd')
    if not isinstance(cmd, str):
        return jsonify({'error': 'cmd must be a string'}), 400
    params = body.get('params') or {}
    args = [params['url']] if cmd in ('start', 'restart', 'goto') and params.get('url') else []
    send_osc(cmd, *args)
    return jsonify({'ok': True})


def set_home(cfg, body, force=False):
    """Changes what loads at the start. An app has to have a page, and starts at boot from now on."""
    home = {key: body.get(key, cfg.get(key, default))
            for key, default in (('start_mode', 'website'), ('start_app', ''), ('start_url', ''))}
    if home['start_mode'] not in ('website', 'app'):
        raise nodeapps.AppError('start_mode must be website or app')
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
        if node_apps_enabled():
            try:
                nodeapps.start(name)
            except nodeapps.AppError:
                pass  # still being installed, starts afterwards
    cfg.update(home)


@app.route('/api/config', methods=['POST'])
@require_auth
def update_config():
    body = request.get_json(force=True, silent=True) or {}
    for key, minimum in (('reset_time', 0), ('screensaver_timeout', 10)):
        if key in body and (type(body[key]) is not int or body[key] < minimum):
            return jsonify({'error': f'{key} must be a whole number of at least {minimum}'}), 400
    if not isinstance(body.get('screensaver_enabled', True), bool):
        return jsonify({'error': 'screensaver_enabled must be a boolean'}), 400
    cfg = read_config()
    set_home(cfg, body)
    for key in ('reset_time', 'screensaver_enabled', 'screensaver_timeout'):
        if key in body:
            cfg[key] = body[key]
    write_config(cfg)
    restart_avakiosc_service()
    return jsonify({'ok': True})


@app.route('/api/screen', methods=['GET'])
@require_auth
def get_screen():
    cfg = read_config()
    return jsonify({
        'rotation': cfg.get('screen_rotation', 'normal'),
        'output': get_xrandr_output()
    })


@app.route('/api/screen', methods=['POST'])
@require_auth
def set_screen():
    body = request.get_json(force=True, silent=True) or {}
    rotation = body.get('rotation')
    if rotation not in VALID_ROTATIONS:
        return jsonify({'error': f'rotation must be one of {sorted(VALID_ROTATIONS)}'}), 400
    cfg = read_config()
    cfg['screen_rotation'] = rotation
    write_config(cfg)
    if is_wpe(cfg):
        # WPE takes the rotation as a DRM platform parameter at launch: restart the browser
        restart_avakiosc_service()
        return jsonify({'ok': True, 'warning': 'Rotation saved, restarting the browser'})
    try:
        apply_rotation(rotation)
    except Exception as e:
        return jsonify({'ok': True, 'warning': f'Saved, but live apply failed: {e}'})
    return jsonify({'ok': True})


@app.route('/api/keyboard', methods=['GET'])
@require_auth
def get_keyboard():
    cfg = read_config()
    return jsonify({
        'available': not is_wpe(cfg),
        'enabled': cfg.get('virtual_keyboard', True) and not is_wpe(cfg),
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
    if is_wpe(cfg):
        return jsonify({'error': 'The on-screen keyboard needs X11; not available with the WPE browser engine'}), 400
    cfg['virtual_keyboard'] = enabled
    write_config(cfg)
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
        'apps': nodeapps.list_apps(),
    })


@app.route('/api/apps/enabled', methods=['POST'])
@require_auth
def apps_set_enabled():
    body = request.get_json(force=True, silent=True) or {}
    enabled = body.get('enabled')
    if not isinstance(enabled, bool):
        return jsonify({'error': 'enabled must be a boolean'}), 400
    cfg = read_config()
    cfg['node_apps_enabled'] = enabled
    write_config(cfg)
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
                                     port=int(port) if port else None)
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
        send_osc('goto', nodeapps.url(name))
    elif action == 'home':
        cfg = read_config()
        set_home(cfg, {'start_mode': 'app', 'start_app': name}, force=True)
        write_config(cfg)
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
    app.run(host=cfg.get('web_bind', '0.0.0.0'), port=cfg.get('web_port', 8080))
