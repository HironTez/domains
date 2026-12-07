import unittest

from domains import locks, services
from domains.model import Domain
from domains.platform.services import Systemd, Unit, _quote
from domains.util import Fail

from helpers import MachineTest, simple

PINNED = 'registry.example/app:1@sha256:' + '0' * 64


class Spec(MachineTest):
    def setUp(self):
        super().setUp()
        self.host('server', 'kind = "ssh"\naddress = "server.example.net"\n')

    def spec(self, toml, extra='\n[hosts.server]\nuser = "svc"\n', name='one'):
        self.domain(name, {**simple(extra=extra), 'services/s.toml': toml})
        dom = Domain(name)
        locks.lock(dom)
        return services.spec(dom, 's')

    def refused(self, toml, pattern):
        with self.assertRaisesRegex(Fail, pattern):
            self.spec(toml)

    def test_a_valid_image_service(self):
        s = self.spec(f'image = "{PINNED}"\nports = ["20010:80"]\nenv = {{ DEBUG = true }}\n'
                      'secrets = ["TOKEN"]\npodman_args = ["--init"]\n')
        self.assertEqual(s['publish'], [(20010, 80)])
        self.assertEqual(s['env'], {'DEBUG': 'true'})
        self.assertEqual(s['args'], ['--init'])

    def test_exactly_one_source(self):
        self.refused('command = ["x"]\n', 'exactly one of')
        self.refused(f'image = "{PINNED}"\nproject = "app"\ncommand = ["x"]\n', 'exactly one of')

    def test_images_must_be_pinned(self):
        self.refused('image = "registry.example/app:latest"\n', 'must be pinned')

    def test_project_services(self):
        self.refused('project = "app"\n', 'needs command')
        self.refused('project = "ghost"\ncommand = ["x"]\n', 'not a project')
        self.refused('project = "app"\ncommand = ["x"]\nworkdir = "../other"\n', 'workdir must be relative')
        self.refused('project = "app"\ncommand = ["x"]\nworkdir = "/etc"\n', 'workdir must be relative')
        self.refused('project = "app"\ncommand = ["x"]\nhost = "server"\n', 'run on this machine')

    def test_ports_stay_in_the_domain_range(self):
        self.refused(f'image = "{PINNED}"\nports = ["30000:80"]\n', '30000')

    def test_hosts_must_be_declared(self):
        self.refused(f'image = "{PINNED}"\nhost = "elsewhere"\n', 'not a host of one')
        self.refused(f'image = "{PINNED}"\nhost = "../x"\n', 'bad host')

    def test_reach_into_another_domain_needs_its_consent(self):
        self.domain('other', simple('[20100, 20199]'))
        locks.lock(Domain('other'))
        self.refused(f'image = "{PINNED}"\nreach = [20150]\n', 'belongs to domain other')

    def test_env_secrets_volumes_args(self):
        self.refused(f'image = "{PINNED}"\nenv = {{ A = "1" }}\nsecrets = ["A"]\n', 'both in env and secrets')
        self.refused(f'image = "{PINNED}"\nenv = {{ "bad-key" = "1" }}\n', 'bad env entry')
        self.refused(f'image = "{PINNED}"\nenv = {{ A = "x\\ny" }}\n', 'bad env entry')
        self.refused(f'image = "{PINNED}"\nvolumes = {{ data = "/a/../b" }}\n', 'volumes map')
        self.refused(f'image = "{PINNED}"\nvolumes = {{ data = "relative" }}\n', 'volumes map')
        self.refused(f'image = "{PINNED}"\nvolumes = {{ a = "/x", b = "/x" }}\n', 'two volumes')
        for arg in ('--privileged', '--volume=/:/host', '--network=host', '--cap-add=ALL'):
            with self.subTest(arg=arg):
                self.refused(f'image = "{PINNED}"\npodman_args = ["{arg}"]\n', 'not allowed')

    def test_unknown_keys(self):
        self.refused(f'image = "{PINNED}"\nprivileged = true\n', 'unknown keys privileged')

    def test_consumers_only_in_shared_domains(self):
        self.refused(f'image = "{PINNED}"\nconsumers = ["x"]\n', 'only for services of a shared domain')

    def test_a_port_claimed_twice_invalidates_both(self):
        self.domain('one', {**simple(),
                            'services/a.toml': f'image = "{PINNED}"\nports = ["20010:80"]\n',
                            'services/b.toml': f'image = "{PINNED}"\nports = ["20010:81"]\n'})
        dom = Domain('one')
        locks.lock(dom)
        valid, problems = services.specs(dom, quiet=True)
        self.assertEqual((valid, sorted(problems)), ({}, ['a', 'b']))


class Units(unittest.TestCase):
    def test_quote(self):
        self.assertEqual(_quote('plain'), 'plain')
        self.assertEqual(_quote('a b'), '"a b"')
        self.assertEqual(_quote('50%'), '"50%%"')
        self.assertEqual(_quote('$HOME'), '"$$HOME"')
        self.assertEqual(_quote('say "hi"'), '"say \\"hi\\""')
        self.assertEqual(_quote(''), '""')

    def test_service_unit(self):
        text = Systemd().render(Unit('domain-svc-a.b', 'svc', ['/usr/bin/x', 'a b'],
                                     stop_command=['/usr/bin/stop'], env={'K': 'v w'}))
        self.assertIn('ExecStart=/usr/bin/x "a b"\n', text)
        self.assertIn('ExecStop=/usr/bin/stop\n', text)
        self.assertIn('Environment="K=v w"\n', text)
        self.assertIn('Restart=always\n', text)
        self.assertIn('WantedBy=default.target\n', text)

    def test_oneshot_timer_unit(self):
        unit = Unit('domain-x', 'x', ['/bin/true'], oneshot=True, timer='daily', timer_boot='5min')
        manager = Systemd()
        service = manager.render(unit)
        self.assertIn('Type=oneshot', service)
        self.assertNotIn('Restart=', service)
        self.assertNotIn('[Install]', service)
        timer = manager.render_timer(unit)
        self.assertIn('[Timer]', timer)
        self.assertIn('5min', timer)
        self.assertIn('daily', timer)

    def test_no_line_injection(self):
        # A newline would end the directive and start another one, run by the user's systemd.
        for unit in (Unit('u', 'd', ['/bin/echo', 'a\nExecStartPre=/bin/evil']),
                     Unit('u', 'd', ['/bin/true'], env={'K': 'v\rx'}),
                     Unit('u', 'd\nExecStartPre=/bin/evil', ['/bin/true'])):
            with self.subTest(unit=unit), self.assertRaisesRegex(Fail, 'control character'):
                Systemd().render(unit)


if __name__ == '__main__':
    unittest.main()
