import contextlib
import io
import json
import tomllib
import unittest
from unittest import mock

from domains import install
from domains.model import Domain

from helpers import MachineTest, BASE

OLD = {
    **BASE,
    'projects/app/project.toml': 'scope = "base"\n',
    'domain.toml': '''\
        # acme: the old layout
        image = "registry.example/img:1"

        [phone]
        ports = [20000, 20099]
        uid = 2901
        memory = "2g"
        size_gb = 16
        android_user = 10
        ''',
    'services/api.toml': '''\
        # the api
        project = "app"
        command = ["run"]
        ports = ["20010:8080"]
        host_ports = [20020]
        phone = true
        ''',
    'phone/db.toml': '''\
        image = "registry.example/db:1@sha256:00"
        ports = ["20020:5432"]
        volumes = { "/var/lib/db" = "data" }
        ''',
    'phone/db.Containerfile': 'FROM scratch\n',
}


class Migrate(MachineTest):
    def setUp(self):
        super().setUp()
        self.decl = self.domain('old', OLD)
        quiet = contextlib.ExitStack()
        quiet.enter_context(contextlib.redirect_stdout(io.StringIO()))
        quiet.enter_context(mock.patch.object(install, 'log'))
        self.addCleanup(quiet.close)
        (self.root / 'old' / 'data' / 'state' / 'phone-lock.json').write_text(
            json.dumps({'ports': [20000, 20099], 'uid': 2901, 'android_user': 10}))
        state = self.root / 'old' / 'data' / 'state'
        (state / 'services.json').write_text(json.dumps({'api': 'abc123', 'new': {'hash': 'h', 'image': 'i'}}))
        (state / 'phone-backups.json').write_text(json.dumps({'db': {'time': 1.0, 'file': 'db-1.sql.zst', 'bytes': 9}}))
        (state / 'phone-apps.json').write_text(json.dumps({'packages': ['org.example.app']}))

    def snapshot(self):
        return {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob('*') if p.is_file()}

    def test_dry_run_writes_nothing(self):
        before = self.snapshot()
        install.migrate('old', dry_run=True)
        self.assertEqual(self.snapshot(), before)

    def test_rewrite(self):
        engine = mock.Mock(return_value=mock.Mock(stdout=''))
        with mock.patch.object(install, 'engine', return_value=engine):
            install.migrate('old')
        text = (self.decl / 'domain.toml').read_text()
        self.assertTrue(text.startswith('# acme: the old layout'), 'leading comments are kept')
        conf = tomllib.loads(text)
        self.assertEqual(conf['schema'], 1)
        self.assertEqual(conf['ports'], [20000, 20099])
        self.assertEqual(conf['hosts'], {'phone': {'uid': 2901, 'memory': '2g', 'size_gb': 16}})
        self.assertEqual(conf['devices'], {'phone': {'android_user': 10}})
        self.assertNotIn('phone', conf)

        api = tomllib.loads((self.decl / 'services' / 'api.toml').read_text())
        self.assertEqual(api['reach'], [20020])
        self.assertNotIn('phone', api)
        self.assertNotIn('host_ports', api)
        db = tomllib.loads((self.decl / 'services' / 'db.toml').read_text())
        self.assertEqual(db['host'], 'phone')
        self.assertEqual(db['volumes'], {'data': '/var/lib/db'})
        self.assertEqual(db['reach'], [20010], 'phone = true services become reach of phone services')
        self.assertTrue((self.decl / 'services' / 'db.Containerfile').is_file())
        self.assertFalse((self.decl / 'phone').exists())

        dom = Domain('old')
        self.assertEqual(dom.problems, [])
        self.assertEqual(dom.state('lock'), {'ports': [20000, 20099],
                                             'hosts': {'phone': {'uid': 2901, 'memory': '4g', 'size_gb': 32}},
                                             'devices': {'phone': {'android_user': 10}}})
        # the older version's records, in the names and forms this version reads
        self.assertEqual(dom.state('services'), {'api': {'hash': 'abc123'}, 'new': {'hash': 'h', 'image': 'i'}})
        self.assertEqual(dom.state('backups'), {'db': {'time': 1.0, 'file': 'db-1.sql.zst', 'bytes': 9}})
        self.assertEqual(dom.state('device-phone-apps'), {'packages': ['org.example.app']})
        self.assertFalse((self.root / 'old' / 'data' / 'state' / 'phone-apps.json').exists())

    def test_second_run_is_a_no_op(self):
        engine = mock.Mock(return_value=mock.Mock(stdout=''))
        with mock.patch.object(install, 'engine', return_value=engine):
            install.migrate('old')
            after = self.snapshot()
            install.migrate('old')
        self.assertEqual(self.snapshot(), after)


if __name__ == '__main__':
    unittest.main()
