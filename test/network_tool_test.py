"""IP settings of the Linux kiosk, without changing any: python3 test/network_tool_test.py"""
import importlib.util, os, tempfile, unittest
from unittest import mock

path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'app', 'network-tool.py')
spec = importlib.util.spec_from_file_location('network_tool', path)
net = importlib.util.module_from_spec(spec)
spec.loader.exec_module(net)

NETPLAN_DHCP = """[Match]
Name=e*

[Network]
DHCP=yes
LinkLocalAddressing=ipv6
IPv6PrivacyExtensions=yes

[DHCP]
RouteMetric=100
"""
NETPLAN_STATIC = """[Match]
Name=end0

[Network]
Address=10.0.0.5/24
Address=fd00::5/64
DNS=10.0.0.1

[Route]
Destination=0.0.0.0/0
Gateway=10.0.0.1

[Route]
Destination=10.9.0.0/16
Gateway=10.0.0.2

[Route]
Destination=::/0
Gateway=fd00::1
"""
MANUAL = {'mode': 'manual', 'address': '10.0.0.7', 'prefix': '24', 'gateway': '10.0.0.1', 'dns': ['10.0.0.1', '9.9.9.9']}
AUTO = {'mode': 'auto', 'address': '', 'prefix': '', 'gateway': '', 'dns': []}


class Check(unittest.TestCase):
    def setUp(self):
        patches = [mock.patch.object(net, 'live', return_value={'address': '10.0.0.5'}), mock.patch.object(net, 'run', return_value='')]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_good(self):
        self.assertEqual(net.check('end0', 'manual', '10.0.0.7/24', '10.0.0.1', '10.0.0.1, 9.9.9.9'), MANUAL)
        self.assertEqual(net.check('end0', 'manual', '10.0.0.7/24')['gateway'], '')

    def test_refused(self):
        for address, gateway, dns in (('', '', ''), ('10.0.0.7', '', ''), ('10.0.0.7/33', '', ''), ('10.0.0.7/x', '', ''), ('10.0.0/24', '', ''),
                                      ('10.0.0.7\nDNS=1.1.1.1/24', '', ''), ('10.0.0.255/24', '', ''), ('10.0.0.0/24', '', ''), ('127.0.0.1/8', '', ''),
                                      ('224.0.0.1/24', '', ''), ('10.0.0.7/24', '10.0.1.1', ''), ('10.0.0.7/24', '10.0.0.7', ''),
                                      ('10.0.0.7/24', 'x', ''), ('10.0.0.7/24', '', '9.9.9'), ('fd00::7/64', '', '')):
            with self.subTest(address=address, gateway=gateway, dns=dns), self.assertRaises(net.Refused):
                net.check('end0', 'manual', address, gateway, dns)

    def test_address_of_another_device(self):
        net.run.return_value = '1 received'
        with self.assertRaisesRegex(net.Refused, 'already uses'):
            net.check('end0', 'manual', '10.0.0.7/24')
        net.check('end0', 'manual', '10.0.0.5/24')   # its own


class Networkd(unittest.TestCase):
    def text(self, new, old):
        return net.Networkd('end0').text(new, old)

    def read(self, text, status=None):
        backend = net.Networkd('end0')
        with mock.patch.object(backend, 'old_text', return_value=text), mock.patch.object(backend, 'status', return_value=status or {}):
            return backend.settings()

    def test_dhcp_to_manual_and_back(self):
        manual = self.text(MANUAL, NETPLAN_DHCP)
        for line in ('Name=end0', 'DHCP=ipv6', 'Address=10.0.0.7/24', 'Gateway=10.0.0.1', 'DNS=10.0.0.1', 'DNS=9.9.9.9', 'IPv6PrivacyExtensions=yes', 'RouteMetric=100'):
            self.assertIn(line, manual.splitlines())
        self.assertNotIn('e*', manual)
        self.assertEqual(self.read(manual), MANUAL)
        auto = self.text(AUTO, manual)
        self.assertIn('DHCP=yes', auto)
        self.assertNotIn('10.0.0', auto)
        self.assertEqual(self.read(auto, {'DNS': [{'Family': 2, 'Address': [8, 8, 8, 8]}]}), {**AUTO, 'dns': ['8.8.8.8']})

    def test_other_routes_and_ipv6_stay(self):
        text = self.text(MANUAL, NETPLAN_STATIC)
        self.assertNotIn('0.0.0.0/0', text)
        self.assertNotIn('10.0.0.5', text)
        for part in ('10.9.0.0/16', '::/0', 'fd00::5/64', 'DHCP=no'):
            self.assertIn(part, text)

    def test_unreadable_file_is_not_manual(self):
        backend = net.Networkd('end0')
        with mock.patch.object(backend, 'status', return_value={'NetworkFile': '/nowhere/x.network'}), self.assertRaises(net.Refused):
            backend.settings()


class Interfaces(unittest.TestCase):
    def test_only_the_own_part_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            file = os.path.join(folder, 'interfaces')
            before = 'auto lo\niface lo inet loopback\n\nauto wlan0\niface wlan0 inet dhcp\n    wpa-psk secret\n\nauto eth0\niface eth0 inet dhcp\n'
            net.write(file, before)
            backend = net.Interfaces('wlan0')

            def find():
                lines = net.read(file).splitlines()
                start = lines.index(next(line for line in lines if line.startswith('iface wlan0')))
                return file, start, lines.index('auto eth0')
            with mock.patch.object(backend, 'find', find), mock.patch.object(net.shutil, 'which', return_value='/sbin/resolvconf'):
                backend.keep(backend.prepare(MANUAL))
                text = net.read(file)
                self.assertIn('iface wlan0 inet static\n    address 10.0.0.7/24\n    gateway 10.0.0.1\n    dns-nameservers 10.0.0.1 9.9.9.9\n    wpa-psk secret\n', text)
                self.assertTrue(text.startswith('auto lo\n') and text.endswith('auto eth0\niface eth0 inet dhcp\n'))
                self.assertEqual(backend.settings(), MANUAL)
                backend.keep(backend.prepare(AUTO))
                self.assertEqual(net.read(file).replace('\n\n', '\n'), before.replace('\n\n', '\n'))


if __name__ == '__main__':
    unittest.main()
