import os
import unittest
from pathlib import Path
from unittest import mock

from domains import locks, services
from domains.model import Domain, all_domains
from domains.util import Fail

from helpers import MachineTest, simple


class ExampleDomain(MachineTest):
    """examples/acme is the documented reference; it must stay valid."""

    def test_declarations_have_no_problems(self):
        self.example()
        dom = Domain('acme')
        self.assertEqual(dom.problems, [])
        self.assertEqual(sorted(dom.scopes), ['base', 'web'])
        self.assertEqual(sorted(dom.projects), ['shop-api', 'shop-ui'])
        self.assertEqual(dom.chain('web'), ['web', 'base'])
        self.assertEqual(dom.root_scope(), 'base')
        self.assertEqual(dom.project_caches('shop-api'), ['npm'])

    def test_every_service_is_valid(self):
        self.example()
        valid, problems = services.specs(Domain('acme'), quiet=True)
        self.assertEqual(problems, {})
        self.assertEqual(sorted(valid), ['api', 'db', 'web'])
        self.assertEqual(valid['api']['source'], 'project')
        self.assertEqual(valid['api']['reach'], [21300])
        self.assertEqual(valid['db']['volumes'], {'data': '/var/lib/postgresql/data'})
        self.assertEqual((valid['web']['host'], valid['web']['source']), ('server', 'build'))

    def test_lock_takes_ports_and_host_allocation(self):
        self.example()
        lock = locks.lock(Domain('acme'))
        self.assertEqual(lock['ports'], [21000, 21999])
        self.assertEqual(lock['hosts'], {'server': {'user': 'acme-svc'}})


class Parsing(MachineTest):
    def test_problems_are_collected_not_raised(self):
        files = simple()
        files.update({
            'scopes/orphan/Containerfile': 'FROM parent\n',
            'scopes/orphan/scope.toml': 'parent = "missing"\n',
            'scopes/nofile/scope.toml': '',
            'scopes/Bad_Name/Containerfile': 'FROM parent\n',
            'projects/app/project.toml': 'scope = "base"\ncaches = ["nope"]\ntools = ["gone"]\n',
            'projects/noscope/project.toml': '',
            'tools/both.toml': 'image = "x@sha256:00"\nvolume = true\n',
        })
        self.domain('d1', files)
        problems = '\n'.join(Domain('d1').problems)
        for expected in ("scope orphan: unknown parent 'missing'", 'scope nofile: missing Containerfile',
                         'scope Bad_Name', "project app: unknown cache 'nope'",
                         "project app: unknown tool 'gone'", 'project noscope: project.toml needs scope',
                         'tool both: needs exactly one of'):
            self.assertIn(expected, problems)

    def test_older_layout_points_to_migrate(self):
        self.domain('old', {**simple(), 'domain.toml': '[phone]\nuid = 2901\n'})
        self.assertIn('domain migrate old', ' '.join(Domain('old').problems))

    def test_scope_cycle(self):
        files = simple()
        files.update({'scopes/a/Containerfile': 'FROM parent\n', 'scopes/a/scope.toml': 'parent = "b"\n',
                      'scopes/b/Containerfile': 'FROM parent\n', 'scopes/b/scope.toml': 'parent = "a"\n'})
        self.domain('d1', files)
        with self.assertRaisesRegex(Fail, 'scope cycle'):
            Domain('d1').chain('a')

    def test_unknown_and_invalid_names(self):
        with self.assertRaisesRegex(Fail, 'unknown domain'):
            Domain('ghost')
        with self.assertRaises(Fail):
            Domain('../etc')
        with self.assertRaises(Fail):
            Domain('a.b')

    def test_all_domains_lists_only_declared_ones(self):
        self.domain('d1', simple())
        (self.root / 'stray').mkdir()
        (self.root / 'Upper' / 'decl').mkdir(parents=True)
        (self.root / 'Upper' / 'decl' / 'domain.toml').write_text('schema = 1\n')
        self.assertEqual(all_domains(), ['d1'])

    def test_decl_history_is_outside_decl(self):
        self.domain('d1', simple())
        dom = Domain('d1')
        self.assertEqual(dom.decl_git, self.root / 'd1' / 'data' / 'state' / 'decl.git')



class UnreadableDeclarations(MachineTest):
    """Sessions write decl/: a file that is not UTF-8 or can't be read is a problem of its own
    domain, never an error that stops another's."""

    def setUp(self):
        super().setUp()
        self.decl = self.domain('dev', simple())
        self.domain('work', simple())

    def test_a_read_error_is_a_fail_naming_the_file(self):
        from domains.util import read_decl
        with mock.patch.object(Path, 'read_text', side_effect=OSError(5, 'Input/output error')), \
                self.assertRaisesRegex(Fail, r'domain\.toml: Input/output error'):
            read_decl(Path('/x/domain.toml'))

    def test_a_project_file_not_utf8_is_a_problem_of_its_domain(self):
        (self.decl / 'projects' / 'app' / 'project.toml').write_bytes(b'scope = "b\xfcse"\n')
        dom = Domain('dev')
        self.assertNotIn('app', dom.projects)
        self.assertTrue(any('not UTF-8' in p for p in dom.problems), dom.problems)

    def test_a_domain_file_not_utf8_is_a_fail(self):
        (self.decl / 'domain.toml').write_bytes(b'schema = 1\n# \xfc\n')
        with self.assertRaisesRegex(Fail, 'domain.toml: not UTF-8'):
            Domain('dev')

    def test_an_unreadable_project_file_is_a_problem_of_its_domain(self):
        if os.geteuid() == 0:
            self.skipTest('root reads any file')
        path = self.decl / 'projects' / 'app' / 'project.toml'
        path.chmod(0)
        self.addCleanup(path.chmod, 0o600)
        self.assertTrue(any('project app' in p for p in Domain('dev').problems))

    def test_another_domains_bad_files_do_not_stop_a_session_start(self):
        from domains import services
        (self.decl / 'domain.toml').write_bytes(b'schema = 1\nshared = true\n# \xfc\n')
        self.assertEqual(services.consumer_services(Domain('work')), [])


if __name__ == '__main__':
    unittest.main()
