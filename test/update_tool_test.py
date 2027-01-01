"""The update helper of the Linux kiosk, with a server, keys and folders of its own: python3 test/update_tool_test.py
(Linux, with openssl). Nothing of the computer is changed: setup and the services are stood in for."""
import base64, fcntl, hashlib, http.server, importlib.machinery, importlib.util, io, json, os, socket, subprocess, sys, tarfile, tempfile, threading, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.join(HERE, '..', 'app', 'update-tool.py')
IS_LINUX = sys.platform.startswith('linux')


def load():
    loader = importlib.machinery.SourceFileLoader('update_tool', TOOL)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader('update_tool', loader))
    loader.exec_module(module)
    return module


def make_key(folder, name):
    private = os.path.join(folder, name)
    subprocess.run(['openssl', 'genpkey', '-algorithm', 'ed25519', '-out', private], check=True, capture_output=True)
    public = subprocess.run(['openssl', 'pkey', '-in', private, '-pubout', '-outform', 'DER'], check=True, capture_output=True).stdout
    return private, base64.b64encode(public).decode()


def sign(private, data):
    with tempfile.TemporaryDirectory() as folder:
        source, out = os.path.join(folder, 'data'), os.path.join(folder, 'sig')
        with open(source, 'wb') as f:
            f.write(data)
        subprocess.run(['openssl', 'pkeyutl', '-sign', '-rawin', '-inkey', private, '-in', source, '-out', out], check=True)
        with open(out, 'rb') as f:
            return f.read()


def package(version, extra=(), written=None, top=None):
    """A kiosk package; extra: TarInfo objects or (name, bytes)"""
    top = top or f'avakiosc-kiosk-{version}'
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode='w:gz') as tar:
        files = [(f'{top}/PACKAGE', (written or version).encode() + b'\n'), (f'{top}/scripts/setup-avakiosc.sh', b'true\n'), *extra]
        for entry in files:
            if isinstance(entry, tarfile.TarInfo):
                tar.addfile(entry)
            else:
                info = tarfile.TarInfo(entry[0])
                info.size, info.mode = len(entry[1]), 0o4777   # rights of the package do not count
                tar.addfile(info, io.BytesIO(entry[1]))
    return data.getvalue()


class Server(http.server.BaseHTTPRequestHandler):
    files = {}   # path: bytes, or (status, headers, bytes)

    def do_GET(self):
        answer = self.files.get(self.path, (404, {}, b'no'))
        status, headers, body = answer if isinstance(answer, tuple) else (200, {}, answer)
        self.send_response(status)
        for name, value in {'Content-Length': str(len(body)), **headers}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@unittest.skipUnless(IS_LINUX, 'needs Linux')
class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.keys = tempfile.TemporaryDirectory()
        cls.private, cls.public = make_key(cls.keys.name, 'one')
        cls.spare, cls.spare_public = make_key(cls.keys.name, 'spare')
        cls.other, _ = make_key(cls.keys.name, 'other')
        cls.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Server)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f'http://127.0.0.1:{cls.server.server_address[1]}'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.keys.cleanup()

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.tool = load()
        self.state = os.path.join(self.folder, 'state')
        os.makedirs(self.state)
        values = dict(MANIFEST_URL=f'{self.base}/avakiosc.json', URL_PREFIX=f'{self.base}/download/',
                      PUBLIC_KEYS=(self.public, self.spare_public), STATE_DIR=self.state, WORK_DIR=self.state + '/update',
                      PACKAGE=self.state + '/package.tar.gz', RUN_DIR=self.folder + '/run',
                      CONFIG_FILE=self.folder + '/config.yaml',
                      STABLE_SECONDS=10, HEALTH_SECONDS=40)
        for name, value in values.items():
            setattr(self.tool, name, value)
        self.tool.log = lambda text: None
        Server.files = {}

    def write(self, path, text):
        with open(path, 'w') as f:
            f.write(text)

    def publish(self, version='0.3.2', data=None, key=None, entry=None, change=None, path='/download/kiosk.tar.gz'):
        data = package(version) if data is None else data
        entry = {'name': 'kiosk.tar.gz', 'url': self.base + path, 'size': len(data),
                 'sha256': hashlib.sha256(data).hexdigest(), **(entry or {})}
        manifest = {'app': 'avakiosc', 'version': version, 'date': '2027-01-02', 'notes_url': 'https://example.invalid/notes',
                    'files': {'kiosk': entry}, **(change or {})}
        payload = json.dumps(manifest).encode()
        Server.files['/avakiosc.json'] = json.dumps({'payload': base64.b64encode(payload).decode(),
                                                     'signature': base64.b64encode(sign(key or self.private, payload)).decode()}).encode()
        Server.files.setdefault(path, data)
        return data

    def refused(self, part, run, *args):
        with self.assertRaises(self.tool.Failed) as caught:
            run(*args)
        self.assertIn(part, str(caught.exception))


class Manifest(Case):
    def test_both_keys(self):
        for key in (self.private, self.spare):
            self.publish(key=key)
            self.assertEqual(self.tool.get_manifest()['version'], '0.3.2')

    def test_signature(self):
        self.publish(key=self.other)
        self.refused('signature', self.tool.get_manifest)
        self.publish()
        envelope = json.loads(Server.files['/avakiosc.json'])
        payload = base64.b64decode(envelope['payload']).replace(b'0.3.2', b'9.9.9')
        Server.files['/avakiosc.json'] = json.dumps({**envelope, 'payload': base64.b64encode(payload).decode()}).encode()
        self.refused('signature', self.tool.get_manifest)

    def test_refused(self):
        bad = [dict(change={'app': 'avascan'}), dict(version='0.3'), dict(version='1.0.0-beta'),
               dict(entry={'url': 'http://example.invalid/x'}), dict(entry={'url': f'{self.base}/download/../../x'}),
               dict(entry={'sha256': 'x'}), dict(entry={'size': 0}), dict(entry={'size': True}),
               dict(change={'files': []})]
        for values in bad:
            with self.subTest(values=values):
                self.publish(**values)
                self.refused('not valid', self.tool.get_manifest)
        for body in (b'', b'[]', b'{"payload": "!", "signature": ""}', b'x' * (self.tool.MAX_MANIFEST + 1)):
            Server.files['/avakiosc.json'] = body
            self.refused('not valid', self.tool.get_manifest)

    def test_sentences(self):
        self.refused('No updates are published at the moment', self.tool.get_manifest)
        self.tool.MANIFEST_URL = 'http://127.0.0.1:1/avakiosc.json'
        self.refused('cannot be reached', self.tool.get_manifest)

    def test_redirect_to_another_scheme(self):
        Server.files['/avakiosc.json'] = (302, {'Location': 'ftp://example.invalid/x'}, b'')
        self.refused('unsafe', self.tool.get_manifest)

    def test_shipped_address_and_keys(self):
        shipped = load()
        self.assertEqual(shipped.MANIFEST_URL, 'https://github.com/DHPKE/AvaScanPorts/releases/download/updates/avakiosc.json')
        self.assertEqual(shipped.URL_PREFIX, 'https://github.com/DHPKE/AvaScanPorts/releases/download/')
        self.assertEqual(len(shipped.PUBLIC_KEYS), 2)
        with open(TOOL) as f:
            source = f.read()
        self.assertTrue(source.startswith('#!/usr/bin/python3 -I\n'))
        self.assertNotIn('os.environ.get', source)


class Downloads(Case):
    def get(self, **entry):
        entry = {'url': f'{self.base}/download/f', 'size': 100, 'sha256': hashlib.sha256(b'a' * 100).hexdigest(), **entry}
        self.tool.fetch_file(entry, self.folder + '/f', self.percent.append)

    def test_good(self):
        self.percent = []
        Server.files['/download/f'] = b'a' * 100
        self.get()
        self.assertEqual(self.percent[-1], 100)
        self.assertEqual(os.path.getsize(self.folder + '/f'), 100)

    def test_bad_ones_leave_nothing(self):
        self.percent = []
        for part, body in (('not the file', b'b' * 100), ('broke off', b'a' * 60),
                           ('broke off', (200, {'Content-Length': '100'}, b'a' * 60)), ('not the file', b'a' * 500)):
            with self.subTest(part=part, body=len(body)):
                Server.files['/download/f'] = body
                self.refused(part, self.get)
                self.assertEqual([name for name in os.listdir(self.folder) if name.startswith('f')], [])

    def test_space(self):
        self.percent = []
        self.tool.FREE_EXTRA = 10 ** 18
        self.refused('free space', self.get)


class Unpack(Case):
    def unpack(self, data):
        self.write_bytes = self.folder + '/p.tar.gz'
        with open(self.write_bytes, 'wb') as f:
            f.write(data)
        target = tempfile.mkdtemp(dir=self.folder)
        return self.tool.unpack(self.write_bytes, target)

    def test_good(self):
        root, version = self.unpack(package('1.2.3'))
        self.assertEqual(version, '1.2.3')
        self.assertEqual(os.stat(root + '/PACKAGE').st_mode & 0o7777, 0o755)

    def test_refused(self):
        def special(name, kind, link=''):
            info = tarfile.TarInfo(name)
            info.type, info.linkname = kind, link
            return info
        top = 'avakiosc-kiosk-1.2.3'
        bad = [package('1.2.3', [special(f'{top}/link', tarfile.SYMTYPE, '/etc/passwd')]),
               package('1.2.3', [special(f'{top}/hard', tarfile.LNKTYPE, f'{top}/PACKAGE')]),
               package('1.2.3', [special(f'{top}/dev', tarfile.CHRTYPE)]),
               package('1.2.3', [(f'{top}/../escape', b'x')]), package('1.2.3', [('/tmp/escape', b'x')]),
               package('1.2.3', [('elsewhere/x', b'x')]), package('1.2.3', written='9.9.9'), package('1.2.3', top='other'),
               package('1.2.3')[:40], b'no package']
        for data in bad:
            self.refused('not as expected', self.unpack, data)
        self.assertFalse(os.path.exists(self.folder + '/escape'))


class Updates(Case):
    """run and resume, with the setup script and the services stood in for"""

    def setUp(self):
        Case.setUp(self)
        self.write(self.state + '/version', '0.3.1\n')
        with open(self.tool.PACKAGE, 'wb') as f:
            f.write(package('0.3.1'))
        self.setups = []        # versions whose setup ran
        self.broken = {}        # version: 'setup' or 'health'
        self.tool.health = lambda: {'avakiosc.service': True, 'avakiosc-webadmin.service': True, 'web': True, 'browser': False}
        self.tool.run_setup = self.run_setup
        self.tool.unit_state = lambda unit: ('1', '0')
        self.tool.wait_healthy = lambda before: self.broken.get(self.setups[-1]) != 'health'

    def run_setup(self, root):
        version = root.rsplit('-', 1)[1]
        self.setups.append(version)
        return self.broken.get(version) != 'setup'

    def status(self):
        return self.tool.read_json(self.tool.RUN_DIR + '/status.json')

    def kept(self):
        target = tempfile.mkdtemp(dir=self.folder)
        return self.tool.unpack(self.tool.PACKAGE, target)[1]

    def left(self):
        return sorted(os.listdir(self.tool.WORK_DIR))

    def test_update(self):
        self.publish()
        self.assertEqual(self.tool.do_run(), 0)
        status = self.status()
        self.assertEqual((status['state'], status['from'], status['to']), ('done', '0.3.1', '0.3.2'))
        self.assertEqual((self.setups, self.kept(), self.left()), (['0.3.2'], '0.3.2', ['lock']))
        self.assertEqual(os.stat(self.tool.RUN_DIR + '/status.json').st_mode & 0o777, 0o644)

    def goes_back(self, why, sentence):
        self.publish()
        self.broken['0.3.2'] = why
        self.assertEqual(self.tool.do_run(), 1)
        self.assertEqual(self.status()['error'], sentence)
        self.assertEqual((self.setups, self.kept(), self.left()), (['0.3.2', '0.3.1'], '0.3.1', ['lock']))

    def test_new_version_does_not_start(self):
        self.goes_back('health', 'The new version did not start. Version 0.3.1 is back')

    def test_setup_fails(self):
        self.goes_back('setup', 'The new version could not be installed. Version 0.3.1 is back')

    def test_old_one_does_not_come_back(self):
        self.publish()
        self.broken = {'0.3.2': 'health', '0.3.1': 'setup'}
        self.tool.do_run()
        self.assertIn('does not run either', self.status()['error'])
        self.assertEqual(self.left(), ['lock'])

    def test_no_way_back(self):
        os.remove(self.tool.PACKAGE)
        self.publish()
        self.broken['0.3.2'] = 'health'
        self.tool.do_run()
        self.assertIn('no copy of version 0.3.1', self.status()['error'])
        self.assertEqual(self.setups, ['0.3.2'])

    def test_nothing_is_touched(self):
        cases = [('newest', dict(version='0.3.1')), ('newest', dict(version='0.3.0')),
                 ('signature', dict(key=self.other)), ('not the file', dict(entry={'sha256': '0' * 64})),
                 ('not as expected', dict(data=b'no tar')), ('not as expected', dict(data=package('9.9.9'))),
                 ('no package', dict(change={'files': {}}))]
        for part, values in cases:
            with self.subTest(part=part, values=values):
                Server.files = {}
                self.publish(**values)
                self.assertEqual(self.tool.do_run(), 1)
                self.assertEqual(self.status()['state'], 'failed')
                self.assertIn(part, self.status()['error'])
                self.assertEqual((self.setups, self.kept(), self.left()), ([], '0.3.1', ['lock']))

    def test_one_at_a_time(self):
        os.makedirs(self.tool.WORK_DIR)
        with open(self.tool.WORK_DIR + '/lock', 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.publish()
            self.assertEqual(self.tool.do_run(), 1)
        self.assertEqual(self.setups, [])

    def test_never_creates_the_record(self):
        self.tool.STATE_DIR = self.folder + '/none'
        self.refused('install record', self.tool.do_run)
        self.refused('install record', self.tool.do_start)
        self.assertFalse(os.path.exists(self.tool.STATE_DIR))

    def cut_off(self, times):
        """The device loses power while the setup script of the new version runs"""
        class PowerCut(BaseException):
            pass
        self.publish()
        real = self.tool.run_setup

        def cut(root):
            self.setups.append(root.rsplit('-', 1)[1])
            raise PowerCut
        self.tool.run_setup = cut
        for _ in range(times):
            self.assertRaises(PowerCut, self.tool.do_run)
        self.tool.run_setup = real

    def test_power_cut(self):
        self.cut_off(1)
        self.assertEqual(self.kept(), '0.3.1')
        self.assertEqual(self.tool.do_run(), 0)
        self.assertEqual((self.setups, self.status()['state'], self.kept(), self.left()), (['0.3.2'] * 2, 'done', '0.3.2', ['lock']))

    def test_two_cuts_still_try_the_new_one(self):
        self.cut_off(2)
        self.tool.do_run()
        self.assertEqual((self.setups, self.kept()), (['0.3.2'] * 3, '0.3.2'))

    def test_after_two_more_attempts_the_old_one(self):
        self.cut_off(3)
        self.assertEqual(self.tool.do_run(), 1)
        self.assertEqual(self.setups, ['0.3.2'] * 3 + ['0.3.1'])
        self.assertIn('Version 0.3.1 is back', self.status()['error'])
        self.assertEqual(self.left(), ['lock'])

    def test_an_end_to_the_attempts(self):
        self.cut_off(6)   # also the way back is cut off again and again
        self.assertEqual(self.tool.do_run(), 1)
        self.assertIn('could not be finished', self.status()['error'])
        self.assertEqual(self.left(), ['lock'])

    def test_damaged_package_after_a_cut(self):
        self.cut_off(1)
        self.write(self.tool.next_package(), 'half')
        self.tool.do_run()
        self.assertEqual(self.setups, ['0.3.2', '0.3.1'])

    def test_cut_between_the_last_two_steps(self):
        self.cut_off(1)
        os.replace(self.tool.next_package(), self.tool.PACKAGE)
        self.assertEqual(self.tool.do_run(), 0)
        self.assertEqual((self.setups, self.status()['state']), (['0.3.2'], 'done'))

    def test_a_note_that_cannot_be_used_does_not_block(self):
        os.makedirs(self.tool.WORK_DIR)
        self.tool.write_json(self.tool.note_path(), {'from': '0.3.1'})
        self.publish()
        self.assertEqual(self.tool.do_run(), 0)
        self.assertEqual(self.setups, ['0.3.2'])

    def test_at_the_start_of_the_device_nothing_new_is_installed(self):
        """A higher version is published, and nobody pressed anything"""
        asked = []
        real = self.tool.get_manifest
        self.tool.get_manifest = lambda *args: asked.append(1) or real(*args)
        os.makedirs(self.tool.WORK_DIR)
        self.publish()
        self.assertEqual(self.tool.do_run(resuming=True), 0)   # the note is gone by now
        for note in ({'from': '0.3.1'}, None):
            if note:
                self.tool.write_json(self.tool.note_path(), note)
            else:
                self.write(self.tool.note_path(), 'half a no')
            self.assertEqual(self.tool.do_run(resuming=True), 1)
            self.assertEqual(self.status()['state'], 'failed')
            self.assertFalse(os.path.exists(self.tool.note_path()))
        self.assertEqual((self.setups, asked), ([], []))

    def test_leftovers_of_a_cut_before_the_note_are_deleted(self):
        os.makedirs(self.tool.WORK_DIR + '/try-abc/x')
        self.write(self.tool.next_package() + '.part', 'half')
        self.publish()
        self.assertEqual(self.tool.do_run(), 0)
        self.assertEqual(self.left(), ['lock'])

    def test_resume_only_with_a_note(self):
        launched = []
        self.tool.launch = lambda command: launched.append(command)
        with mock.patch.object(os, 'getuid', lambda: 0), mock.patch.dict(os.environ):
            self.tool.main(['resume'])
            self.assertEqual(launched, [])
            os.makedirs(self.tool.WORK_DIR)
            self.tool.write_json(self.tool.note_path(), {'from': '0.3.1'})
            self.tool.main(['resume'])
        self.assertEqual(launched, ['run-resume'])

    def test_start(self):
        launched = []
        self.tool.launch = lambda: launched.append(self.status()['state'])
        self.tool.is_running = lambda: False
        self.tool.do_start()
        self.assertEqual(launched, ['checking'])   # the page sees it at once
        self.tool.is_running = lambda: True
        self.refused('already running', self.tool.do_start)

    def test_status_of_a_run_that_was_ended(self):
        self.tool.set_status('installing', old='0.3.1', new='0.3.2')
        self.tool.is_running = lambda: True
        self.assertEqual(self.tool.get_status()['state'], 'installing')
        self.tool.is_running = lambda: False
        self.assertEqual(self.tool.get_status()['state'], 'failed')


class WayBack(Case):
    setUp, run_setup, status, kept, left, goes_back = (Updates.setUp, Updates.run_setup, Updates.status,
                                                       Updates.kept, Updates.left, Updates.goes_back)

    def test_with_little_space_left(self):
        """What the new version filled must not keep the kiosk on it"""
        def run_setup(root):
            result = self.run_setup(root)
            self.tool.FREE_EXTRA = 10 ** 18   # the disk is full now, for what a new download would need
            return result
        self.tool.run_setup = run_setup
        self.publish()
        self.broken['0.3.2'] = 'health'
        self.tool.do_run()
        self.assertEqual(self.status()['error'], 'The new version did not start. Version 0.3.1 is back')
        self.assertEqual(self.setups, ['0.3.2', '0.3.1'])

    def test_when_the_note_cannot_be_written(self):
        real = self.tool.write_json

        def write_json(path, value, mode=0o600):
            if value.get('phase') == 'old':
                raise OSError(28, 'No space left on device')
            real(path, value, mode)
        self.tool.write_json = write_json
        self.goes_back('health', 'The new version did not start. Version 0.3.1 is back')

    def test_when_a_start_cannot_be_counted(self):
        self.cut_off()
        real = self.tool.write_json

        def write_json(path, value, mode=0o600):
            if path == self.tool.note_path():
                raise OSError(28, 'No space left on device')
            real(path, value, mode)
        self.tool.write_json = write_json
        self.tool.do_run(resuming=True)
        self.assertEqual((self.setups, self.status()['error']),
                         (['0.3.1'], 'The new version could not be installed. Version 0.3.1 is back'))

    def cut_off(self):
        os.makedirs(self.tool.WORK_DIR)
        data = package('0.3.2')
        with open(self.tool.next_package(), 'wb') as f:
            f.write(data)
        self.tool.write_json(self.tool.note_path(), {'from': '0.3.1', 'to': '0.3.2', 'sha256': hashlib.sha256(data).hexdigest(),
                                                     'tries': 0, 'phase': 'new', 'before': {}})

    def test_cut_after_the_new_package_was_taken_on_a_full_disk(self):
        self.cut_off()
        os.replace(self.tool.next_package(), self.tool.PACKAGE)

        def write_json(path, value, mode=0o600):
            if path == self.tool.note_path():
                raise OSError(28, 'No space left on device')
            real(path, value, mode)
        real, self.tool.write_json = self.tool.write_json, write_json
        self.assertEqual(self.tool.do_run(resuming=True), 0)
        self.assertEqual((self.setups, self.status()['state']), ([], 'done'))

    def test_names_the_version_that_is_really_restored(self):
        """An update by hand was cut off between the package and the record"""
        with open(self.tool.PACKAGE, 'wb') as f:
            f.write(package('0.3.0'))
        self.publish()
        self.broken['0.3.2'] = 'health'
        self.tool.do_run()
        self.assertEqual(self.status()['error'], 'The new version did not start. Version 0.3.0 is back')


class Hangs(Case):
    def test_a_web_server_that_trickles(self):
        server = socket.socket()
        server.bind(('127.0.0.1', 0))
        server.listen()
        self.addCleanup(server.close)
        stop = threading.Event()
        self.addCleanup(stop.set)

        def trickle():
            connection = server.accept()[0]
            with connection:
                connection.sendall(b'HTTP/1.1 200 OK\r\n')
                connection.recv(1024)
                while not stop.wait(0.2):
                    try:
                        connection.sendall(b'x')
                    except OSError:
                        return

        def never_ends_the_first_line():
            connection = server.accept()[0]
            with connection:
                connection.recv(1024)
                while not stop.wait(0.2):
                    try:
                        connection.sendall(b'H')
                    except OSError:
                        return
        self.tool.ANSWER_SECONDS = 1
        self.write(self.tool.CONFIG_FILE, f'web_port: {server.getsockname()[1]}\n')
        for serve, answers in ((trickle, True), (never_ends_the_first_line, False)):
            threading.Thread(target=serve, daemon=True).start()
            result = []
            asking = threading.Thread(target=lambda: result.append(self.tool.web_answers()), daemon=True)
            asking.start()
            asking.join(8)
            self.assertEqual(result, [answers], serve.__name__)

    def test_a_port_that_is_none(self):
        self.write(self.tool.CONFIG_FILE, 'web_port: 99999\n')
        self.assertFalse(self.tool.web_answers())

    def test_the_job_has_an_end(self):
        done = mock.Mock(returncode=0)
        with mock.patch.object(self.tool.subprocess, 'run', return_value=done) as run:
            self.tool.launch()
        limit = [part for part in run.call_args[0][0] if part.startswith('--property=RuntimeMaxSec=')]
        self.assertEqual(len(limit), 1)
        longest = self.tool.DOWNLOAD_SECONDS + 2 * (self.tool.SETUP_SECONDS + self.tool.HEALTH_SECONDS + self.tool.STABLE_SECONDS)
        self.assertGreater(int(limit[0].rsplit('=', 1)[1]), longest)

    def test_no_start_while_an_update_by_hand_runs(self):
        os.makedirs(self.tool.WORK_DIR)
        self.tool.is_running = lambda: False
        launched = []
        self.tool.launch = lambda: launched.append(1)
        with open(self.tool.WORK_DIR + '/lock', 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.refused('already running', self.tool.do_start)
        self.assertEqual(launched, [])
        self.assertFalse(os.path.exists(self.tool.RUN_DIR + '/status.json'))
        self.write(self.state + '/version', '0.3.1\n')
        self.tool.do_start()
        self.assertEqual(launched, [1])


class Commands(Case):
    def main(self, *args):
        with mock.patch.dict(os.environ):
            return self.tool.main(list(args))

    def test_arguments(self):
        for args in ([], ['nothing'], ['start', 'x'], ['run', '--url=x'], ['check', 'http://x'], ['fetch']):
            self.assertEqual(self.main(*args), 2, args)

    @unittest.skipIf(IS_LINUX and os.getuid() == 0, 'as a user')
    def test_root_only(self):
        for command in (['start'], ['run'], ['resume'], ['run-resume'], ['fetch', '/tmp/x']):
            self.assertEqual(self.main(*command), 1)

    def test_environment_of_the_caller_is_dropped(self):
        with mock.patch.dict(os.environ, {'http_proxy': 'http://127.0.0.1:1', 'TMPDIR': '/nowhere', 'PATH': '/nowhere'}):
            self.tool.main(['nothing'])
            self.assertEqual(sorted(os.environ), ['HOME', 'LANG', 'PATH'])

    def test_check_and_fetch_file(self):
        data = self.publish()
        with mock.patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(self.main('check'), 0)
        self.assertEqual(json.loads(out.getvalue())['version'], '0.3.2')
        self.assertEqual(self.main('fetch-file', 'kiosk', self.folder + '/got'), 0)
        with open(self.folder + '/got', 'rb') as f:
            self.assertEqual(f.read(), data)
        self.assertEqual(self.main('fetch-file', 'win-x64', self.folder + '/other'), 1)

    def test_fetch_for_the_setup_script(self):
        self.write(self.state + '/version', '0.3.2\n')
        self.publish()   # the same version repairs an installation
        target = tempfile.mkdtemp(dir=self.folder)
        self.assertTrue(self.tool.newest_into(target).endswith('avakiosc-kiosk-0.3.2'))
        self.publish(version='0.3.1')
        self.refused('older', self.tool.newest_into, tempfile.mkdtemp(dir=self.folder))

    def test_installed_version(self):
        self.assertIsNone(self.tool.installed_version())   # nothing of root says: nothing is installed over it
        with open(self.tool.PACKAGE, 'wb') as f:
            f.write(package('0.2.9'))
        self.write(self.state + '/version', '')            # cut off while it was written
        self.assertEqual(self.tool.installed_version(), '0.2.9')
        self.write(self.state + '/version', '0.3.1\n')
        self.assertEqual(self.tool.installed_version(), '0.3.1')   # the record of root counts
        self.assertNotIn('/opt/avakiosc', open(TOOL).read())      # the app files belong to the kiosk user


class Health(Case):
    def setUp(self):
        super().setUp()
        self.now = 0.0
        clock = mock.Mock(monotonic=lambda: self.now, sleep=lambda seconds: setattr(self, 'now', self.now + seconds))
        self.tool.time = clock
        self.units = lambda unit: ('7', '0')
        self.web, self.browser = True, True
        self.tool.unit_state = lambda unit: self.units(unit)
        self.tool.web_answers = lambda: self.web
        self.tool.browser_answers = lambda: self.browser

    ALL = {'avakiosc.service': True, 'avakiosc-webadmin.service': True, 'web': True, 'browser': True}

    def test_fine(self):
        self.assertTrue(self.tool.wait_healthy(self.ALL))
        self.assertGreaterEqual(self.now, self.tool.STABLE_SECONDS)

    def test_a_service_that_starts_again_and_again(self):
        self.units = lambda unit: (str(int(self.now // 6)), '1') if unit == 'avakiosc.service' else ('7', '0')
        self.assertFalse(self.tool.wait_healthy(self.ALL))

    def test_dead_service_web_or_browser(self):
        for change in ('unit', 'web', 'browser'):
            self.now, self.web, self.browser = 0.0, change != 'web', change != 'browser'
            self.units = lambda unit: None if change == 'unit' else ('7', '0')
            self.assertFalse(self.tool.wait_healthy(self.ALL), change)

    def test_only_what_was_fine_before(self):
        self.units = lambda unit: None
        self.web = self.browser = False
        self.assertTrue(self.tool.wait_healthy(dict.fromkeys(self.ALL, False)))

    def test_late_but_fine(self):
        self.units = lambda unit: ('7', '0') if self.now >= 38 else None
        self.assertTrue(self.tool.wait_healthy(self.ALL))

    def test_settings_of_the_kiosk_user(self):
        self.write(self.tool.CONFIG_FILE, 'web_port: 8123\nweb_bind: "192.0.2.4"\ndebug_port: 9; rm -rf /\n')
        self.assertEqual(self.tool.setting('web_port', r'\d{1,5}', 8080), '8123')
        self.assertEqual(self.tool.setting('web_bind', r'[0-9.]{7,15}', '0.0.0.0'), '192.0.2.4')
        self.assertEqual(self.tool.setting('debug_port', r'\d{1,5}', 9222), 9222)
        os.remove(self.tool.CONFIG_FILE)
        os.mkfifo(self.tool.CONFIG_FILE)   # must not hang
        self.assertEqual(self.tool.setting('web_port', r'\d{1,5}', 8080), 8080)


if __name__ == '__main__':
    unittest.main()
