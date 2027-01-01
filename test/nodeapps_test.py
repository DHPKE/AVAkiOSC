#!/usr/bin/env python3
"""App manager of the Debian kiosk: python3 test/nodeapps_test.py (Linux, needs PyYAML and Node.js in the PATH)"""

import io, json, os, shutil, subprocess, sys, tempfile, unittest, zipfile
from unittest import mock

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


class Apps(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(nodeapps.APPS_DIR, ignore_errors=True)
        self.is_enabled = False
        self.state = 'inactive'
        self.calls = []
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
        self.install(name='house')   # an update
        self.assertEqual(self.did(), ['stop house', 'enable house', 'restart house'])
        nodeapps.apply_enabled(False)
        self.assertEqual(self.did(), [])

    @unittest.skipUnless(webadmin, 'needs Flask')
    def test_load_at_start_can_be_switched_off(self):
        self.install(name='house')
        self.install(dict(PROJECT, **{'project.json': json.dumps({'title': 'Bar', 'server': {'port': 3901}, 'rooms': ['1']})}), 'bar')
        restarts = []
        patch = mock.patch.object(webadmin, 'restart_avakiosc_service', lambda: restarts.append(1))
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
        self.assertEqual((state(), len(restarts)), (('house', ['bar', 'house']), 1))
        self.did()
        call('POST', 'apps/bar/home', {'enabled': False})   # was not on
        self.assertEqual((state(), self.did()), (('house', ['bar', 'house']), []))
        call('POST', 'apps/house/home', {'enabled': False})
        self.assertEqual((state(), self.did()), ((None, ['bar']), ['disable house']))
        self.assertEqual(len(restarts), 1)   # the screen stays as it is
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
        with self.assertRaisesRegex(nodeapps.AppError, 'disabled'):
            self.install(files, is_roomwire=False)
        self.is_enabled = True
        self.install(files, 'demo', is_roomwire=False)
        self.assertIsNone(nodeapps.list_apps()[0]['roomwire'])
        self.did()
        self.is_enabled = False
        nodeapps.apply_enabled(False)
        self.assertEqual(self.did(), ['disable --now demo'])
        with self.assertRaisesRegex(nodeapps.AppError, 'disabled'):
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
        steps = 0
        while True:
            self.setUp()
            self.install({**PROJECT, 'server/index.js': '// old'}, 'house')
            left = [steps]
            def cut(real):
                def call(*args, **kwargs):
                    if left[0] == 0:
                        raise PowerCut
                    left[0] -= 1
                    return real(*args, **kwargs)
                return call
            staging = []
            keep = lambda path, **kwargs: staging.append(path) if '.upload-' in path else real_rmtree(path, **kwargs)
            real_rmtree = shutil.rmtree
            try:
                with mock.patch.object(nodeapps.os, 'rename', cut(os.rename)), mock.patch.object(nodeapps.os, 'replace', cut(os.replace)), \
                        mock.patch.object(nodeapps.shutil, 'rmtree', keep), mock.patch.object(nodeapps, '_start_install'):
                    nodeapps.install_upload(package({**PROJECT, 'server/index.js': '// new'}), 'x.zip', 'house', is_roomwire=True)
                is_done = True
            except PowerCut:
                is_done = False
            self.restart_webadmin()
            status, error, code = self.version()
            self.assertEqual((status, code), ('ready', '// old'), f'step {steps}: {error}')
            self.assertTrue(os.path.isfile(os.path.join(nodeapps._work_dir('house'), 'spec.json')), steps)
            self.assertFalse([e for e in os.listdir(nodeapps.APPS_DIR) if e.startswith(('.prev-', '.upload-'))], steps)
            if is_done:
                break
            steps += 1
        self.assertGreater(steps, 4)

    def test_update_with_a_full_disk(self):
        self.install({**PROJECT, 'server/index.js': '// old'}, 'house')
        with mock.patch.object(nodeapps, '_store_spec', side_effect=OSError(28, 'No space left on device')), \
                self.assertRaisesRegex(nodeapps.AppError, 'No space left'):
            self.install({**PROJECT, 'server/index.js': '// new'}, 'house')
        status, error, code = self.version()
        self.assertEqual((status, code), ('ready', '// old'))
        self.assertIn('previous version was put back', error)

        with mock.patch.object(nodeapps.shutil, 'copyfile', side_effect=OSError(28, 'No space left on device')), \
                self.assertRaisesRegex(nodeapps.AppError, 'No space left'):   # one of the first steps
            self.install({**PROJECT, 'server/index.js': '// new'}, 'house')
        status, error, code = self.version()
        self.assertEqual((status, code), ('ready', '// old'))
        self.assertTrue(os.path.isfile(os.path.join(nodeapps._work_dir('house'), 'spec.json')))
        self.assertIn('restart house', self.did()[-1])

    def test_failed_app_stays_with_a_full_disk(self):
        self.install({**PROJECT, 'server/index.js': '// old'}, 'house')
        nodeapps._write_meta('house', dict(nodeapps._read_meta('house'), status='failed'))
        with mock.patch.object(nodeapps, '_write_meta', side_effect=OSError(28, 'No space left on device')), self.assertRaises(nodeapps.AppError):
            self.install({**PROJECT, 'server/index.js': '// new'}, 'house')
        self.assertEqual(self.version()[::2], ('failed', '// old'))

    def test_reinstall_that_cannot_begin(self):
        class PowerCut(BaseException):
            pass
        self.is_enabled = True
        self.install({'index.js': '', 'package.json': '{}', 'node_modules/a/index.js': '// good'}, 'demo', is_roomwire=False)
        nodeapps._write_meta('demo', dict(nodeapps._read_meta('demo'), npm_install=True))
        for error, raised in ((OSError(28, 'No space left on device'), nodeapps.AppError), (PowerCut(), PowerCut)):
            with mock.patch.object(nodeapps, '_write_meta', side_effect=error), self.assertRaises(raised):
                nodeapps.reinstall('demo')
            if raised is PowerCut:
                self.assertFalse(os.path.exists(nodeapps._modules('demo')))
                self.restart_webadmin()
            self.assertEqual(nodeapps.list_apps()[0]['status'], 'ready')
            self.assertTrue(os.path.exists(os.path.join(nodeapps._modules('demo'), 'a', 'index.js')))
            self.assertFalse(os.path.exists(nodeapps._prev_modules('demo')))

    def test_app_that_opens_another_port_first(self):
        for uptime, port in ((5, 3900), (nodeapps.PORT_GRACE + 1, 4000)):
            with mock.patch.object(nodeapps, '_uptime', return_value=uptime):
                url, note = nodeapps._url_and_note('house', {'port': 3900, 'page': '/'}, 'active', [4000])
            self.assertEqual((url, bool(note)), (f'http://localhost:{port}/', port == 4000))

    def test_reinstall_without_internet(self):
        self.is_enabled = True
        self.install({'index.js': '', 'package.json': '{}', 'node_modules/a/index.js': '// good'}, 'demo', is_roomwire=False)
        module = os.path.join(nodeapps.APPS_DIR, 'demo', 'node_modules', 'a', 'index.js')
        nodeapps._write_meta('demo', dict(nodeapps._read_meta('demo'), npm_install=True))
        for is_cut_off in (False, True):
            with mock.patch.object(nodeapps, '_run_tool', side_effect=nodeapps.AppError('no internet')), \
                    mock.patch.object(nodeapps, '_start_install', (lambda name: None) if is_cut_off else nodeapps._start_install):
                nodeapps.reinstall('demo')
                if not is_cut_off:
                    nodeapps._install_threads['demo'].join()
            if is_cut_off:
                self.assertFalse(os.path.exists(module))
                self.restart_webadmin()
            [app] = nodeapps.list_apps()
            self.assertEqual(app['status'], 'ready')
            self.assertIn('previous modules were put back', app['error'])
            self.assertTrue(os.path.exists(module))
            self.assertFalse(os.path.exists(nodeapps._prev_modules('demo')))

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


if __name__ == '__main__':
    try:
        unittest.main()
    finally:
        shutil.rmtree(BASE, ignore_errors=True)
