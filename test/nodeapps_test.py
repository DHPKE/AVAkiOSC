#!/usr/bin/env python3
"""App manager of the Debian kiosk: python3 test/nodeapps_test.py (Linux, needs PyYAML and Node.js in the PATH)"""

import io, json, os, shutil, subprocess, sys, tempfile, unittest, zipfile
from unittest import mock

BASE = tempfile.mkdtemp()
os.environ.update(AVAKIOSC_BASE=BASE, XDG_RUNTIME_DIR=tempfile.mkdtemp())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'app'))
import nodeapps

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
