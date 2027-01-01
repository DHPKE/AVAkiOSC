#!/usr/bin/env python3
"""App manager of the Debian kiosk: python3 test/nodeapps_test.py (Linux, needs PyYAML and Node.js in the PATH)"""

import glob, io, json, os, re, shutil, subprocess, sys, tarfile, tempfile, time, unittest, zipfile
from unittest import mock

import yaml

BASE = tempfile.mkdtemp()
CONFIG = os.path.join(BASE, 'config.yaml')
os.environ.update(AVAKIOSC_BASE=BASE, AVAKIOSC_CONFIG=CONFIG, XDG_RUNTIME_DIR=tempfile.mkdtemp())
with open(CONFIG, 'w') as f:
    f.write('start_url: http://website/\nweb_user: a\nweb_pass: b\n')
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'app'))
import nodeapps
try:
    import webadmin
except ImportError:   # needs Flask and python-osc
    webadmin = None

nodeapps.NODE_BIN = os.path.dirname(shutil.which('node'))

PROJECT = {
    'project.json': json.dumps({'title': 'House', 'core': {'mode': 'agent', 'host': ''}, 'server': {'port': 3900}, 'rooms': ['1', 'bar']}),
    'rooms/1.json': json.dumps({'title': 'Office'}), 'rooms/bar.json': '{',
    'server/index.js': '', 'server/live.js': '', 'ui/.output/public/index.html': '', 'node_modules/express/index.js': '',
    'package.json': json.dumps({'name': 'house', 'type': 'module'})
}


def package(files):
    data = io.BytesIO()
    with zipfile.ZipFile(data, 'w') as z:
        for name, text in files.items():
            z.writestr(name, text)
    data.seek(0)
    return data


def is_running(pid):
    try:
        with open(f'/proc/{pid}/stat') as f:
            return f.read().rsplit(')', 1)[1].split()[0] != 'Z'
    except OSError:
        return False


class Apps(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(nodeapps.APPS_DIR, ignore_errors=True)
        self.is_enabled = False
        self.state = 'inactive'
        self.calls = []
        for entry in glob.glob(os.path.join(os.environ['XDG_RUNTIME_DIR'], 'avakiosc-*')):
            os.remove(entry)
        nodeapps.configure(lambda: self.is_enabled, set)
        for name, new in (('_systemctl', self.systemctl), ('_ensure_unit', lambda: None), ('_listen_ports', lambda name: None),
                          ('_active_states', lambda names: {n: self.state for n in names})):
            patch = mock.patch.object(nodeapps, name, new)
            patch.start()
            self.addCleanup(patch.stop)

    def systemctl(self, *args, check=True):
        self.calls.append(' '.join(args).replace('avakiosc-app@', '').replace('.service', ''))

    def install(self, files=PROJECT, name=None, is_roomwire=True):
        result = nodeapps.install_upload(package(files), 'x.zip', name, is_roomwire=is_roomwire)
        nodeapps._install_threads[result['name']].join()
        return result

    def did(self):
        calls, self.calls = [c for c in self.calls if 'reset-failed' not in c], []
        return calls

    def test_roomwire_runs_without_the_switch(self):
        self.assertEqual(self.install(name='house'), {'name': 'house', 'port': 3900, 'replaced': False})
        self.assertEqual(self.did(), ['enable house', 'restart house'])
        [app] = nodeapps.list_apps()
        self.assertEqual((app['status'], app['error']), ('ready', None))
        self.assertEqual(app['roomwire'], {'title': 'House', 'rooms': [{'id': '1', 'title': 'Office'}, {'id': 'bar', 'title': 'bar (not readable)'}], 'core': None})
        for action in (nodeapps.start, nodeapps.restart):
            action('house')
        nodeapps.set_autostart('house', True)
        self.assertEqual(self.did(), ['start house', 'restart house', 'enable house'])
        self.state = 'active'
        self.install(name='house')   # an update
        self.assertEqual(self.did(), ['stop house', 'restart house'])
        self.state = 'inactive'
        self.install(name='house')   # stays stopped
        self.assertEqual(self.did(), ['stop house'])
        nodeapps.apply_enabled(False)
        self.assertEqual(self.did(), [])

    @unittest.skipUnless(webadmin, 'needs Flask')
    def test_load_at_start_can_be_switched_off(self):
        self.install(name='house')
        self.install(dict(PROJECT, **{'project.json': json.dumps({'title': 'Bar', 'server': {'port': 3901}, 'rooms': ['1']})}), 'bar')
        restarts, sent = [], []
        for name, new in (('restart_avakiosc_service', lambda: restarts.append(1)), ('send_osc', lambda command, *args: sent.append(command))):
            patch = mock.patch.object(webadmin, name, new)
            patch.start()
            self.addCleanup(patch.stop)
        client = webadmin.app.test_client()

        def call(method, path, body=None):
            answer = client.open('/api/' + path, method=method, json=body, auth=('a', 'b'), headers={'X-AVAkiOSC': '1'})
            self.assertEqual(answer.status_code, 200, answer.text)
            return answer.json

        def state():
            found = call('GET', 'apps')
            return found['home'], [a['name'] for a in found['apps'] if a['autostart']]

        for name in ('house', 'bar'):   # an app that only runs in the background stays as it is
            call('POST', f'apps/{name}/autostart', {'enabled': name == 'bar'})
        self.assertEqual(state(), (None, ['bar']))
        call('POST', 'apps/house/home', {'enabled': True, 'page': '/1'})
        self.assertEqual((state(), restarts, sent), (('house', ['bar', 'house']), [], ['reload_config', 'home']))   # at once, without a restart
        self.did()
        call('POST', 'apps/bar/home', {'enabled': False})   # was not on
        self.assertEqual((state(), self.did()), (('house', ['bar', 'house']), []))
        call('POST', 'apps/house/home', {'enabled': False})
        self.assertEqual((state(), self.did()), ((None, ['bar']), ['disable house']))
        self.assertEqual(sent, ['reload_config', 'home', 'reload_config'])   # the screen stays as it is
        self.assertEqual(nodeapps.home_url(webadmin.read_config()), 'http://website/')
        call('POST', 'apps/house/home', {'page': '/1'})
        call('POST', 'apps/bar/home', {'page': '/1'})   # takes its place
        self.assertEqual(state(), ('bar', ['bar']))
        call('POST', 'config', {'start_mode': 'website', 'start_url': 'http://localhost:3901/1'})   # its page as an address
        self.assertEqual(state(), (None, ['bar']))
        call('POST', 'apps/bar/home', {'page': '/1'})
        call('POST', 'config', {'start_mode': 'website', 'start_url': 'http://website/'})
        self.assertEqual(state(), (None, []))

    def test_the_switch_is_for_other_apps(self):
        files = {'index.js': '', 'package.json': '{"name": "demo"}', 'node_modules/a/index.js': ''}
        with self.assertRaisesRegex(nodeapps.AppError, 'Apps are switched off'):
            self.install(files, is_roomwire=False)
        self.is_enabled = True
        self.install(files, 'demo', is_roomwire=False)
        self.assertIsNone(nodeapps.list_apps()[0]['roomwire'])
        self.did()
        self.is_enabled = False
        nodeapps.apply_enabled(False)
        self.assertEqual(self.did(), ['disable --now demo'])
        with self.assertRaisesRegex(nodeapps.AppError, 'Apps are switched off'):
            nodeapps.start('demo')

    def test_another_package_does_not_replace_the_project(self):
        self.install(name='house')
        self.did()
        with self.assertRaisesRegex(nodeapps.AppError, 'not a project of Roomwire'):
            self.install({'index.js': '', 'package.json': '{}'}, 'house')
        self.assertEqual(self.did(), [])
        self.assertEqual(len(nodeapps.list_apps()[0]['roomwire']['rooms']), 2)
        self.assertEqual([n for n in os.listdir(nodeapps.APPS_DIR) if n != '.state'], ['house'])

    def test_state_of_the_core_only_while_it_runs(self):
        self.install(name='house')
        with open(nodeapps._state_file('house', '.run.json'), 'w') as f:
            json.dump({'outputs': {'core': 'Connected'}}, f)
        self.assertIsNone(nodeapps.list_apps()[0]['roomwire']['core'])
        self.state = 'active'
        self.assertEqual(nodeapps.list_apps()[0]['roomwire']['core'], 'Connected')

    def test_after_the_first_update_with_an_old_installer(self):
        tools = os.path.join(BASE, 'tools')   # it only brings the files that it knows
        shutil.copytree(nodeapps.TOOLS, tools, ignore=shutil.ignore_patterns('app-roomwire.js'), dirs_exist_ok=True)
        self.is_enabled = True
        with mock.patch.object(nodeapps, 'TOOLS', tools):
            self.install({'index.js': 'console.log("it runs"); process.exit()', 'package.json': '{}', 'node_modules/a/index.js': ''}, 'demo', is_roomwire=False)
            self.assertEqual(nodeapps.list_apps()[0]['error'], None)
            out = subprocess.run(['node', os.path.join(tools, 'app-launcher.js'), nodeapps._state_file('demo', '.launch.json')], capture_output=True, text=True, timeout=20)
            self.assertIn('it runs', out.stdout, out.stderr)
            with self.assertRaisesRegex(nodeapps.AppError, 'once more'):
                self.install(name='house')

    def test_outputs_in_memory(self):
        self.install(name='house')
        self.state = 'active'
        path = os.path.join(os.environ['XDG_RUNTIME_DIR'], 'avakiosc-house.run.json')
        with open(path, 'w') as f:
            json.dump({'outputs': {'core': 'From memory'}}, f)
        self.addCleanup(os.remove, path)
        self.assertEqual(nodeapps.list_apps()[0]['roomwire']['core'], 'From memory')

    def version(self):
        [app] = nodeapps.list_apps()
        with open(os.path.join(nodeapps.APPS_DIR, 'house', 'server', 'index.js')) as f:
            return app['status'], app['error'], f.read()

    def restart_webadmin(self):
        with mock.patch.object(nodeapps.threading, 'Thread'):
            nodeapps.init()

    def test_update_cut_off_at_every_step(self):
        class PowerCut(BaseException):
            pass
        real_rmtree = shutil.rmtree
        steps = 0
        while True:
            self.setUp()
            self.install({**PROJECT, 'server/index.js': '// old'}, 'house')
            self.state = 'active'
            left = [steps]
            def cut(real):
                def call(*args, **kwargs):
                    if left[0] == 0:
                        raise PowerCut
                    left[0] -= 1
                    return real(*args, **kwargs)
                return call
            def keep(path, **kwargs):   # what a power cut leaves behind of the upload
                if '.upload-' not in path:
                    real_rmtree(path, **kwargs)
            try:
                with mock.patch.object(nodeapps.os, 'rename', cut(os.rename)), mock.patch.object(nodeapps.os, 'replace', cut(os.replace)), \
                        mock.patch.object(nodeapps.shutil, 'rmtree', keep), \
                        mock.patch.object(nodeapps, '_start_install', nodeapps._install_worker):   # in this thread
                    nodeapps.install_upload(package({**PROJECT, 'server/index.js': '// new', 'project.json': json.dumps(
                        {'title': 'New', 'server': {'port': 3900}, 'rooms': ['1']})}), 'x.zip', 'house', 3950, is_roomwire=True)
                is_done = True
            except PowerCut:
                is_done = False
            self.did()
            self.restart_webadmin()
            status, error, code = self.version()
            [app] = nodeapps.list_apps()
            # always one of the two versions as a whole
            expected = ('New', 3950) if code == '// new' else ('House', 3900)
            self.assertEqual((status, app['roomwire']['title'], app['port']), ('ready', *expected), f'step {steps}: {error}')
            with open(nodeapps._state_file('house', '.env')) as f:
                self.assertIn(f'PORT={expected[1]}\n', f.read(), steps)
            with open(nodeapps._state_file('house', '.launch.json')) as f:
                self.assertEqual(json.load(f)['port'], expected[1], steps)
            self.assertTrue(os.path.isfile(os.path.join(nodeapps._work_dir('house'), 'spec.json')), steps)
            left_over = [e for e in os.listdir(nodeapps.APPS_DIR) + os.listdir(nodeapps.STATE_DIR) if e.startswith(('.prev-', '.upload-', '.new-'))]
            self.assertFalse([e for e in left_over if not e.startswith('.upload-')], steps)
            if is_done:
                self.assertEqual(code, '// new')
                break
            steps += 1
        self.assertGreater(steps, 8)

    def test_update_with_a_full_disk(self):
        self.install({**PROJECT, 'server/index.js': '// old'}, 'house')
        self.did()
        with mock.patch.object(nodeapps, '_store_spec', side_effect=OSError(28, 'No space left on device')), \
                self.assertRaisesRegex(nodeapps.AppError, 'No space left'):
            self.install({**PROJECT, 'server/index.js': '// new'}, 'house')
        self.assertEqual(self.version(), ('ready', None, '// old'))
        self.assertEqual(self.did(), [])   # it was never stopped

        self.state = 'active'
        real_rename = os.rename
        def full(source, target):
            if source.endswith('.new-house'):   # in the middle of the swap
                raise OSError(28, 'No space left on device')
            real_rename(source, target)
        for name, side_effect in (('copyfile', OSError(28, 'No space left on device')), ('rename', full)):
            with mock.patch.object(nodeapps.shutil if name == 'copyfile' else nodeapps.os, name, side_effect=side_effect):
                self.install({**PROJECT, 'server/index.js': '// new'}, 'house')
            status, error, code = self.version()
            self.assertEqual((status, code), ('ready', '// old'))
            self.assertRegex(error, r'^Update failed: .*No space left.*\. The previous version stays$')
            self.assertTrue(os.path.isfile(os.path.join(nodeapps._work_dir('house'), 'spec.json')))
        self.assertEqual(self.did()[-1], 'restart house')

    def test_no_room_for_two_versions(self):
        self.install({**PROJECT, 'server/index.js': '// old'}, 'house')
        self.did()
        usage = shutil.disk_usage(nodeapps.APPS_DIR)
        with mock.patch.object(nodeapps.shutil, 'disk_usage', return_value=usage._replace(free=1024 * 1024)):
            for action in (lambda: self.install({**PROJECT, 'server/index.js': '// new'}, 'house'), lambda: nodeapps.reinstall('house')):
                with self.assertRaisesRegex(nodeapps.AppError, 'Not enough free space to install the new version beside the old one .*1 MB are free'):
                    action()
        self.assertEqual((self.version(), self.did()), (('ready', None, '// old'), []))
        self.assertEqual([e for e in os.listdir(nodeapps.APPS_DIR) if e != '.state'], ['house'])

    def test_old_version_runs_during_an_update(self):
        self.install({**PROJECT, 'server/index.js': '// old'}, 'house')
        self.did()
        with mock.patch.object(nodeapps, '_start_install'):
            nodeapps.install_upload(package({**PROJECT, 'server/index.js': '// new'}), 'x.zip', 'house', 3960, is_roomwire=True)
        with mock.patch.object(nodeapps, '_busy', return_value=True):
            [app] = nodeapps.list_apps()
            self.assertEqual((app['status'], app['port'], app['url']), ('installing', 3900, 'http://localhost:3900/'))
            nodeapps.stop('house')
            nodeapps.start('house')   # the version that works
            # the new port is taken already
            with self.assertRaisesRegex(nodeapps.AppError, 'Port 3960 is used'):
                nodeapps._pick_port('other', 3960, {})
        self.assertEqual(self.did(), ['stop house', 'start house'])
        self.assertEqual(self.version()[2], '// old')

    def test_the_port_an_app_really_listens_on_stays_its_own(self):
        self.install(PROJECT, 'house')
        with mock.patch.object(nodeapps, '_uptime', return_value=3600):
            url, note = nodeapps._url_and_note('house', nodeapps._read_meta('house'), 'active', [3960])
        self.assertEqual((url, note), ('http://localhost:3960/', 'The app ignores PORT=3900 and listens on 3960.'))
        with self.assertRaisesRegex(nodeapps.AppError, 'Port 3960 is used'):
            nodeapps._pick_port('other', 3960, {})   # also while it does not run
        with mock.patch.object(nodeapps, '_uptime', return_value=3600):
            nodeapps._url_and_note('house', nodeapps._read_meta('house'), 'active', [3900])
        self.assertEqual(nodeapps._pick_port('other', 3960, {}), 3960)

    def test_app_installed_by_an_earlier_version(self):
        self.is_enabled = True
        app = os.path.join(nodeapps.APPS_DIR, 'old')
        os.makedirs(app)
        os.makedirs(nodeapps.STATE_DIR)
        for name, text in (('package.json', '{"name": "old"}'), ('index.js', '// old')):
            with open(os.path.join(app, name), 'w') as f:
                f.write(text)
        nodeapps._write_meta('old', {'port': 3001, 'autostart': True, 'status': 'ready', 'npm_install': False})
        env = 'PORT=3001\nAVK_MAIN=index.js\n'
        with open(nodeapps._state_file('old', '.env'), 'w') as f:
            f.write(env)
        self.state = 'active'
        files = {'package.json': '{"name": "old"}', 'index.js': '// new', 'node_modules/a/index.js': ''}

        def read(path):
            with open(path) as f:
                return f.read()

        real_rename = os.rename
        def full(source, target):
            if source.endswith('.new-old'):
                raise OSError(28, 'No space left on device')
            real_rename(source, target)
        with mock.patch.object(nodeapps.os, 'rename', full):
            self.install(files, 'old', is_roomwire=False)
        self.assertEqual((read(os.path.join(app, 'index.js')), read(nodeapps._state_file('old', '.env'))), ('// old', env))
        self.assertFalse(os.path.exists(nodeapps._state_file('old', '.launch.json')))

        self.install(files, 'old', is_roomwire=False)
        self.assertEqual(read(os.path.join(app, 'index.js')), '// new')
        self.assertIn('AVK_LAUNCH=', read(nodeapps._state_file('old', '.env')))

    def test_what_a_deleted_app_left_behind_is_removed(self):
        os.makedirs(nodeapps.STATE_DIR, exist_ok=True)
        left = (nodeapps._new_dir('gone'), nodeapps._new_work_dir('gone'))
        for folder in left:
            os.makedirs(folder)
        with mock.patch.object(nodeapps.threading, 'Thread'):
            nodeapps.init()
        self.assertEqual([os.path.exists(folder) for folder in left], [False, False])

    def test_a_copy_that_goes_on_after_delete_cleans_up(self):
        os.makedirs(nodeapps.STATE_DIR, exist_ok=True)

        def copy(name, details):
            os.makedirs(nodeapps._new_dir(name))
            nodeapps._cancelled.add(name)   # delete() gave up waiting
            raise OSError('the app is gone')
        self.addCleanup(nodeapps._cancelled.discard, 'gone')
        with mock.patch.object(nodeapps, '_copy_version', copy), \
                mock.patch.object(nodeapps, '_read_meta', lambda name: {'update': {'is_reinstall': True}}):
            nodeapps._install_worker('gone')
        self.assertFalse(os.path.exists(nodeapps._new_dir('gone')))

    def test_delete_during_an_installation(self):
        self.is_enabled = True
        files = {'index.js': '', 'package.json': '{"name": "demo"}', 'node_modules/a/index.js': ''}
        marker = os.path.join(BASE, 'building')
        slow = {'index.js': '', 'package.json': json.dumps({'name': 'demo', 'scripts': {'build': f'echo $$ > {marker}; sleep 60'}})}
        for is_update in (False, True):
            if is_update:
                self.install(files, 'demo', is_roomwire=False)
            nodeapps.install_upload(package(slow), 'x.zip', 'demo')
            for _ in range(200):
                if os.path.exists(marker) and os.path.getsize(marker):
                    break
                time.sleep(0.1)
            with open(marker) as f:
                pid = int(f.read())
            os.remove(marker)
            begin = time.monotonic()
            nodeapps.delete('demo')
            self.assertLess(time.monotonic() - begin, 20)
            self.assertFalse(nodeapps._install_threads['demo'].is_alive())
            for _ in range(50):
                if not is_running(pid):
                    break
                time.sleep(0.1)
            self.assertFalse(is_running(pid), 'npm still runs')
            self.assertEqual(nodeapps.list_apps(), [])
            self.assertEqual([e for e in os.listdir(nodeapps.APPS_DIR) if e != '.state'], [])
            self.assertEqual([e for e in os.listdir(nodeapps.STATE_DIR) if 'demo' in e], [])

    def test_failed_app_stays_with_a_full_disk(self):
        self.install({**PROJECT, 'server/index.js': '// old'}, 'house')
        nodeapps._write_meta('house', dict(nodeapps._read_meta('house'), status='failed'))
        with mock.patch.object(nodeapps, '_write_meta', side_effect=OSError(28, 'No space left on device')), self.assertRaises(nodeapps.AppError):
            self.install({**PROJECT, 'server/index.js': '// new'}, 'house')
        self.assertEqual(self.version()[::2], ('failed', '// old'))

    def demo(self):
        self.is_enabled = True
        self.install({'index.js': '', 'package.json': '{}', 'node_modules/a/index.js': '// good'}, 'demo', is_roomwire=False)
        nodeapps._write_meta('demo', dict(nodeapps._read_meta('demo'), npm_install=True))
        return os.path.join(nodeapps.APPS_DIR, 'demo', 'node_modules', 'a', 'index.js')

    def test_reinstall_that_cannot_begin(self):
        module = self.demo()
        with mock.patch.object(nodeapps, '_write_meta', side_effect=OSError(28, 'No space left on device')), \
                self.assertRaisesRegex(nodeapps.AppError, 'No space left'):
            nodeapps.reinstall('demo')
        self.assertEqual(nodeapps.list_apps()[0]['status'], 'ready')
        self.assertTrue(os.path.exists(module))

    def test_reinstall_without_internet(self):
        module = self.demo()
        for is_cut_off in (False, True):
            with mock.patch.object(nodeapps, '_run_tool', side_effect=nodeapps.AppError('no internet')), \
                    mock.patch.object(nodeapps, '_start_install', (lambda name: None) if is_cut_off else nodeapps._start_install):
                nodeapps.retry('demo')
                if not is_cut_off:
                    nodeapps._install_threads['demo'].join()
            if is_cut_off:
                self.restart_webadmin()
            [app] = nodeapps.list_apps()
            self.assertEqual((app['status'], app['error']), ('ready', 'The installation was interrupted' if is_cut_off
                             else 'Update failed: no internet. The previous version stays'))
            self.assertTrue(os.path.exists(module))
            self.assertFalse(os.path.exists(nodeapps._new_dir('demo')))

    def test_reinstall_keeps_what_the_app_writes_meanwhile(self):
        self.demo()
        app = os.path.join(nodeapps.APPS_DIR, 'demo')
        def npm(name, work, app_dir):
            self.assertFalse(os.path.exists(os.path.join(app_dir, 'node_modules')))   # they are got again
            os.mkdir(os.path.join(app_dir, 'node_modules'))
            time.sleep(0.05)
            with open(os.path.join(app, 'saved.json'), 'w') as f:
                f.write('written by the running app')
        with mock.patch.object(nodeapps, '_install', npm):
            nodeapps.reinstall('demo')
            nodeapps._install_threads['demo'].join()
        self.assertEqual(nodeapps.list_apps()[0]['error'], None)
        with open(os.path.join(app, 'saved.json')) as f:
            self.assertEqual(f.read(), 'written by the running app')

    def test_modules_of_a_reinstall_by_an_earlier_version(self):
        module = self.demo()
        os.rename(nodeapps._modules('demo'), nodeapps._prev_modules('demo'))
        nodeapps._write_meta('demo', dict(nodeapps._read_meta('demo'), status='installing'))
        self.restart_webadmin()
        self.assertEqual(nodeapps.list_apps()[0]['status'], 'ready')
        self.assertTrue(os.path.exists(module))

    def test_upload_limits(self):
        self.is_enabled = True
        with self.assertRaisesRegex(nodeapps.AppError, 'The file is empty'):
            nodeapps.install_upload(io.BytesIO(), 'x.zip')
        with mock.patch.object(nodeapps, 'MAX_UPLOAD', 10), self.assertRaises(nodeapps.TooLarge) as raised:
            nodeapps.install_upload(io.BytesIO(b'x' * 11), 'x.zip')
        self.assertEqual((raised.exception.status, str(raised.exception)), (413, 'The file is larger than 1 GB'))

        class Body:   # of a request: no seek
            def __init__(self, data):
                self.read = io.BytesIO(data).read
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode='w:gz') as tar:
            for name, text in (('package.json', b'{"name": "packed"}'), ('index.js', b''), ('node_modules/a/index.js', b'')):
                info = tarfile.TarInfo(name)
                info.size = len(text)
                tar.addfile(info, io.BytesIO(text))
        self.assertEqual(nodeapps.install_upload(Body(data.getvalue()), 'packed.tgz')['name'], 'packed')
        nodeapps._install_threads['packed'].join()
        self.assertEqual(nodeapps.list_apps()[0]['status'], 'ready')

    def test_full_disk_while_the_old_version_comes_back(self):
        full = OSError(28, 'No space left on device')
        def read(name):
            with open(name) as f:
                return f.read()
        for at_start in (False, True):
            self.setUp()
            self.install({**PROJECT, 'server/index.js': '// old'}, 'house')
            self.state = 'active'
            self.did()
            real_rename = os.rename
            def cut(source, target):
                if source.endswith('.new-house.d'):   # the new code is in place already
                    raise KeyboardInterrupt if at_start else full
                real_rename(source, target)
            try:
                with mock.patch.object(nodeapps.os, 'rename', cut), mock.patch.object(nodeapps, '_start_install', nodeapps._install_worker), \
                        mock.patch.object(nodeapps, '_write_env', side_effect=None if at_start else full):
                    nodeapps.install_upload(package({**PROJECT, 'server/index.js': '// new'}), 'x.zip', 'house', is_roomwire=True)
            except KeyboardInterrupt:
                with mock.patch.object(nodeapps, '_write_env', side_effect=full):
                    self.restart_webadmin()   # starts nevertheless
            self.assertEqual(read(os.path.join(nodeapps.APPS_DIR, 'house', 'server', 'index.js')), '// old')
            self.assertEqual(self.did()[-1], 'restart house')
            self.assertFalse(os.path.exists(nodeapps._new_dir('house')))
            self.assertIn('PORT=3900', read(nodeapps._state_file('house', '.env')))

    def test_names_and_ports(self):
        for arguments, sentence in ((('No Name', None), 'Name: only lowercase letters, digits, - and _ (up to 40 characters)'),
                                    ((None, 80), 'The port must be between 1024 and 65535'),
                                    ((None, 8080), 'Port 8080 is used by another app or by AVAkiOSC')):
            nodeapps.configure(lambda: True, lambda: {8080})
            with self.assertRaises(nodeapps.AppError) as raised:
                self.install(name=arguments[0]) if arguments[0] else nodeapps._pick_port('a', arguments[1], {})
            self.assertEqual(str(raised.exception), sentence)
        self.assertNotEqual(nodeapps._pick_port('a', None, {'port': 8080}), 8080)   # AVAkiOSC has it now

    def test_item_and_states(self):
        self.install(name='house')
        [app] = nodeapps.list_apps()
        self.assertLessEqual({'name', 'title', 'kind', 'status', 'state', 'port', 'url', 'page', 'autostart', 'error', 'note', 'started_at'}, set(app))
        self.assertEqual((app['title'], app['page'], app['started_at']), ('House', '/', None))

        def memory(ending, text):
            with open(nodeapps._memory_file('house', ending), 'w') as f:
                f.write(str(text))
        now = int(nodeapps._since_boot())
        for crashes, since, systemd, shown in ((0, now, 'active', 'active'), (0, now, 'activating', 'activating'),
                (1, now, 'auto-restart', 'restarting'), (2, now, 'activating', 'restarting'), (3, now, 'auto-restart', 'failed'),
                (3, now, 'activating', 'failed'), (3, now, 'active', 'failed'), (3, now - 20, 'active', 'active'),
                (0, now, 'failed', 'failed'), (0, now, 'deactivating', 'inactive'), (0, now, 'unknown', 'inactive')):
            memory('crashes', crashes)
            memory('since', since)
            self.state = systemd
            self.assertEqual(nodeapps.list_apps()[0]['state'], shown, (crashes, systemd))
        self.state = 'active'
        self.assertEqual(nodeapps.started_at('house'), int(os.stat(nodeapps._memory_file('house', 'since')).st_mtime * 1000))
        memory('run.json', '{"started_at": 123}')
        self.assertEqual(nodeapps.list_apps()[0]['started_at'], 123)
        self.assertEqual(nodeapps.waiting_reason('house', False), '')   # Roomwire needs no switch
        self.state = 'inactive'
        self.assertEqual(nodeapps.waiting_reason('house', False), 'The app is stopped')

    def test_restart_of_avakiosc_starts_the_apps_anew(self):
        self.install(name='house')
        self.demo()
        self.install({'index.js': '', 'package.json': '{}', 'node_modules/a/index.js': ''}, 'manual', is_roomwire=False)
        nodeapps.set_autostart('manual', False)
        self.did()
        nodeapps.restart_autostart()
        self.assertEqual(self.did(), ['restart demo', 'restart house'])
        self.is_enabled = False
        nodeapps.restart_autostart()
        self.assertEqual(self.did(), ['restart house'])
        nodeapps.restart_autostart(enabled=True)   # a program without configure()
        self.assertEqual(self.did(), ['restart demo', 'restart house'])

    def test_note_when_nothing_listens(self):
        with mock.patch.object(nodeapps, '_uptime', return_value=nodeapps.PORT_GRACE + 1):
            for ports, note in (([], 'Nothing listens on port 3900 (the app should use process.env.PORT).'),
                                ([4000], 'The app ignores PORT=3900 and listens on 4000.'), ([3900, 4000], None), (None, None)):
                self.assertEqual(nodeapps._url_and_note('house', {'port': 3900, 'page': '/'}, 'active', ports)[1], note)
        with mock.patch.object(nodeapps, '_uptime', return_value=1):
            self.assertIsNone(nodeapps._url_and_note('house', {'port': 3900, 'page': '/'}, 'active', [])[1])

    def test_log_and_pause_of_the_unit(self):
        """The shell lines of the unit, run as systemd runs them, but without the pauses"""
        path = os.path.join(os.environ['XDG_RUNTIME_DIR'], 'avakiosc-x')

        def run(script, **env):
            r = subprocess.run(['sh', '-c', 'sleep() { echo "sleep $1"; }\n' + script, 'sh', path], capture_output=True, text=True,
                               env=dict(os.environ, **env), check=True)
            return r.stdout.splitlines()
        stamp = r'── \d{4}-\d\d-\d\d \d\d:\d\d:\d\d '
        out = run(nodeapps.BEFORE_START)
        self.assertEqual(out[0], 'sleep 0')
        self.assertRegex(out[1], stamp + 'started ──$')
        for delay, slept in zip((2, 4, 8, 16, 32, 60, 60), (0, 2, 6, 14, 30, 58, 58)):
            [line] = run(nodeapps.AFTER_END, EXIT_CODE='exited', EXIT_STATUS='1')
            self.assertRegex(line, stamp + rf'ended \(exit 1\), starts again in {delay} s ──$')
            self.assertEqual(run(nodeapps.BEFORE_START)[0], f'sleep {slept}')
        self.assertEqual(run(nodeapps.AFTER_END, EXIT_CODE='killed', EXIT_STATUS='TERM'), [])   # Stop
        self.assertEqual(run(nodeapps.AFTER_END, EXIT_CODE='', EXIT_STATUS=''), [])
        with open(path + '.since', 'w') as f:
            f.write(str(int(nodeapps._since_boot()) - 61))   # it ran for a while
        [line] = run(nodeapps.AFTER_END, EXIT_CODE='killed', EXIT_STATUS='KILL')
        self.assertRegex(line, r'ended \(SIGKILL\), starts again in 2 s')
        self.assertNotIn('mv -f', nodeapps.UNIT_TEMPLATE)   # the log is not lost at a restart
        # the launcher asks for a new start after a change of the App data
        line = re.search(r"^ExecStart=/bin/sh -c '(.*)'$", nodeapps.UNIT_TEMPLATE, re.M)[1].replace('$$', '$').replace('%%', '%')
        fake = 'n=0; setsid() { n=$((n + 1)); [ $n = 1 ] && return 75; return 0; }\n'
        r = subprocess.run(['sh', '-c', fake + line], capture_output=True, text=True, env=dict(os.environ, AVK_LAUNCH='x'), check=True)
        again, started = r.stdout.splitlines()
        self.assertRegex(again, stamp + r'ended \(exit 75\), starts again in 0 s ──$')
        self.assertRegex(started, stamp + 'started ──$')
        if shutil.which('systemd-analyze'):
            unit = os.path.join(BASE, 'avakiosc-app@.service')
            os.makedirs(os.path.join(nodeapps.APPS_DIR, 'x'), exist_ok=True)
            with open(unit, 'w') as f:
                f.write(nodeapps.UNIT_TEMPLATE)
            r = subprocess.run(['systemd-analyze', '--user', 'verify', unit],
                               capture_output=True, text=True)
            self.assertNotRegex(r.stdout + r.stderr, r'avakiosc-app@[^\n]*(Unknown|Invalid|Failed to parse|Unbalanced|ignoring)')

    def test_app_that_opens_another_port_first(self):
        for uptime, port in ((5, 3900), (nodeapps.PORT_GRACE + 1, 4000)):
            with mock.patch.object(nodeapps, '_uptime', return_value=uptime):
                url, note = nodeapps._url_and_note('house', {'port': 3900, 'page': '/'}, 'active', [4000])
            self.assertEqual((url, bool(note)), (f'http://localhost:{port}/', port == 4000))

    def test_pages(self):
        self.install(name='house')
        self.assertEqual(nodeapps.url('house'), 'http://localhost:3900/')
        self.assertEqual(nodeapps.url('house', '/bar'), 'http://localhost:3900/bar')
        self.assertEqual(nodeapps.page('house'), '')
        for page in ('bar', '//example.com', '/\\example.com', 'http://example.com', '', 1):
            with self.assertRaisesRegex(nodeapps.AppError, 'start with /'):
                nodeapps.url('house', page)

    def test_app_that_hangs(self):
        self.install(name='house')
        self.did()
        self.state = 'active'
        beats = {}
        def beat(text):
            with open(os.path.join(os.environ['XDG_RUNTIME_DIR'], 'avakiosc-house.beat'), 'w') as f:
                f.write(text)
        def check(times):
            for _ in range(times):
                nodeapps._end_hung_apps(beats)
            return self.did()
        self.assertEqual(check(50), [])   # no beat yet, or an app without
        for i in range(50):
            beat(str(i))
            self.assertEqual(check(1), [])
        self.assertEqual(check(nodeapps.MISSED_BEATS), [])
        self.state = 'inactive'
        self.assertEqual(check(1), [])   # stopped
        self.state = 'active'
        self.assertEqual(check(1), ['kill --signal=SIGKILL house'])
        self.assertEqual(check(nodeapps.MISSED_BEATS), [])   # has time to start


class Settings(unittest.TestCase):
    """A damaged or empty config.yaml must lose neither the login nor the kind of browser"""

    GOOD = {'start_url': 'http://website/', 'web_user': 'me', 'web_pass': 'own', 'browser_engine': 'wpe', 'osc_port': 9001}

    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.path = os.path.join(self.folder, 'config.yaml')
        for name, new in (('DIRECT_VIDEO_BROWSER', '/nowhere'),):
            patch = mock.patch.object(nodeapps, name, new)
            patch.start()
            self.addCleanup(patch.stop)

    def write(self, text, path=''):
        with open(self.path + path, 'w') as f:
            f.write(text)

    def read(self, path=''):
        with open(self.path + path) as f:
            return f.read()

    def load(self):
        with self.assertLogs('avakiosc', 'ERROR') as log:
            cfg = nodeapps.load_config(self.path)
        return cfg, '\n'.join(log.output)

    def test_the_last_good_file_is_kept_and_comes_back(self):
        nodeapps.write_config(self.path, self.GOOD)
        os.chmod(self.path, 0o640)
        self.assertEqual(nodeapps.load_config(self.path), self.GOOD)
        self.assertEqual((self.read('.last'), os.stat(self.path + '.last').st_mode & 0o777), (self.read(), 0o640))
        number = os.stat(self.path + '.last').st_ino
        nodeapps.load_config(self.path)
        self.assertEqual(os.stat(self.path + '.last').st_ino, number)   # not written again
        nodeapps.change_config(self.path, {'reset_time': 5})
        self.assertEqual(self.read('.last'), self.read())
        os.chmod(self.path, 0o640)
        for text in ('', 'web_pass: [', '- a\n'):
            self.write(text)
            self.assertEqual(self.load()[0], dict(self.GOOD, reset_time=5))
            self.assertEqual((self.read('.bad'), self.read(), os.stat(self.path).st_mode & 0o777), (text, self.read('.last'), 0o640))

    def test_a_change_to_an_empty_file_keeps_everything_else(self):
        nodeapps.write_config(self.path, self.GOOD)
        nodeapps.load_config(self.path)
        self.write('')
        with self.assertLogs('avakiosc', 'ERROR'):
            nodeapps.change_config(self.path, {'reset_time': 5})
        self.assertEqual(yaml.safe_load(self.read()), dict(self.GOOD, reset_time=5))

    def test_without_the_last_one_what_can_be_read_is_taken(self):
        for last in (None, '', 'a: ['):
            if last is not None:
                self.write(last, '.last')
            self.write('web_user: me\nweb_pass: changeme\nbrowser_engine: wpe\nosc_port: words\nallowed_ips:\n- 192.0.2.7\nstart_url: "cut\n')
            cfg, log = self.load()
            self.assertEqual([cfg[k] for k in ('web_user', 'web_pass', 'browser_engine', 'osc_port', 'allowed_ips', 'start_url')],
                             ['me', 'changeme', 'wpe', 9000, ['192.0.2.7'], 'https://example.com'])
            self.assertEqual(yaml.safe_load(self.read('.last')), cfg)
            os.remove(self.path + '.last')

    def test_a_file_that_lost_its_end_is_not_taken(self):
        full = dict(nodeapps.DEFAULT_CONFIG, web_user='me', web_pass='own-password', web_port=8088, browser_engine='chromium',
                    display_server='wayland')
        nodeapps.write_config(self.path, full)
        nodeapps.load_config(self.path)
        text = self.read()
        cuts = [text.index(f'\n{key}:') + 1 for key in ('display_server', 'web_pass', 'web_port', 'web_user')]
        cuts += [text.index('own-password') + 3, len(text) - 2]
        for cut in cuts:
            self.write(text[:cut])
            self.assertEqual(self.load()[0], full, text[:cut][-40:])
            self.assertEqual((self.read(), self.read('.last')), (text, text))
        self.write(text[:-1])   # only the last line end is gone
        self.assertEqual(nodeapps.load_config(self.path), full)
        self.write(text.replace('allowed_ips: []\n', ''))   # taken out by hand
        self.assertNotIn('allowed_ips', nodeapps.load_config(self.path))
        self.assertEqual(self.read('.last'), self.read())

    def test_a_line_taken_out_by_hand_keeps_the_other_changes(self):
        nodeapps.write_config(self.path, self.FULL)
        nodeapps.load_config(self.path)
        edited = dict(self.FULL, start_url='http://new/', web_pass='new-password', allowed_ips=['192.0.2.9'])
        del edited['chrome_cmd_template']
        self.write(yaml.safe_dump(edited))
        cfg, log = self.load()
        expected = dict(edited, chrome_cmd_template=self.FULL['chrome_cmd_template'])
        self.assertEqual((cfg, yaml.safe_load(self.read()), yaml.safe_load(self.read('.last'))), (expected,) * 3)
        self.assertFalse(os.path.exists(self.path + '.bad'))
        self.assertNotIn('new-password', log)

    def test_a_login_taken_out_stays_in_the_last_one_when_nothing_can_be_written(self):
        nodeapps.write_config(self.path, self.FULL)
        nodeapps.load_config(self.path)
        kept = self.read('.last')
        self.write(yaml.safe_dump({key: value for key, value in dict(self.FULL, reset_time=7).items() if key != 'web_pass'}))

        def full(*args, **kwargs):
            raise OSError(28, 'No space left on device')
        with mock.patch.object(nodeapps.tempfile, 'mkstemp', full):
            for _ in range(2):
                cfg = self.load()[0]
                self.assertEqual((cfg['web_pass'], cfg['reset_time']), ('own-password', 7))
        self.assertEqual(self.read('.last'), kept)

    def test_a_file_that_is_being_saved_is_left_alone(self):
        nodeapps.write_config(self.path, self.FULL)
        nodeapps.load_config(self.path)
        saved = yaml.safe_dump(dict(self.FULL, reset_time=7))
        self.write('')
        with mock.patch.object(nodeapps.time, 'sleep', lambda seconds: self.write(saved)):
            self.assertEqual(nodeapps.load_config(self.path)['reset_time'], 7)
        self.assertEqual((self.read(), os.path.exists(self.path + '.bad')), (saved, False))

    FULL = dict(nodeapps.DEFAULT_CONFIG, web_user='me', web_pass='own-password', browser_engine='chromium', display_server='x11')

    def test_a_lost_password_is_not_the_one_everybody_knows(self):
        self.write('x: [\nweb_pass: chang')   # cut off in the middle
        cfg, log = self.load()
        self.assertEqual(cfg['web_user'], 'admin')
        self.assertGreaterEqual(len(cfg['web_pass']), 12)
        self.assertNotIn(cfg['web_pass'], log)
        self.assertEqual(nodeapps.load_config(self.path)['web_pass'], cfg['web_pass'])

    def test_the_browser_that_is_installed(self):
        for report, programs, expected in (('  Installed    : cage (gpu)\n', (), ('chromium', 'wayland', 'chromium ')),
                                           ('  Installed    : wpe (drm)\n', ('cage',), ('wpe', 'x11', 'chromium ')),
                                           ('  Installed    : chrome (gpu)\n', (), ('chromium', 'x11', 'google-chrome-stable ')),
                                           ('', ('cage', 'chromium'), ('chromium', 'wayland', 'chromium ')),
                                           ('', ('cog',), ('wpe', 'x11', 'chromium ')),
                                           ('', ('chromium',), ('chromium', 'x11', 'chromium '))):
            with open(os.path.join(self.folder, 'hardware-report.txt'), 'w') as f:
                f.write(report)
            with mock.patch.object(nodeapps.shutil, 'which', lambda name: name if name in programs else None):
                found = nodeapps._installed_browser(self.folder)
            self.assertEqual((found['browser_engine'], found['display_server']), expected[:2])
            self.assertTrue(found['chrome_cmd_template'].startswith(expected[2]) and '{debug}' in found['chrome_cmd_template'] and "'{url}'" in found['chrome_cmd_template'])
        with mock.patch.object(nodeapps, 'DIRECT_VIDEO_BROWSER', __file__):
            self.assertIn(__file__ + ' ', nodeapps._installed_browser(self.folder)['chrome_cmd_template'])

    def test_a_folder_that_cannot_be_written(self):
        nodeapps.write_config(self.path, self.GOOD)
        nodeapps.load_config(self.path)
        self.write('a: [')

        def refused(*args, **kwargs):
            raise PermissionError(13, 'Permission denied')
        with mock.patch.object(nodeapps.tempfile, 'mkstemp', refused):
            self.assertEqual(self.load()[0], self.GOOD)
        self.assertEqual(self.read(), 'a: [')   # it could not be kept as .bad, so it stays

    def test_a_file_that_cannot_be_read_is_not_damaged(self):
        with self.assertRaises(FileNotFoundError):
            nodeapps.load_config(self.path)
        os.mkdir(self.path)
        with self.assertRaises(IsADirectoryError):
            nodeapps.load_config(self.path)
        self.assertEqual(os.listdir(self.folder), ['config.yaml'])

    def test_both_programs_at_once(self):
        nodeapps.write_config(self.path, self.GOOD)
        nodeapps.load_config(self.path)
        code = ('import sys; sys.path.insert(0, sys.argv[2]); import nodeapps; sys.stdin.read(); '
                'print(nodeapps.load_config(sys.argv[1])["web_pass"])')
        for last in (True, False):
            if not last:
                os.remove(self.path + '.last')
            self.write('web_pass: [')
            both = [subprocess.Popen([sys.executable, '-B', '-c', code, self.path, os.path.dirname(nodeapps.__file__)],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) for _ in range(6)]
            for one in both:
                one.stdin.close()
            found = {one.stdout.read() for one in both}
            self.assertEqual([one.wait() for one in both], [0] * len(both))
            self.assertEqual((len(found), self.read('.bad')), (1, 'web_pass: ['))
            self.assertEqual(found, {yaml.safe_load(self.read())['web_pass'] + '\n'})


if __name__ == '__main__':
    try:
        unittest.main()
    finally:
        shutil.rmtree(BASE, ignore_errors=True)
