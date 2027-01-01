"""The test picture and the waiting page of the Linux kiosk: python3 test/kiosk_page_test.py"""
import os, sys, tempfile, unittest
from unittest import mock
from urllib.parse import unquote

for name in ('pythonosc', 'pythonosc.dispatcher', 'pythonosc.osc_server', 'pychrome', 'websocket'):
    sys.modules.setdefault(name, mock.MagicMock())
sys.modules['pythonosc.osc_server'].BlockingOSCUDPServer = type('Server', (), {})
REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path.insert(0, os.path.join(REPO, 'app'))
os.environ['LOGS_DIRECTORY'] = tempfile.mkdtemp()
os.environ['XDG_RUNTIME_DIR'] = tempfile.mkdtemp()
import avakiosc as avk


def read(*path):
    with open(os.path.join(REPO, *path), encoding='utf-8') as f:   # turns CRLF into LF
        return f.read()


def page(url):
    return unquote(url.split(',', 1)[1])


class TestPicture(unittest.TestCase):
    def picture(self, addresses, name='Foyer'):
        avk.state['config'] = {'mdns_name': name}
        with mock.patch.object(avk, 'ip_addresses', return_value=addresses):
            return page(avk.test_picture_url())

    def test_same_text_as_the_desktop_app(self):
        self.assertEqual(avk.TEST_PICTURE, read('electron', 'test-picture.html'))

    def test_name_and_addresses(self):
        text = self.picture(['10.0.0.1', '10.0.0.2'])
        self.assertIn('<div class="name">Foyer</div>', text)
        self.assertIn('<div class="ips"><div class="ip">10.0.0.1</div><div class="ip">10.0.0.2</div></div>', text)
        self.assertNotIn('__NAME__', text)
        self.assertNotIn('__ADDRESSES__', text)

    def test_no_network_and_odd_names(self):
        text = self.picture([], '<b> __ADDRESSES__ & $&')
        self.assertIn('<div class="ip">No network</div>', text)
        self.assertIn('<div class="name">&lt;b&gt; __ADDRESSES__ &amp; $&amp;</div>', text)

    def test_ipv4_only(self):
        with mock.patch.object(avk.subprocess, 'check_output', return_value='10.0.0.1 127.0.1.1 fd00::1 192.168.1.2 \n'):
            self.assertEqual(avk.ip_addresses(), ['10.0.0.1', '192.168.1.2'])


class WaitingPage(unittest.TestCase):
    def test_looks_like_the_desktop_one(self):
        desktop = read('electron', 'apps', 'page-loader.js')
        avk.state['app'] = None
        text = page(avk.waiting_page('http://server:3000/x', 'The server <does> not answer yet'))
        for part in ('background:#0d1117', 'border-top-color:#128FCF', 'h1{margin:0;font-size:4vw;font-weight:600}', 'animation:t 1s linear infinite'):
            self.assertIn(part, desktop)
            self.assertIn(part, text)
        self.assertIn('<h1>server:3000</h1><p id="s">The server &lt;does&gt; not answer yet</p>', text)
        avk.state['app'] = {'name': 'demo'}
        self.assertIn('<h1>demo</h1>', page(avk.waiting_page('http://localhost:3001/', 'x')))

    def test_password_of_an_address_is_not_shown(self):
        avk.state['app'] = None
        self.assertNotIn('geheim', page(avk.waiting_page('http://me:geheim@server/', 'x')))


if __name__ == '__main__':
    unittest.main(warnings='ignore')
