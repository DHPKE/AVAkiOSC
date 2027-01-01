"""What the Linux kiosk and the desktop app have to take in the same way: python3 test/shared_test.py. For the desktop app: config.test.js"""
import json, os, sys, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'app'))
import nodeapps

with open(os.path.join(HERE, 'shared.json'), encoding='utf-8') as f:
    SHARED = json.load(f)


class Shared(unittest.TestCase):
    def test_version(self):
        with open(os.path.join(HERE, '..', 'package.json'), encoding='utf-8') as f:
            self.assertEqual(nodeapps.VERSION, json.load(f)['version'])

    def test_urls(self):
        for value, url in SHARED['urls']:
            with self.subTest(value=value):
                if url is None:
                    self.assertRaises(nodeapps.AppError, nodeapps.check_url, value)
                else:
                    self.assertEqual(nodeapps.check_url(value), url)

    def test_switches(self):
        for value, is_on in SHARED['switches']:
            self.assertIs(nodeapps.is_on(value), is_on, value)

    def test_allowed_ips(self):
        for value, address, is_allowed in SHARED['allowed_ips']:
            self.assertEqual(nodeapps.is_ip_allowed(address, value), is_allowed, (value, address))


if __name__ == '__main__':
    unittest.main()
