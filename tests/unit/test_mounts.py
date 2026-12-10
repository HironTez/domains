"""What sessions write is never followed out of the domains root: not by a bind mount (the OCI
hook mount_check.py refuses the start), not by a build, not by a read of a declaration."""
import contextlib
import importlib
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

from domains import install, locks, reconcile, services, tools
from domains.model import Domain
from domains.util import (COPY_ENTRY, Fail, decl_bytes, decl_files, read_toml, sha, tree_sha)

from helpers import MachineTest, simple

enginemod = importlib.import_module('domains.platform.engine')     # the package exports a function `engine`

HOOK = enginemod.HOOK


class EngineArgv(MachineTest):
    def setUp(self):
        super().setUp()
        enginemod.reset()
        self.addCleanup(enginemod.reset)
        self.podman = enginemod.engine()

    def test_run_gets_the_hooks_dir_and_the_root_annotation(self):
        argv = self.podman.argv('run', '--rm', '-v', '/a:/b', 'img', 'true')
        run = argv.index('run')
        self.assertEqual(argv[run - 2:run], ['--hooks-dir', str(enginemod.state_home() / 'hooks')])
        for d in enginemod.SYSTEM_HOOKS:
            if os.path.isdir(d):
                self.assertEqual(argv[argv.index(d) - 1], '--hooks-dir')
        self.assertEqual(argv[run + 1:run + 3], ['--annotation', f'domain.root={os.path.abspath(self.root)}'])
        self.assertEqual(argv[run + 3:], ['--rm', '-v', '/a:/b', 'img', 'true'])

    def test_after_global_options_and_for_create(self):
        argv = self.podman.argv('--events-backend', 'file', 'run', '--rm', 'img')
        self.assertIn('--hooks-dir', argv)
        self.assertEqual(argv[argv.index('run') - 2:argv.index('run')], ['--events-backend', 'file'])
        self.assertIn('--annotation', self.podman.argv('--log-level=info', 'create', 'img'))

    def test_other_commands_are_unchanged(self):
        for args in (('build', '.'), ('exec', 'x', 'true'), ('image', 'exists', 'run'), ('unshare', 'tar'), ()):
            self.assertEqual(self.podman.argv(*args), [self.podman.path, *args])

    def test_the_hook_file(self):
        self.podman.argv('run', 'img')
        path = enginemod.state_home() / 'hooks' / 'domain-mount-check.json'
        spec = json.loads(path.read_text())
        self.assertEqual(spec['hook'], {'path': sys.executable,
                                        'args': [sys.executable, '-I', str(HOOK), str(enginemod.mount_log())]})
        self.assertEqual(spec['stages'], ['createContainer'])
        self.assertEqual(list(spec['when']['annotations']), ['^domain\\.root$'])
        path.write_text('{"stale": 1}\n')
        self.podman.argv('create', 'img')
        self.assertEqual(json.loads(path.read_text()), spec)

    def test_calls_go_through_argv(self):
        seen = []
        with mock.patch.object(enginemod, 'run', side_effect=lambda argv, **kw: seen.append(argv)
                               or subprocess.CompletedProcess(argv, 0, '', '')):
            self.podman('run', 'img', check=False)
        self.assertIn('--hooks-dir', seen[0])

    def test_a_refusal_is_said_once_by_the_start_it_refused(self):
        said = []
        enginemod.mount_log().parent.mkdir(parents=True, exist_ok=True)

        def refusing(argv, **kw):
            with open(enginemod.mount_log(), 'a') as f:
                f.write('t domain mount-check: /x: refused\n')
            return subprocess.CompletedProcess(argv, 126, '', '')
        with mock.patch.object(enginemod, 'log', side_effect=said.append):
            with mock.patch.object(enginemod, 'run', side_effect=refusing):
                self.podman('run', 'img', check=False)
            with mock.patch.object(enginemod, 'run', side_effect=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, '', '')):
                self.podman('run', 'img', check=False)
        self.assertEqual(said, ['t domain mount-check: /x: refused'])

    def test_session_and_identity_runs_report_refusals(self):
        src = Path(enginemod.__file__).parents[1]
        self.assertEqual((src / 'sessions.py').read_text().count('with refusals(argv):'), 2)
        self.assertIn('with refusals(argv):', (src / 'context.py').read_text())


class Hook(MachineTest):
    """mount_check.py on a bundle as crun leaves it: a rootfs with the mount points. A bind shows
    the source's inode at the destination; a hard link stands in for it here."""

    def setUp(self):
        super().setUp()
        self.src = self.root / 'dev' / 'data' / 'projects' / 'app'
        self.src.mkdir(parents=True)
        (self.src / 'f').write_text('x\n')
        self.outside = self.tmp / 'outside'
        self.outside.mkdir()
        (self.outside / 'f').write_text('secret\n')
        self.log = self.tmp / 'hook.log'
        self.n = 0

    def bundle(self, mounts, annotations=None):
        self.n += 1
        b = self.tmp / f'bundle{self.n}'
        (b / 'rootfs').mkdir(parents=True)
        (b / 'config.json').write_text(json.dumps({'root': {'path': str(b / 'rootfs')}, 'mounts': mounts}))
        state = {'ociVersion': '1.0.2', 'id': 'c', 'pid': 0, 'status': 'creating', 'bundle': str(b),
                 'annotations': {'domain.root': str(self.root)} if annotations is None else annotations}
        return b, json.dumps(state)

    def hook(self, state):
        r = subprocess.run([sys.executable, '-I', str(HOOK), str(self.log)], input=state,
                           capture_output=True, text=True, timeout=30)
        return r.returncode, r.stderr

    def file_bind(self, dest='/x/f'):
        return [{'destination': dest, 'type': 'bind', 'source': str(self.src / 'f'), 'options': ['rbind', 'rw']}]

    def mounted(self, b, what, at='x/f'):
        (b / 'rootfs' / at).parent.mkdir(parents=True, exist_ok=True)
        os.link(what, b / 'rootfs' / at)

    def test_what_the_source_names_starts(self):
        b, state = self.bundle(self.file_bind())
        self.mounted(b, self.src / 'f')
        self.assertEqual(self.hook(state)[0], 0)

    def test_something_else_at_the_destination_is_refused_and_logged(self):
        b, state = self.bundle(self.file_bind())
        (b / 'rootfs' / 'x').mkdir()
        (b / 'rootfs' / 'x' / 'f').write_text('x\n')
        rc, err = self.hook(state)
        self.assertNotEqual(rc, 0)
        self.assertIn('what is mounted is not', err)
        self.assertIn('what is mounted is not', self.log.read_text())

    def test_a_source_that_became_a_link_is_refused(self):
        b, state = self.bundle(self.file_bind())
        os.rename(self.src / 'f', self.src / 'f.real')
        os.symlink(self.outside / 'f', self.src / 'f')
        self.mounted(b, self.outside / 'f')        # what Podman mounts, having followed it
        rc, err = self.hook(state)
        self.assertNotEqual(rc, 0)
        self.assertIn("'f' is a symbolic link", err)

    def test_a_link_in_a_parent_of_the_source_is_refused(self):
        b, state = self.bundle(self.file_bind())
        self.mounted(b, self.src / 'f')
        projects = self.src.parent
        os.rename(projects, projects.with_name('projects.real'))
        os.symlink('projects.real', projects)
        rc, err = self.hook(state)
        self.assertNotEqual(rc, 0)
        self.assertIn("'projects' is a symbolic link", err)

    def test_sources_outside_the_root_are_not_checked(self):
        _, state = self.bundle([{'destination': '/y', 'type': 'bind', 'source': str(self.outside), 'options': []}])
        self.assertEqual(self.hook(state)[0], 0)

    def test_a_link_on_the_way_to_the_destination_is_refused(self):
        b, state = self.bundle(self.file_bind())
        self.mounted(b, self.src / 'f', 'real/f')
        os.symlink('real', b / 'rootfs' / 'x')
        self.assertNotEqual(self.hook(state)[0], 0)

    def test_dotdot_in_a_destination_is_refused_even_where_it_finds_the_same_file(self):
        b, state = self.bundle(self.file_bind('/../x/f'))
        (b / 'x').mkdir()
        os.link(self.src / 'f', b / 'x' / 'f')
        self.assertNotEqual(self.hook(state)[0], 0)

    def test_no_annotation_or_garbage_is_refused(self):
        self.assertNotEqual(self.hook(self.bundle(self.file_bind(), {})[1])[0], 0)
        self.assertNotEqual(self.hook('not json')[0], 0)
        self.assertNotEqual(self.hook(json.dumps({'annotations': {'domain.root': str(self.root)}}))[0], 0)

    def test_mounts_that_are_not_binds_are_left_alone(self):
        _, state = self.bundle([{'destination': '/t', 'type': 'tmpfs', 'source': str(self.src), 'options': []}])
        self.assertEqual(self.hook(state)[0], 0)

    def test_the_log_stays_bounded_and_is_never_written_through_a_link(self):
        b, state = self.bundle(self.file_bind())
        (b / 'rootfs' / 'x').mkdir()
        (b / 'rootfs' / 'x' / 'f').write_text('other\n')
        self.log.write_bytes(b'x' * ((1 << 20) + 10))
        self.hook(state)
        self.assertLess(self.log.stat().st_size, 4096)
        self.log.unlink()
        os.symlink(self.tmp / 'not-written', self.log)
        self.assertNotEqual(self.hook(state)[0], 0)
        self.assertFalse((self.tmp / 'not-written').exists())

    def test_the_hook_imports_nothing_of_the_package(self):
        text = HOOK.read_text()
        self.assertNotIn('from .', text)
        self.assertNotIn('import domains', text)


class Reads(MachineTest):
    def setUp(self):
        super().setUp()
        self.decl = self.domain('dev', simple())

    def test_a_link_in_a_parent_dir_is_a_fail(self):
        os.rename(self.decl / 'projects', self.decl / 'projects.x')
        os.symlink('projects.x', self.decl / 'projects')
        with self.assertRaisesRegex(Fail, 'symbolic link'):
            decl_bytes(self.decl / 'projects' / 'app' / 'project.toml')

    def test_a_fifo_or_an_oversized_file_is_a_fail_never_a_hang(self):
        os.mkfifo(self.decl / 'pipe.toml')
        with self.assertRaisesRegex(Fail, 'not a regular file'):
            read_toml(self.decl / 'pipe.toml')
        (self.decl / 'big.toml').write_bytes(b'#' * ((1 << 20) + 1))
        with self.assertRaisesRegex(Fail, 'larger than'):
            read_toml(self.decl / 'big.toml')

    def test_toml_this_tool_does_not_read_is_a_fail(self):
        (self.decl / 'deep.toml').write_text('x = ' + '[' * 5000 + ']' * 5000 + '\n')
        (self.decl / 'int.toml').write_text('x = ' + '9' * 5000 + '\n')
        for name in ('deep.toml', 'int.toml'):
            with self.assertRaisesRegex(Fail, 'not TOML this tool reads|' + name):
                read_toml(self.decl / name)

    def test_a_dangling_scope_toml_link_is_a_problem_not_no_file(self):
        os.symlink(self.tmp / 'nowhere', self.decl / 'scopes' / 'base' / 'scope.toml')
        dom = Domain('dev')
        self.assertNotIn('base', dom.scopes)
        self.assertTrue(any('symbolic link' in p for p in dom.problems))

    def test_wrong_types_are_a_problem(self):
        (self.decl / 'scopes' / 'base' / 'scope.toml').write_text('tools = "x"\n')
        (self.decl / 'projects' / 'app' / 'project.toml').write_text('scope = "base"\nparent = 3\n')
        dom = Domain('dev')
        self.assertNotIn('base', dom.scopes)
        self.assertNotIn('app', dom.projects)

    def test_migrate_reads_domain_toml_as_a_declaration(self):
        (self.decl / 'domain.toml').unlink()
        os.mkfifo(self.decl / 'domain.toml')
        with self.assertRaisesRegex(Fail, 'not a regular file'):
            install.migrate('dev', dry_run=True)


class Trees(MachineTest):
    def setUp(self):
        super().setUp()
        self.tree = self.root / 'dev' / 'decl' / 'tools' / 't'
        for rel, data in (('a/b', b'1'), ('a.txt', b'2'), ('Containerfile', b'FROM x\n'), ('z/y/x', b'3')):
            (self.tree / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.tree / rel).write_bytes(data)

    def test_the_hash_is_the_old_rglob_hash(self):
        old = b''.join(p.relative_to(self.tree).as_posix().encode() + b'\0' + p.read_bytes()
                       for p in sorted(self.tree.rglob('*')) if p.is_file())
        self.assertEqual(tree_sha(b'first', self.tree), sha(b'first', old))

    def test_links_and_fifos_are_left_out(self):
        outside = self.tmp / 'outside'
        outside.mkdir()
        (outside / 'key').write_text('secret\n')
        os.symlink(outside / 'key', self.tree / 'leak')
        os.symlink(outside, self.tree / 'leakdir')
        os.mkfifo(self.tree / 'pipe')
        self.assertEqual(set(dict(decl_files(self.tree))), {'a/b', 'a.txt', 'Containerfile', 'z/y/x'})

    def test_skip_applies_at_every_level(self):
        (self.tree / 'a' / 'tools.sh').write_text('x\n')
        self.assertNotIn('a/tools.sh', dict(decl_files(self.tree, ('tools.sh',))))

    def test_missing_is_empty_a_linked_dir_a_fail(self):
        self.assertEqual(list(decl_files(self.tree / 'none')), [])
        os.rename(self.tree, self.tree.with_name('t.real'))
        os.symlink('t.real', self.tree)
        with self.assertRaisesRegex(Fail, 'symbolic link'):
            list(decl_files(self.tree))

    def test_too_large_or_too_deep_is_a_fail(self):
        with mock.patch('domains.util.TREE_LIMIT', 3 * COPY_ENTRY), self.assertRaisesRegex(Fail, 'MiB'):
            list(decl_files(self.tree))
        deep = self.tree / 'deep'
        for _ in range(40):
            deep = deep / 'd'
        deep.mkdir(parents=True)
        with self.assertRaisesRegex(Fail, 'nested too deeply'):
            list(decl_files(self.tree))


class Builds(MachineTest):
    """Build contexts are copies: what the engine reads is never a link a session placed."""

    def setUp(self):
        super().setUp()
        enginemod.reset()
        self.addCleanup(enginemod.reset)
        self.decl = self.domain('dev', {**simple(), 'scopes/base/helper': 'h\n'})
        self.outside = self.tmp / 'outside'
        self.outside.mkdir()
        (self.outside / 'key').write_text('secret\n')
        self.built = []

    def engine_call(self, *args, check=True, **kw):
        if args[0] == 'build':
            ctx = Path(args[-1])
            self.built.append((args, sorted(str(p.relative_to(ctx)) for p in ctx.rglob('*')
                                            if p.is_file() and not p.is_symlink()), ctx))
            return subprocess.CompletedProcess(args, 0, '', '')
        return subprocess.CompletedProcess(args, 1, '', '')

    @contextlib.contextmanager
    def fake_engine(self):
        with mock.patch.object(enginemod.Podman, '__call__', lambda _self, *a, **kw: self.engine_call(*a, **kw)), \
                mock.patch.object(enginemod.Podman, 'image_label', return_value=''):
            yield

    def test_scope_build_reads_a_copy(self):
        os.symlink(self.outside, self.decl / 'scopes' / 'base' / 'leak')
        with self.fake_engine():
            reconcile.build_scope(Domain('dev'), 'base', set())
        args, files, ctx = self.built[-1]
        self.assertEqual(files, ['Containerfile', 'helper'])
        self.assertNotIn(str(self.decl), ' '.join(args))
        self.assertFalse(ctx.exists())
        self.assertTrue(ctx.is_relative_to(self.root / 'dev' / 'data' / 'state'))

    def test_tool_build_reads_a_copy(self):
        self.decl.joinpath('tools', 't').mkdir(parents=True)
        (self.decl / 'tools' / 't.toml').write_text('')
        (self.decl / 'tools' / 't' / 'Containerfile').write_text('FROM x\n')
        os.symlink(self.outside / 'key', self.decl / 'tools' / 't' / 'key')
        dom = Domain('dev')
        with self.fake_engine(), mock.patch.object(tools, 'live', return_value=False), \
                mock.patch.object(tools, 'log'):
            tools.ensure(dom, 't')
        args, files, ctx = self.built[-1]
        self.assertEqual(files, ['Containerfile'])
        self.assertNotIn(str(self.decl), ' '.join(args))

    def test_service_context_leaves_links_out_and_reads_the_containerfile_as_a_declaration(self):
        (self.decl / 'services' / 'svc').mkdir(parents=True)
        (self.decl / 'services' / 'svc' / 'conf').write_text('c\n')
        os.symlink(Path.home(), self.decl / 'services' / 'svc' / 'home')
        (self.decl / 'services' / 'svc.Containerfile').write_text('FROM x\n')
        s = {'name': 'svc', 'containerfile': 'svc.Containerfile'}
        import io
        import tarfile
        with tarfile.open(fileobj=io.BytesIO(services._containerfile_context(Domain('dev'), s))) as tar:
            self.assertEqual(sorted(tar.getnames()), ['Containerfile', 'conf'])
        (self.decl / 'services' / 'svc.Containerfile').unlink()
        os.symlink('/etc/hostname', self.decl / 'services' / 'svc.Containerfile')
        for make in (services._containerfile_context, services._containerfile_tag):
            with self.assertRaisesRegex(Fail, 'symbolic link'):
                make(Domain('dev'), s)

    def test_tools_sh_never_changes_the_scope_hash(self):
        before = Domain('dev').scope_hash('base')
        (self.decl / 'scopes' / 'base' / 'tools.sh').write_text('echo\n')
        self.assertEqual(Domain('dev').scope_hash('base'), before)
        (self.decl / 'scopes' / 'base' / 'more').write_text('x\n')
        self.assertNotEqual(Domain('dev').scope_hash('base'), before)


class OtherDomains(MachineTest):
    """One domain's declarations (its sessions write them) never stop another's work."""

    def setUp(self):
        super().setUp()
        self.domain('dev', simple())
        self.bad = self.domain('work', simple('[21000, 21099]'))
        (self.root / 'work' / 'data' / 'state' / 'lock.json').write_text(json.dumps({'ports': [21000, 21099]}))
        (self.bad / 'domain.toml').write_bytes(b'ports = [\n')

    def test_ports_are_validated_against_the_lock_of_a_domain_that_does_not_load(self):
        with self.assertRaisesRegex(Fail, 'overlap with domain work'):
            locks.validate_ports(Domain('dev'), [21050, 21060])
        self.assertEqual(locks.validate_ports(Domain('dev'), [20000, 20099]), [20000, 20099])

    def test_free_range_counts_the_lock_of_a_domain_that_does_not_load(self):
        with mock.patch.object(install, 'RANGE_SEARCH', (21000, 22999)):
            self.assertEqual(install.free_range(size=100)[0], 21100)

    def test_an_unreadable_lock_is_a_fail_not_skipped(self):
        (self.root / 'work' / 'data' / 'state' / 'lock.json').write_text('{')
        with self.assertRaisesRegex(Fail, 'lock.json'):
            locks.validate_ports(Domain('dev'), [20000, 20099])

    def test_consumers_not_a_list_and_any_error_are_skipped_and_said(self):
        (self.bad / 'domain.toml').write_text('schema = 1\nshared = true\nports = [21000, 21099]\n')
        (self.bad / 'services').mkdir()
        (self.bad / 'services' / 'svc.toml').write_text('image = "x"\nconsumers = "dev"\nports = ["21001:80"]\n')
        said = []
        with mock.patch.object(services, 'log', side_effect=said.append):
            self.assertEqual(services.consumer_services(Domain('dev')), [])
        self.assertTrue(any('consumers must be a list' in x for x in said))
        real = services.Domain

        def broken(name):
            if name == 'work':
                raise TypeError('a session wrote something odd')
            return real(name)
        with mock.patch.object(services, 'Domain', side_effect=broken), \
                mock.patch.object(services, 'log', side_effect=said.append):
            self.assertEqual(services.consumer_services(Domain('dev')), [])
        self.assertTrue(any('a session wrote something odd' in x for x in said))

    def test_backups_go_on_past_a_domain_raising_any_error(self):
        real = services.Domain
        seen = []

        def broken(name):
            seen.append(name)
            if name == 'dev':
                raise TypeError('odd')
            return real(name)
        with mock.patch.object(services, 'Domain', side_effect=broken), mock.patch.object(services, 'log'), \
                mock.patch.object(services, 'all_domains', return_value=['dev', 'other']), \
                mock.patch.object(services, 'specs', return_value=({}, {})):
            self.domain('other', simple('[22000, 22099]'))
            self.assertEqual(services.backup_all(), 1)
        self.assertEqual(seen, ['dev', 'other'])

    def test_tools_are_not_archived_while_declarations_have_problems(self):
        dom = Domain('dev')
        dom.problems.append('tool t: not UTF-8')
        with mock.patch.object(tools, 'live_units', side_effect=AssertionError('looked at units')):
            tools.archive_unused(dom)
