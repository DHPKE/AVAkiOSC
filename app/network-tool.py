#!/usr/bin/python3 -I
"""IPv4 settings of a kiosk, for the WebAdmin. Installed as /usr/local/sbin/avakiosc-network, runs as root through sudo.

  avakiosc-network show                                       the settings as JSON
  avakiosc-network try <device> auto                          DHCP
  avakiosc-network try <device> manual <address>/<prefix> [<gateway> [<dns>,<dns>]]
  avakiosc-network keep                                       makes what is being tried permanent
  avakiosc-network undo                                       back to the settings from before

A mistake must not cut the kiosk off for good. So new settings are only tried: without "keep" the old ones
return after TRIAL_SECONDS, and after a restart too, because until then nothing outside of /run is changed.

Knows systemd-networkd (also below netplan), NetworkManager and /etc/network/interfaces.
"""

import fcntl
import glob
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import time

TRIAL_SECONDS = 180
RUN_DIR = '/run/avakiosc-network'
TRIAL_FILE = f'{RUN_DIR}/trial.json'
DEVICE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,14}')
NOT_A_CARD = re.compile(r'(lo$|docker|virbr|br-|veth|tun|tap|wg|tailscale|sit|bond\d+$|dummy)')


class Refused(Exception):
    """The reason is for the user"""


def run(*command, check=True, timeout=60):
    try:
        r = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Refused(f'{command[0]}: {e}') from e
    if check and r.returncode:
        raise Refused(f'{" ".join(command[:3])}: {(r.stderr or r.stdout).strip() or r.returncode}')
    return r.stdout if r.returncode == 0 else ''


def read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ''


def write(path, text, mode=0o644):
    """In one step, so that a power cut leaves either the old or the new file"""
    path = os.path.realpath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(os.open(f'{path}.avk-new', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(f'{path}.avk-new', mode)
    os.replace(f'{path}.avk-new', path)


def remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def is_active(unit):
    return run('systemctl', 'is-active', unit, check=False).strip() == 'active'


def split_address(text):
    address, _, prefix = str(text or '').partition('/')
    return address, prefix


# ── systemd-networkd, also below netplan ──────────────────────────────────────

class Networkd:
    """A file for one device that sorts before all others wins as a whole, so theirs stay as they are."""
    name = 'systemd-networkd'
    TRIAL = '/run/systemd/network/04-avakiosc-trial.network'

    def __init__(self, device):
        self.device = device
        self.kept = f'/etc/systemd/network/05-avakiosc-{device}.network'

    @classmethod
    def manages(cls, device):
        if not shutil.which('networkctl') or not is_active('systemd-networkd'):
            return False
        return bool(cls(device).status().get('NetworkFile'))

    def status(self):
        try:
            return json.loads(run('networkctl', 'status', self.device, '--json=short', '--no-pager', check=False) or '{}')
        except ValueError:
            return {}

    def old_text(self):
        # netplan lets only root read its files
        file = self.status().get('NetworkFile', '')
        try:
            with open(file) as f:
                return f.read()
        except OSError as e:
            raise Refused(f'{file or self.device}: {e.strerror}') from e

    def settings(self):
        status = self.status()
        lines = self.sections(self.old_text())
        network = [line for name, content in lines if name == 'Network' for line in content]
        value = lambda key: [line.partition('=')[2].strip() for line in network if line.partition('=')[0].strip() == key]
        is_auto = (value('DHCP') or ['no'])[-1].lower() in ('yes', 'true', '1', 'on', 'ipv4', 'both', 'v4')
        static = value('Address') + [line.partition('=')[2].strip() for name, content in lines if name == 'Address'
                                     for line in content if line.startswith('Address')]
        address, prefix = split_address(next((a for a in static if ':' not in a), ''))
        servers = [d for v in value('DNS') for d in v.split() if ':' not in d]
        if is_auto:
            servers = ['.'.join(map(str, d['Address'])) for d in status.get('DNS', []) if d.get('Family') == 2]
        return {'mode': 'auto' if is_auto else 'manual', 'address': address, 'prefix': prefix,
                'gateway': next((g for g in value('Gateway') if ':' not in g), ''), 'dns': servers}

    @staticmethod
    def sections(text):
        """[(name, lines)], because a file can have several sections of the same name"""
        result = []
        for line in map(str.strip, text.splitlines()):
            if re.fullmatch(r'\[\w+\]', line):
                result.append((line[1:-1], []))
            elif line and line[0] not in '#;' and result:
                result[-1][1].append(line)
        return result

    def text(self, new, old_text):
        """The settings from before, with other IPv4 settings: IPv6 and the rest stay"""
        network, others = [], []
        for name, lines in self.sections(old_text):
            if name == 'Network':
                network += [line for line in lines if line.partition('=')[0].strip() != 'DHCP'
                            and (line.partition('=')[0].strip() not in ('Address', 'Gateway', 'DNS') or ':' in line)]
            elif name == 'Address':
                if any(':' in line for line in lines):
                    others.append((name, lines))
            elif name == 'Route':
                target = ''.join(line.partition('=')[2].strip() for line in lines if line.startswith('Destination'))
                is_ipv6 = any(':' in line for line in lines)
                if is_ipv6 or target not in ('', '0.0.0.0/0'):   # the default route is the gateway
                    others.append((name, lines))
            elif name != 'Match':
                others.append((name, lines))
        old_dhcp = ''.join(re.findall(r'^\s*DHCP\s*=\s*(\S+)', old_text, re.M)[-1:]).lower()
        if new['mode'] == 'auto':
            network.append('DHCP=yes')
        else:
            network.append('DHCP=ipv6' if old_dhcp in ('yes', 'true', '1', 'on', 'both', 'ipv6', 'v6') else 'DHCP=no')
            network.append(f"Address={new['address']}/{new['prefix']}")
            if new['gateway']:
                network.append(f"Gateway={new['gateway']}")
            network += [f'DNS={server}' for server in new['dns']]
        parts = [('Match', [f'Name={self.device}']), ('Network', network), *others]
        return ('# From the web admin of AVAkiOSC (Network, IP settings). Comes before the files of netplan and others:\n'
                '# delete this one to use those again.\n'
                + '\n'.join('\n'.join([f'[{name}]', *lines, '']) for name, lines in parts))

    def prepare(self, new):
        return {'text': self.text(new, self.old_text())}

    def reload(self):
        run('networkctl', 'reload')
        run('networkctl', 'reconfigure', self.device)

    def apply(self, trial):
        write(self.TRIAL, trial['text'])
        self.reload()

    def keep(self, trial):
        # The file of the trial says the same and goes with the next restart: the connection is left alone
        write(self.kept, trial['text'])

    def undo(self, trial):
        remove(self.TRIAL)
        self.reload()


# ── NetworkManager ────────────────────────────────────────────────────────────

class NetworkManager:
    name = 'NetworkManager'
    KEYS = ('ipv4.method', 'ipv4.addresses', 'ipv4.gateway', 'ipv4.dns')

    def __init__(self, device):
        self.device = device

    @classmethod
    def manages(cls, device):
        return bool(shutil.which('nmcli')) and is_active('NetworkManager') and bool(cls(device).connection())

    def connection(self):
        uuid = run('nmcli', '-g', 'GENERAL.CON-UUID', 'device', 'show', self.device, check=False).strip()
        return '' if uuid == '--' else uuid

    def values(self):
        out = run('nmcli', '-e', 'no', '-t', '-f', 'ipv4', 'connection', 'show', self.connection())
        found = dict(line.split(':', 1) for line in out.splitlines() if ':' in line)
        return {key: found.get(key, '').strip().replace('--', '') for key in self.KEYS}

    def settings(self):
        values = self.values()
        address, prefix = split_address(values['ipv4.addresses'].split(',')[0].strip())
        is_auto = values['ipv4.method'] != 'manual'
        servers = run('nmcli', '-g', 'IP4.DNS', 'device', 'show', self.device, check=False) if is_auto else values['ipv4.dns']
        return {'mode': 'auto' if is_auto else 'manual', 'address': address, 'prefix': prefix,
                'gateway': values['ipv4.gateway'], 'dns': [d for d in re.split(r'[\s,|]+', servers) if d]}

    def prepare(self, new):
        is_auto = new['mode'] == 'auto'
        values = ('auto', '', '', '') if is_auto else \
            ('manual', f"{new['address']}/{new['prefix']}", new['gateway'], ','.join(new['dns']))
        return {'uuid': self.connection(), 'new': dict(zip(self.KEYS, values)), 'old': self.values()}

    def modify(self, uuid, values, *options):
        run('nmcli', 'connection', 'modify', *options, uuid, *[part for pair in values.items() for part in pair])

    def apply(self, trial):
        self.modify(trial['uuid'], trial['new'], '--temporary')   # only in /run
        run('nmcli', '-w', '45', 'connection', 'up', trial['uuid'], 'ifname', self.device)

    def keep(self, trial):
        self.modify(trial['uuid'], trial['new'])   # it is up already

    def undo(self, trial):
        self.modify(trial['uuid'], trial['old'], '--temporary')   # like the trial: the disk has them already
        run('nmcli', '-w', '45', 'connection', 'up', trial['uuid'], 'ifname', self.device)


# ── /etc/network/interfaces ───────────────────────────────────────────────────

class Interfaces:
    name = '/etc/network/interfaces'
    TRIAL = f'{RUN_DIR}/interfaces'
    BEFORE = f'{RUN_DIR}/interfaces-before'
    START = re.compile(r'(iface|auto|allow-\S+|mapping|source|source-directory|rename|no-auto-down|no-scripts|template)\s')
    OURS = re.compile(r'(address|netmask|gateway|broadcast|network|dns-\S+)\s')

    def __init__(self, device):
        self.device = device

    @classmethod
    def manages(cls, device):
        return bool(shutil.which('ifup')) and bool(cls(device).find()[0])

    def find(self):
        """(file, first line, line after the last) of "iface <device> inet ..." """
        files = ['/etc/network/interfaces']
        for pattern in re.findall(r'^\s*source\s+(\S+)', read(files[0]), re.M):
            files += sorted(glob.glob(os.path.join('/etc/network', pattern)))
        for folder in re.findall(r'^\s*source-directory\s+(\S+)', read(files[0]), re.M):
            files += sorted(glob.glob(os.path.join('/etc/network', folder, '*')))
        for file in files:
            lines = read(file).splitlines()
            for start, line in enumerate(lines):
                if re.match(rf'\s*iface\s+{re.escape(self.device)}\s+inet\s', line + ' '):
                    end = start + 1
                    while end < len(lines) and not self.START.match(lines[end].strip() + ' '):
                        end += 1
                    return file, start, end
        return None, 0, 0

    def stanza(self):
        file, start, end = self.find()
        return read(file).splitlines()[start:end] if file else []

    def settings(self):
        trial = get_trial() or {}
        is_tried = trial.get('device') == self.device and trial.get('is_applied')
        lines = trial['data']['stanza'] if is_tried else self.stanza()   # the file only changes with "keep"
        options = dict((line.split(None, 1) + [''])[:2] for line in map(str.strip, lines[1:]) if line and line[0] != '#')
        address, prefix = split_address(options.get('address'))
        if address and not prefix:
            prefix = str(ipaddress.ip_network(f"0.0.0.0/{options.get('netmask') or '24'}").prefixlen)
        is_auto = lines[0].split()[3] != 'static'
        servers = re.findall(r'^nameserver\s+(\d+\.\S+)', read('/etc/resolv.conf'), re.M)
        return {'mode': 'auto' if is_auto else 'manual', 'address': address, 'prefix': prefix,
                'gateway': options.get('gateway', ''), 'dns': servers if is_auto else options.get('dns-nameservers', '').split() or servers}

    def prepare(self, new):
        old = self.stanza()
        lines = [f"iface {self.device} inet {'dhcp' if new['mode'] == 'auto' else 'static'}"]
        if new['mode'] == 'manual':
            lines.append(f"    address {new['address']}/{new['prefix']}")
            if new['gateway']:
                lines.append(f"    gateway {new['gateway']}")
            if new['dns']:
                lines.append(f"    dns-nameservers {' '.join(new['dns'])}")
        # the rest stays, such as the password of a wireless network
        lines += [line for line in old[1:] if not self.OURS.match(line.strip() + ' ')]
        return {'stanza': lines, 'old': old, 'dns': new['dns']}

    def switch(self, before, after):
        write(self.BEFORE, '\n'.join(before) + '\n', 0o600)
        write(self.TRIAL, '\n'.join(after) + '\n', 0o600)
        run('ifdown', '--force', '-i', self.BEFORE, self.device, check=False)
        run('ip', '-4', 'address', 'flush', 'dev', self.device, 'scope', 'global', check=False)
        run('ifup', '--force', '-i', self.TRIAL, self.device)

    def apply(self, trial):
        self.switch(trial['old'], trial['stanza'])

    def keep(self, trial):
        file, start, end = self.find()
        if not file:
            raise Refused(f'{self.device} is not in /etc/network/interfaces any more')
        lines = read(file).splitlines()
        write(file, '\n'.join(lines[:start] + trial['stanza'] + lines[end:]) + '\n', os.stat(file).st_mode & 0o777)
        # with resolvconf, dns-nameservers is enough; a link belongs to another program
        if trial['dns'] and not shutil.which('resolvconf') and not os.path.islink('/etc/resolv.conf'):
            write('/etc/resolv.conf', ''.join(f'nameserver {server}\n' for server in trial['dns']))

    def undo(self, trial):
        self.switch(trial['stanza'], trial['old'])


# ── Commands ──────────────────────────────────────────────────────────────────

BACKENDS = (NetworkManager, Networkd, Interfaces)


def find_backend(device):
    return next((backend(device) for backend in BACKENDS if backend.manages(device)), None)


def get_devices():
    return sorted(d for d in os.listdir('/sys/class/net') if DEVICE.fullmatch(d) and not NOT_A_CARD.match(d))


def live(device):
    """What the device really uses at the moment"""
    parse = lambda text: json.loads(text or '[]')
    addresses = [a for link in parse(run('ip', '-j', '-4', 'address', 'show', 'dev', device, check=False))
                 for a in link.get('addr_info', []) if a.get('scope') == 'global']
    routes = parse(run('ip', '-j', '-4', 'route', 'show', 'default', 'dev', device, check=False))
    first = addresses[0] if addresses else {}
    return {'address': first.get('local', ''), 'prefix': str(first.get('prefixlen', '')), 'gateway': routes[0].get('gateway', '') if routes else ''}


def get_trial():
    try:
        return json.loads(read(TRIAL_FILE))
    except ValueError:
        return None


def show():
    interfaces = []
    for device in get_devices():
        backend = find_backend(device)
        if not backend:
            continue
        settings = backend.settings()
        now = live(device)
        if settings['mode'] == 'auto' or not settings['address']:
            settings.update(now)
        elif not settings['gateway']:
            settings['gateway'] = now['gateway']
        interfaces.append({'device': device, 'connection': backend.name, 'is_up': bool(now['address']), **settings,
                           'prefix': settings['prefix'] or '24', 'dns': ', '.join(settings['dns'])})
    return {'interfaces': interfaces, 'trial': get_public_trial()}


def get_public_trial():
    trial = get_trial()
    return trial and {'device': trial['device'], 'mode': trial['settings']['mode'], 'address': trial['settings']['address'], 'before': trial['before'],
                      'is_applied': bool(trial.get('is_applied')), 'seconds': max(round(trial['deadline'] - time.monotonic()), 0)}


def check(device, mode, address='', gateway='', dns=''):
    if mode == 'auto':
        return {'mode': 'auto', 'address': '', 'prefix': '', 'gateway': '', 'dns': []}
    if mode != 'manual':
        raise Refused('The mode has to be auto or manual')

    def ip(text, what):
        try:
            return ipaddress.IPv4Address(text)
        except ValueError:
            raise Refused(f'{what} is not an IPv4 address: {text or "empty"}') from None

    host, prefix = split_address(address)
    own = ip(host, 'The address')
    if not re.fullmatch(r'\d{1,2}', prefix) or not 1 <= int(prefix) <= 32:
        raise Refused('The prefix has to be a number from 1 to 32, such as 24 for 255.255.255.0')
    network = ipaddress.IPv4Network(f'{host}/{prefix}', strict=False)
    if own.is_multicast or own.is_loopback or own.is_unspecified or own.is_reserved \
            or (int(prefix) < 31 and own in (network.network_address, network.broadcast_address)):
        raise Refused(f'{own}/{prefix} cannot be the address of a device')
    if gateway:
        router = ip(gateway, 'The gateway')
        if router == own or router not in network:
            raise Refused(f'The gateway {router} has to be another address in the network {network}')
    servers = [str(ip(server, 'The DNS server')) for server in re.split(r'[\s,]+', dns) if server]
    if str(own) != live(device)['address'] and shutil.which('ping') and run('ping', '-n', '-c', '1', '-W', '1', str(own), check=False):
        raise Refused(f'Another device already uses {own}')
    return {'mode': 'manual', 'address': str(own), 'prefix': prefix, 'gateway': gateway, 'dns': servers}


def stop_timer():
    run('systemctl', 'stop', 'avakiosc-network-undo-now-*.timer', check=False)


def later(seconds, command):
    """The DHCP client that ifup starts has to outlive the unit (KillMode), and keeps its name in use: so each gets its own"""
    run('systemd-run', '--quiet', '--collect', f'--unit=avakiosc-network-{command}-{time.monotonic_ns()}', f'--on-active={seconds}', '--timer-property=AccuracySec=100ms',
        '--property=KillMode=process', os.path.realpath(__file__), command)


def end_trial():
    remove(TRIAL_FILE)
    stop_timer()


def try_settings(device, *arguments):
    if get_trial():
        raise Refused('Other settings are being tried. Keep or undo them first')
    backend = find_backend(device) if DEVICE.fullmatch(device) and device in get_devices() else None
    if not backend:
        raise Refused(f'The settings of {device or "no device"} cannot be changed here')
    settings = check(device, *arguments)
    trial = {'device': device, 'backend': type(backend).__name__, 'settings': settings, 'before': live(device)['address'],
             'deadline': time.monotonic() + TRIAL_SECONDS, 'data': backend.prepare(settings)}
    stop_timer()
    later(TRIAL_SECONDS, 'undo-now')   # the way back first
    write(TRIAL_FILE, json.dumps(trial), 0o600)
    later(1, 'apply')   # so that the answer still reaches the browser
    return {'ok': True, 'seconds': TRIAL_SECONDS}


def backend_of(trial):
    return next(b for b in BACKENDS if b.__name__ == trial['backend'])(trial['device'])


def need_trial():
    trial = get_trial()
    if not trial:
        raise Refused('No settings are being tried. The old ones may be back already')
    return trial


def apply():
    trial = need_trial()
    try:
        backend_of(trial).apply(trial['data'])
    except Refused as e:
        print(f'{e}. Going back to the settings from before', file=sys.stderr)
        undo_now()
        return
    write(TRIAL_FILE, json.dumps({**trial, 'is_applied': True}), 0o600)


def keep():
    trial = need_trial()
    if not trial.get('is_applied'):
        raise Refused('The new settings are not in use yet. Try again in a moment')
    backend_of(trial).keep(trial['data'])
    end_trial()
    return {'ok': True}


def undo():
    need_trial()
    later(1, 'undo-now')
    return {'ok': True}


def undo_now():
    trial = need_trial()
    try:
        backend_of(trial).undo(trial['data'])
    finally:
        end_trial()
    return {'ok': True}


def main(arguments):
    command, *rest = arguments or ['']
    if command == 'show' and not rest:
        return show()
    commands = {'try': (try_settings, 2, 5), 'apply': (apply, 0, 0), 'keep': (keep, 0, 0), 'undo': (undo, 0, 0), 'undo-now': (undo_now, 0, 0)}
    if command not in commands or not commands[command][1] <= len(rest) <= commands[command][2]:
        raise Refused('Usage: avakiosc-network show | try <device> auto | try <device> manual <address>/<prefix> [<gateway> [<dns>]] | keep | undo')
    os.makedirs(RUN_DIR, mode=0o755, exist_ok=True)
    with open(f'{RUN_DIR}/lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return commands[command][0](*rest)


if __name__ == '__main__':
    os.environ['PATH'] = '/usr/sbin:/usr/bin:/sbin:/bin'
    os.environ['LC_ALL'] = 'C'
    try:
        print(json.dumps(main(sys.argv[1:])))
    except Refused as e:
        print(e, file=sys.stderr)
        sys.exit(1)
