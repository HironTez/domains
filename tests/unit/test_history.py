"""The declarations' history in data/state/decl.git: an older decl/.git, which sessions could
write, is set aside whole and never read; nothing planted in decl/ or decl/.git ever runs."""
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import signal
import time
import unittest
from pathlib import Path
from unittest import mock

from domains import context, reconcile, services
from domains.model import Domain
from domains.platform.engine import Podman
from domains.util import Fail, declared_env

from helpers import MachineTest, simple

GIT = shutil.which('git', path='/usr/bin') or shutil.which('git')
_real_live_sessions = Domain.live_sessions
_real_uncovered = Domain.uncovered_containers


def _git_has(what):
    """git here can make a repository with object format sha256 or ref format reftable."""
    import tempfile
    if not GIT:
        return False
    flag = '--object-format=sha256' if what == 'sha256' else '--ref-format=reftable'
    with tempfile.TemporaryDirectory() as d:
        return subprocess.run([GIT, 'init', '-q', flag, d], capture_output=True).returncode == 0


CRASHED = b'BUG: git crashed here'     # what a crashing git may print


@unittest.skipUnless(GIT, 'git not installed')
class History(MachineTest):
    def setUp(self):
        super().setUp()
        (self.tmp / 'config' / 'domains' / 'config.toml').write_text(f'storage = "plain"\ngit = "{GIT}"\n')
        self.decl = self.domain('old', simple())
        self.dotgit = self.decl / '.git'
        self.marker = self.tmp / 'ran'
        self.git('init', '-q', '-b', 'main')
        self.git('add', '-A')
        self.git('commit', '-qm', 'old')
        self.dom = Domain('old')
        no_sessions = mock.patch.object(Domain, 'live_sessions', return_value=[])   # overridden where needed
        no_sessions.start()
        self.addCleanup(no_sessions.stop)
        no_older = mock.patch.object(Domain, 'uncovered_containers', return_value=[])
        no_older.start()
        self.addCleanup(no_older.stop)

    def git(self, *args, check=True):
        return subprocess.run([GIT, '-C', str(self.decl), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
                               *args], check=check, capture_output=True, text=True,
                              env={**os.environ, 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'})

    def plant(self):
        """What a session could have written into decl/.git."""
        hook = self.dotgit / 'hooks' / 'pre-commit'
        hook.write_text(f'#!/bin/sh\ntouch {self.marker}.hook\n')
        hook.chmod(0o755)
        for key, value in (('core.fsmonitor', f'touch {self.marker}.fsmonitor; false'),
                           ('core.hooksPath', str(self.dotgit / 'hooks')),
                           ('alias.status', f'!touch {self.marker}.alias'),
                           ('include.path', str(self.tmp / 'evil.inc'))):
            self.git('config', key, value)
        (self.tmp / 'evil.inc').write_text(f'[core]\n\tpager = touch {self.marker}.pager\n')

    def start(self):
        """A start: decl/.git (if not the one set up last) set aside, the history made if missing,
        decl/.git the pointer to it. Returns what was logged."""
        with mock.patch.object(reconcile, 'log') as said, mock.patch.object(context, 'log') as said2:
            reconcile.ensure_decl_git(self.dom)
            context.ensure_decl_dotgit(self.dom)
        return ' | '.join(c.args[0] for c in said.call_args_list + said2.call_args_list)

    def asides(self):
        return sorted(self.decl.glob(f'{context.OLD_DOTGIT}*'))

    def commit_first(self):
        """The first start, then a first commit (decl/.git gets its copy of the index)."""
        self.start()
        (self.decl / 'first.toml').write_text('a = 1\n')
        with mock.patch.object(reconcile, 'backup_push'), mock.patch.object(reconcile, 'log'):
            reconcile.commit_decl(self.dom, 'first')

    def common_dir(self, d=None):
        r = subprocess.run([GIT, '-C', str(d or self.decl), 'rev-parse', '--git-common-dir'], capture_output=True,
                           text=True, env={**os.environ, 'GIT_CONFIG_GLOBAL': '/dev/null'})
        return Path(d or self.decl, r.stdout.strip()).resolve() if r.returncode == 0 else None

    def history(self, *args):
        return subprocess.run([GIT, '--git-dir', str(self.dom.decl_git), *args],
                              capture_output=True, text=True, env={**os.environ, **reconcile.GIT_ENV})

    # ---- the first start after the update: an older decl/.git is set aside whole, never read

    def test_first_start_sets_the_old_decl_git_aside_whole_and_starts_empty(self):
        self.plant()
        self.git('remote', 'add', 'origin', 'https://git.example.invalid/backup.git')
        head = (self.dotgit / 'HEAD').read_bytes()
        said = self.start()
        asides = self.asides()
        self.assertEqual(len(asides), 1)
        self.assertTrue((asides[0] / 'hooks' / 'pre-commit').is_file(), 'moved whole, unchanged')
        self.assertEqual((asides[0] / 'HEAD').read_bytes(), head)
        self.assertIn('renamed to', said)
        self.assertIn('do not run git in it', said)
        self.assertEqual(self.history('for-each-ref').stdout, '', 'the history starts empty')
        self.assertEqual(self.history('remote').stdout, '', 'with no backup remote')
        conf = (self.dom.decl_git / 'config').read_text()
        for planted in ('fsmonitor', 'hooksPath', 'alias', 'include', 'pager', 'origin'):
            self.assertNotIn(planted, conf)
        self.assertEqual(sorted(p.name for p in self.dotgit.iterdir()), ['.domains-id', 'HEAD', 'commondir'])
        self.assertEqual(self.common_dir(), self.dom.decl_git.resolve())
        (self.decl / 'scopes' / 'base' / 'Containerfile').write_text('FROM parent\nRUN true\n')
        with mock.patch.object(reconcile, 'backup_push'), mock.patch.object(reconcile, 'log'):
            reconcile.commit_decl(self.dom, 'change')
        self.assertEqual(self.history('log', '--format=%s').stdout.split(), ['change'])
        self.assertTrue(self.git_by_hand_runs_nothing(self.marker))
        self.assertEqual(list(self.tmp.glob('ran.*')), [], 'nothing planted ran')

    def test_the_aside_is_never_recorded_or_watched(self):
        self.commit_first()
        aside = self.asides()[0]
        (self.dom.decl_git / 'info' / 'exclude').unlink()       # commits leave it out on their own
        (aside / 'sub').mkdir()
        (aside / 'sub' / '.git').write_text('gitdir: /nowhere\n')
        (self.decl / 'second.toml').write_text('b = 1\n')
        with mock.patch.object(reconcile, 'backup_push'), mock.patch.object(reconcile, 'log'):
            reconcile.commit_decl(self.dom, 'second')
        files = self.history('ls-files').stdout.split()
        self.assertIn('first.toml', files)
        self.assertFalse([f for f in files if f.startswith(context.OLD_DOTGIT)], 'not recorded')
        self.assertEqual(reconcile.nested_repos(self.decl), [], 'never searched for nested repositories')
        before = reconcile.fingerprint(self.decl)
        (aside / 'x').write_text('x\n')
        self.assertEqual(reconcile.fingerprint(self.decl), before, 'never triggers the reconciler')

    def test_git_status_by_hand_leaves_the_aside_out(self):
        self.commit_first()
        status = subprocess.run([GIT, '-C', str(self.decl), 'status', '--porcelain'], capture_output=True, text=True,
                                env={**os.environ, 'GIT_CONFIG_GLOBAL': '/dev/null'})
        self.assertEqual(status.stdout, '', 'the history\'s info/exclude leaves it out')

    def test_the_next_start_keeps_decl_git_and_sets_nothing_aside(self):
        self.commit_first()
        ino = os.stat(self.dotgit).st_ino
        self.assertNotIn('renamed to', self.start())
        self.assertEqual(os.stat(self.dotgit).st_ino, ino)
        self.assertEqual(len(self.asides()), 1)

    def test_replaced_with_the_same_inode_number_is_set_aside(self):
        # ext4 and xfs give a new directory the number of the one just removed: what tells
        # them apart is the token, which a directory made in its place lacks
        self.commit_first()
        (self.dotgit / context.DOTGIT_TOKEN).unlink()
        self.assertIn('renamed to', self.start())
        self.assertEqual(len(self.asides()), 2)
        self.assertEqual(self.history('log', '--format=%s').stdout.split(), ['first'])

    def test_record_of_an_older_version_is_trusted_once_then_has_the_token(self):
        self.commit_first()
        record = context.decl_git_record(self.dom)
        fsid_ino = record.read_text().strip().rpartition(':')[0]
        record.write_text(f'{fsid_ino}\n')
        self.assertNotIn('renamed to', self.start())
        self.assertEqual(len(self.asides()), 1)
        self.assertEqual(record.read_text().strip(), context.dotgit_id(self.dotgit))
        self.assertRegex(record.read_text().strip(), r':[0-9a-f]{32}$')

    def test_decl_git_replaced_since_is_set_aside_and_the_history_kept(self):
        self.commit_first()
        shutil.rmtree(self.dotgit)
        self.dotgit.mkdir()
        (self.dotgit / 'HEAD').write_text('ref: refs/heads/evil\n')
        (self.dotgit / 'config').write_text(f'[core]\n\tfsmonitor = touch {self.marker}\n')
        self.assertIn('renamed to', self.start())
        self.assertEqual(len(self.asides()), 2)
        self.assertEqual(self.history('log', '--format=%s').stdout.split(), ['first'])
        self.assertEqual(self.common_dir(), self.dom.decl_git.resolve())
        self.assertFalse(self.marker.exists())

    def test_a_file_at_decl_git_is_renamed_as_it_is(self):
        shutil.rmtree(self.dotgit)
        self.dotgit.write_text('gitdir: /somewhere\n')
        self.start()
        self.assertTrue(self.dotgit.is_dir())
        self.assertEqual([a.read_text() for a in self.asides() if a.is_file()], ['gitdir: /somewhere\n'])

    def test_a_history_left_half_made_is_made_again(self):
        fresh = context.decl_git_fresh(self.dom)
        fresh.mkdir(parents=True)
        (fresh / 'left').write_text('x\n')
        self.start()
        self.assertFalse(fresh.exists())
        self.assertFalse((self.dom.decl_git / 'left').exists())
        self.assertTrue(context.has_history(self.dom))

    def test_a_history_that_cannot_be_made_leaves_decl_git_at_the_empty_one(self):
        cpe = subprocess.CalledProcessError(1, 'git', stderr=b'No space left on device')

        def half_made(git, path, env):
            path.mkdir()
            raise cpe
        with mock.patch.object(reconcile, '_init_history', side_effect=half_made), mock.patch.object(reconcile, 'log'), \
                mock.patch.object(context, 'log'), self.assertRaisesRegex(Fail, 'No space left on device'):
            reconcile.ensure_decl_git(self.dom)
        self.assertEqual(self.common_dir(), self.dom.path('state', 'decl.git.none').resolve())
        self.assertFalse(context.decl_git_fresh(self.dom).exists())
        self.start()
        self.assertEqual(self.common_dir(), self.dom.decl_git.resolve())
        self.assertEqual(len(self.asides()), 1, 'the pointer at the empty one is not set aside')

    def test_commit_runs_nothing_even_if_the_history_itself_was_planted(self):
        # Defence in depth: sessions see data/state/decl.git read-only, but if a hook or
        # fsmonitor ever got there, the reconciler's commit must still not run it.
        self.start()
        (self.dom.decl_git / 'hooks').mkdir(exist_ok=True)
        for name in ('pre-commit', 'prepare-commit-msg', 'post-commit', 'reference-transaction', 'post-index-change'):
            hook = self.dom.decl_git / 'hooks' / name    # --no-verify skips only some of them
            hook.write_text(f'#!/bin/sh\ntouch {self.marker}.{name}\n')
            hook.chmod(0o755)
        with open(self.dom.decl_git / 'config', 'a') as conf:
            conf.write(f'[core]\n\tfsmonitor = "touch {self.marker}.fsmonitor; false"\n')
        (self.decl / 'scopes' / 'base' / 'Containerfile').write_text('FROM parent\nRUN true\n')
        with mock.patch.object(reconcile, 'backup_push'):
            reconcile.commit_decl(self.dom, 'change')
        self.assertEqual(self.history('log', '-1', '--format=%s').stdout.strip(), 'change')
        self.assertEqual(list(self.tmp.glob('ran.*')), [])

    def test_nested_repository_in_decl_runs_nothing_and_is_not_recorded(self):
        # Project sessions write decl/scopes/<s>/: a repository planted there must not have its
        # filter or fsmonitor run by the reconciler's `git add` (it runs `git status` in it).
        self.start()
        sub = self.decl / 'scopes' / 'base' / 'sub'
        sub.mkdir()
        g = [GIT, '-C', str(sub), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', '-c', 'core.fsmonitor=false']
        env = {**os.environ, 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
        for args in (('init', '-q'), ('add', 'f'), ('commit', '-qm', 'n')):
            if args[0] == 'add':
                (sub / 'f').write_text('x\n')
            subprocess.run([*g, *args], check=True, capture_output=True, env=env)
        (sub / '.gitattributes').write_text('* filter=evil\n')
        subprocess.run([*g, 'config', 'filter.evil.clean', f"sh -c 'touch {self.marker}.clean; cat'"], check=True, env=env)
        subprocess.run([*g, 'config', 'core.fsmonitor', f'touch {self.marker}.fsmonitor; false'], check=True, env=env)
        head = subprocess.run([*g, 'rev-parse', 'HEAD'], capture_output=True, text=True, env=env).stdout.strip()
        # as if recorded earlier (an adopted history may hold it): git then asks the repository
        subprocess.run([GIT, '--git-dir', str(self.dom.decl_git), 'update-index', '--add', '--cacheinfo',
                        f'160000,{head},scopes/base/sub'], check=True, env={**os.environ, **reconcile.GIT_ENV})
        time.sleep(1.1)
        (sub / 'f').write_text('y\n')       # same size, newer: git must read it (and filter it)
        (self.decl / 'scopes' / 'base' / 'Containerfile').write_text('FROM parent\nRUN true\n')
        with mock.patch.object(reconcile, 'backup_push'), mock.patch.object(reconcile, 'log') as log:
            reconcile.commit_decl(self.dom, 'change')
        self.assertEqual(list(self.tmp.glob('ran.*')), [])
        files = self.history('ls-files', '-s').stdout
        self.assertNotIn('scopes/base/sub', files)
        self.assertIn('scopes/base/Containerfile', files)
        self.assertIn('scopes/base/sub', str(log.call_args))

    def test_backup_push_uses_the_github_account_only(self):
        self.git('remote', 'add', 'origin', 'https://git.example.invalid/backup.git')
        self.git('config', 'github.account', 'Some-Login')
        self.git('config', 'credential.helper', f'!touch {self.marker}.cred')
        self.assertIn('remote add origin', self.start(), 'how to set the backup remote is said')
        self.assertEqual(self.history('remote').stdout, '', 'nothing taken from the old decl/.git')
        self.history('remote', 'add', 'origin', 'https://git.example.invalid/backup.git')
        self.history('config', 'github.account', 'Some-Login')
        pushed = []
        real = reconcile.run

        def fake(argv, check=True, **kw):
            if 'push' in argv:
                pushed.append(argv)
                return subprocess.CompletedProcess(argv, 0, '', '')
            return real(argv, check=check, **kw)
        with mock.patch.object(reconcile, 'run', fake):
            reconcile.backup_push(self.dom, reconcile._git(self.dom))
        conf = [pushed[0][i + 1] for i, a in enumerate(pushed[0]) if a == '-c']
        self.assertIn('credential.https://github.com.helper=', conf, 'inherited helpers reset first')
        self.assertTrue(any('gh auth token --user Some-Login' in c for c in conf))
        self.assertNotIn('cred', (self.dom.decl_git / 'config').read_text())
        subprocess.run([GIT, '--git-dir', str(self.dom.decl_git), 'config', 'github.account', 'x;touch y'], check=True)
        pushed.clear()
        with mock.patch.object(reconcile, 'run', fake):
            reconcile.backup_push(self.dom, reconcile._git(self.dom))
        self.assertFalse(any('gh auth token' in a for a in pushed[0]), 'a bad name is never used')

    def test_bad_github_account_not_adopted(self):
        self.git('remote', 'add', 'origin', 'https://git.example.invalid/backup.git')
        self.git('config', 'github.account', 'bad login;x')
        self.start()
        self.assertNotEqual(self.history('config', 'github.account').returncode, 0)

    def git_by_hand_runs_nothing(self, marker):
        """git run by hand in decl/ (log through a pager, status, diff) runs nothing planted."""
        env = {**{k: v for k, v in os.environ.items() if k != 'GIT_PAGER'}, 'PAGER': 'cat'}   # core.pager wins over PAGER
        env['GIT_CONFIG_GLOBAL'] = '/dev/null'
        for args in (['log', '--oneline'], ['status', '--short'], ['diff']):
            primary, tty = os.openpty()          # git starts a pager only on a terminal
            try:
                subprocess.run([GIT, '-C', str(self.decl), *args], stdin=subprocess.DEVNULL, stdout=tty,
                               stderr=tty, env=env, timeout=30)
            finally:
                os.close(tty)
                os.close(primary)
        return not marker.exists()

    def test_git_by_hand_in_decl_uses_the_history_never_what_sessions_wrote(self):
        self.start()
        self.assertEqual(self.common_dir(), self.dom.decl_git.resolve())
        by_hand = {**os.environ, 'GIT_CONFIG_GLOBAL': '/dev/null'}
        (self.decl / 'scopes' / 'base' / 'Containerfile').write_text('FROM parent\nRUN true\n')
        with mock.patch.object(reconcile, 'backup_push'), mock.patch.object(reconcile, 'log'):
            reconcile.commit_decl(self.dom, 'change')
        status = subprocess.run([GIT, '-C', str(self.decl), 'status', '--porcelain'], capture_output=True,
                                text=True, env=by_hand)
        self.assertEqual(status.stdout, '', 'git status by hand is clean after a commit')
        # Domain sessions write decl/ itself: a bare repository planted there is never used.
        (self.decl / 'HEAD').write_text('ref: refs/heads/main\n')
        (self.decl / 'objects').mkdir()
        (self.decl / 'refs').mkdir()
        (self.decl / 'config').write_text(f'[core]\n\tpager = touch {self.marker}\n'
                                          f'\tfsmonitor = touch {self.marker}\n')
        self.assertTrue(self.git_by_hand_runs_nothing(self.marker))
        # a config in the pointer itself is never read either (git reads the common one)
        (self.dotgit / 'config').write_text(f'[core]\n\tpager = touch {self.marker}\n')
        self.assertTrue(self.git_by_hand_runs_nothing(self.marker))

    def test_sessions_restore_the_pointer(self):
        self.commit_first()
        for name in ('HEAD', 'commondir'):
            (self.dotgit / name).unlink()
        (self.dotgit / 'commondir').write_text(f'{self.tmp}\n')
        (self.dotgit / 'hooks').mkdir()
        with mock.patch.object(context, 'log'):
            self.assertEqual(context._history_mount(self.dom, 'admin'), [(self.dom.decl_git, '/d/decl/.git', False)])
        self.assertEqual(sorted(p.name for p in self.dotgit.iterdir()), ['.domains-id', 'HEAD', 'commondir', 'hooks', 'index'],
                         'the same directory: the pointer written again, the rest (the user\'s) kept')
        self.assertEqual((self.dotgit / (self.dotgit / 'commondir').read_text().strip()).resolve(),
                         self.dom.decl_git.resolve())

    def test_commit_from_a_subdirectory_with_odd_names(self):
        self.start()
        scopes = self.decl / 'scopes'
        (scopes / 'q').write_text('file\n')
        (scopes / 'kept').mkdir()
        (scopes / 'kept' / 'tools.sh').write_text('true\n')
        with open(os.fsencode(str(self.decl)) + b'/odd-\xff.toml', 'w') as f:
            f.write('a = 1\n')
        cwd = os.getcwd()
        with mock.patch.object(reconcile, 'backup_push'), mock.patch.object(reconcile, 'log'):
            reconcile.commit_decl(self.dom, 'one')
            head = self.history('rev-parse', 'HEAD').stdout.strip()
            (scopes / 'q').unlink()
            subprocess.run([GIT, 'init', '-q', str(scopes / 'q')], check=True)
            self.history('update-index', '--add', '--cacheinfo', f'160000,{head},scopes/kept/gl')
            os.chdir(scopes / 'kept')
            try:
                reconcile.commit_decl(self.dom, 'two')
            finally:
                os.chdir(cwd)
        files = subprocess.run([GIT, '--git-dir', str(self.dom.decl_git), 'ls-files', '-s', '-z'],
                               capture_output=True).stdout.split(b'\0')
        self.assertFalse([e for e in files if e.endswith(b'\tscopes/q') or e.startswith(b'160000')])
        self.assertTrue([e for e in files if e.endswith(b'\tscopes/kept/tools.sh')])
        self.assertTrue([e for e in files if e.endswith(b'\todd-\xff.toml')])

    def test_history_mount_point_unusable(self):
        self.start()
        with mock.patch('pathlib.Path.mkdir', side_effect=PermissionError(13, 'denied')):
            with self.assertRaisesRegex(Fail, 'do not run git'):
                context._history_mount(self.dom, 'admin')   # never a session with decl/.git uncovered

    def test_history_mount_point_replaced_by_a_session(self):
        self.start()
        point = self.decl / '.git'
        shutil.rmtree(point)                 # the pointer, replaced by a link
        point.symlink_to(self.tmp)
        with mock.patch.object(context, 'log'):
            self.assertEqual(context._history_mount(self.dom, 'admin'), [(self.dom.decl_git, '/d/decl/.git', False)])
        self.assertTrue(point.is_dir() and not point.is_symlink())
        self.assertTrue(any(a.is_symlink() for a in self.asides()), 'renamed aside as a link, not deleted')
        self.assertTrue(self.tmp.is_dir(), 'what it named is untouched')

    def test_no_history_and_no_repository_in_decl_git_points_at_the_empty_one(self):
        shutil.rmtree(self.dotgit)
        (self.dotgit / 'zz').mkdir(parents=True)
        with mock.patch.object(context, 'log'):
            source = context._history_mount(self.dom, 'admin')[0][0]
        self.assertTrue(any((a / 'zz').is_dir() for a in self.asides()))
        (self.decl / 'HEAD').write_text('ref: refs/heads/main\n')
        (self.decl / 'objects').mkdir()
        (self.decl / 'refs').mkdir()
        (self.decl / 'config').write_text(f'[core]\n\tpager = touch {self.marker}\n')
        self.assertEqual(self.common_dir(), source.resolve())
        self.assertTrue(self.git_by_hand_runs_nothing(self.marker))

    def test_head_switched_by_hand_is_set_back_and_said(self):
        self.start()
        (self.dotgit / 'HEAD').write_text('ref: refs/heads/other\n')
        logged = []
        with mock.patch.object(context, 'log', side_effect=logged.append):
            context._history_mount(self.dom, 'admin')
        self.assertEqual((self.dotgit / 'HEAD').read_text(), 'ref: refs/heads/main\n')
        self.assertTrue(any('refs/heads/other' in line for line in logged))

    def test_decl_git_replaced_while_a_domain_session_runs(self):
        from domains.model import Session
        self.start()
        shutil.move(str(self.dotgit), str(self.tmp / 'old-dotgit'))
        self.dotgit.mkdir()
        (self.dotgit / 'commondir').write_text(os.path.relpath(self.dom.decl_git, self.dotgit) + '\n')   # as a session could
        session = Session('domain-old-1', 'domain', 'old', (), (), True)
        with mock.patch.object(Domain, 'live_sessions', return_value=[session]):
            with self.assertRaisesRegex(Fail, 'not the one set up at the last start, and sessions that can write decl/ run'):
                context._history_mount(self.dom, 'admin')
            (self.decl / 'new.toml').write_text('a = 1\n')
            with mock.patch.object(reconcile, 'backup_push'), mock.patch.object(reconcile, 'log'):
                reconcile.commit_decl(self.dom, 'apply')
            with mock.patch.object(context, 'log'):
                rows = [r for r in context._history_mount(self.dom, 'project') if r[1] == '/d/decl/.git']
        self.assertEqual(rows, [(self.dom.decl_git, '/d/decl/.git', False)],
                         'a project session (it can\'t write decl/) still starts')
        self.assertEqual(os.listdir(self.dotgit), ['commondir'], 'nothing written there')
        self.assertEqual(self.history('log', '--format=%s').stdout.split(), ['apply'])
        # What the session could also have written: a pointer of its own, with its staging and a
        # rebase whose todo runs a command.
        (self.dotgit / 'HEAD').write_text('ref: refs/heads/main\n')
        (self.dotgit / 'index').write_bytes(b'planted index')
        (self.dotgit / 'MERGE_HEAD').write_text('0' * 40 + '\n')
        (self.dotgit / 'rebase-merge').mkdir()
        (self.dotgit / 'rebase-merge' / 'git-rebase-todo').write_text(f'exec touch {self.marker}\n')
        with mock.patch.object(Domain, 'live_sessions', return_value=[session._replace(kind='project')]), \
                mock.patch.object(context, 'log'):
            context._history_mount(self.dom, 'admin')
        self.assertEqual(self.common_dir(), self.dom.decl_git.resolve())
        self.assertEqual(sorted(os.listdir(self.dotgit)), ['.domains-id', 'HEAD', 'commondir', 'index'], 'nothing kept')
        self.assertEqual((self.dotgit / 'index').read_bytes(), (self.dom.decl_git / 'index').read_bytes())
        self.assertTrue([a for a in self.asides() if (a / 'rebase-merge').is_dir()])
        self.assertTrue(context.guard_dotgit(self.dom))

    def mount_fails(self):
        try:
            with mock.patch.object(context, 'log'):
                context._history_mount(self.dom, 'admin')
        except Fail as exc:
            return str(exc)
        return ''

    @unittest.skipIf(os.geteuid() == 0, 'permissions do not hold for root: run as a user (CI does)')
    def test_head_made_a_directory_is_renamed_unread(self):
        self.start()
        (self.dotgit / 'HEAD').unlink()
        (self.dotgit / 'HEAD').mkdir()
        (self.dotgit / 'HEAD' / 'x').write_text('x')
        (self.dotgit / 'HEAD').chmod(0o500)
        self.plant_bare()
        self.assertEqual(self.mount_fails(), '')
        self.assertTrue((self.dotgit / 'HEAD').is_file())
        self.assertEqual(len(list(self.dotgit.glob('.stale-HEAD-*'))), 1, 'renamed, never walked')
        self.assertTrue(self.git_by_hand_runs_nothing(self.marker))

    def test_head_that_cannot_be_removed_is_renamed_out_of_the_way(self):
        self.start()
        (self.dotgit / 'HEAD').unlink()
        (self.dotgit / 'HEAD').mkdir()
        with mock.patch('domains.util.shutil.rmtree', side_effect=PermissionError(13, 'Permission denied')):
            self.assertEqual(self.mount_fails(), '')
        self.assertTrue((self.dotgit / 'HEAD').is_file())
        self.assertTrue(list(self.dotgit.glob('.stale-HEAD-*')))
        self.assertEqual(self.common_dir(), self.dom.decl_git.resolve())

    def test_head_that_cannot_be_replaced_means_no_session(self):
        self.start()
        (self.dotgit / 'HEAD').unlink()
        (self.dotgit / 'HEAD').mkdir()
        real = os.rename

        def no_head(src, dst, *a, **kw):
            if src == 'HEAD':
                raise PermissionError(13, 'Permission denied')
            return real(src, dst, *a, **kw)
        with mock.patch('domains.util.shutil.rmtree', side_effect=PermissionError(13, 'Permission denied')), \
                mock.patch('domains.util.os.rename', side_effect=no_head):
            self.assertIn('do not run git', self.mount_fails())

    def test_pointer_write_that_did_not_take_means_no_session(self):
        self.start()
        (self.dotgit / 'HEAD').write_text('ref: refs/heads/other\n')
        with mock.patch('domains.util._write_at'):
            self.assertIn('do not run git', self.mount_fails())
        shutil.rmtree(self.dom.decl_git)
        (self.dotgit / 'commondir').unlink()
        with mock.patch('domains.util._write_at'):
            self.assertIn('do not run git', self.mount_fails(), 'the cover too')

    def plant_bare(self):
        (self.decl / 'HEAD').write_text('ref: refs/heads/main\n')
        (self.decl / 'objects').mkdir(exist_ok=True)
        (self.decl / 'refs').mkdir(exist_ok=True)
        (self.decl / 'config').write_text(f'[core]\n\tpager = touch {self.marker}\n')

    def test_older_writer_blocks_even_the_same_decl_git_but_not_project_sessions(self):
        from domains.model import Session
        self.start()
        (self.dotgit / 'HEAD').write_text('ref: refs/heads/other\n')
        older = Session('d-1', 'domain', 'x', (), ())
        with mock.patch.object(Domain, 'live_sessions', return_value=[older]):
            self.assertIn('older version', self.mount_fails())
            with mock.patch.object(context, 'log'):
                for kind in ('project', 'service'):
                    rows = [r for r in context._history_mount(self.dom, kind) if r[1] == '/d/decl/.git']
                    self.assertEqual(rows, [(self.dom.decl_git, '/d/decl/.git', False)])
        self.assertEqual((self.dotgit / 'HEAD').read_text(), 'ref: refs/heads/other\n', 'nothing written')

    def test_decl_is_writable_only_where_it_should_be(self):
        self.start()
        self.dom.projects['p'] = {'scope': 'base'}
        with mock.patch.object(context, 'log'), mock.patch.object(Domain, 'chain', return_value=['base']), \
                mock.patch.object(Domain, 'project_caches', return_value=[]):
            got = {kind: [rw for src, tg, rw in context.mounts_for(self.dom, kind, 'p') if tg == '/d/decl']
                   for kind in ('admin', 'domain', 'project', 'service')}
        self.assertEqual(got, {'admin': [True], 'domain': [True], 'project': [False], 'service': [False]})

    def test_which_sessions_can_write_decl(self):
        from domains.model import Session
        for kind, writer in (('tool', False), ('project', False), ('service', False), ('admin', True),
                             ('domain', True), ('?', True)):
            with self.subTest(kind=kind), \
                    mock.patch.object(Domain, 'live_sessions', return_value=[Session('s', kind, 'x', (), (), True)]):
                if writer:
                    with self.assertRaises(context.Refuse):
                        context.guard_dotgit(self.dom)
                else:
                    context.guard_dotgit(self.dom)

    def test_engine_failing_means_no_session(self):
        import types
        import importlib
        engmod = importlib.import_module('domains.platform.engine')
        failing = types.SimpleNamespace(returncode=125, stdout='', stderr='cannot connect')
        with mock.patch.object(Domain, 'live_sessions', _real_live_sessions), \
                mock.patch('domains.platform.engine', return_value=engmod.Podman('podman')), \
                mock.patch.object(engmod, 'run', return_value=failing):
            with self.assertRaisesRegex(Fail, 'podman ps failed'):
                context.guard_dotgit(self.dom)

    def test_engine_hanging_means_no_session(self):
        import importlib
        engmod = importlib.import_module('domains.platform.engine')
        calls = []

        def hung(argv, **kw):
            calls.append(kw.get('timeout'))
            raise subprocess.TimeoutExpired(argv, kw.get('timeout'))
        with mock.patch.object(Domain, 'live_sessions', _real_live_sessions), \
                mock.patch('domains.platform.engine', return_value=engmod.Podman('podman')), \
                mock.patch.object(engmod, 'run', side_effect=hung):
            with self.assertRaisesRegex(Fail, '30 s'):
                context.guard_dotgit(self.dom)
            self.assertEqual(Domain.live_sessions(self.dom), [], 'unchecked: no sessions listed')
        self.assertEqual(calls, [30, 30])

    def test_session_label_says_who_started_it(self):
        from domains import model
        got = model._session('old', 'n', {'domain.kind': 'domain', 'domain.decl-cover': '1'})
        self.assertTrue(got.covered)
        self.assertFalse(model._session('old', 'n', {'domain.kind': 'domain'}).covered)

    def test_history_dir_without_head_is_named(self):
        self.dom.decl_git.mkdir(parents=True)
        with mock.patch.object(context, 'log'), self.assertRaisesRegex(Fail, 'exists but has no HEAD'):
            self.start()
        self.assertFalse(self.dom.decl_git.with_name('decl.git.new').exists())
        self.assertTrue(any((a / 'objects').is_dir() for a in self.asides()))

    def test_identity_that_cannot_be_recorded(self):
        with mock.patch.object(Path, 'replace', side_effect=OSError(28, 'No space left on device')):
            self.assertIn('No space left', self.mount_fails(), 'never trusted unrecorded')
        self.assertFalse(self.dom.path('state', 'decl.git.dotgit').exists())
        self.assertFalse(self.dom.path('state', 'decl.git.dotgit.new').exists())
        self.assertFalse(context.guard_dotgit(self.dom), 'never trusted unrecorded')

    def test_only_real_repositories_are_left_out(self):
        self.start()
        scopes = self.decl / 'scopes'
        for name, make in (('emptyfile', lambda g: g.write_text('')), ('emptydir', lambda g: g.mkdir()),
                           ('other', lambda g: g.write_text('not a gitdir line\n'))):
            (scopes / name).mkdir()
            make(scopes / name / '.git')
            (scopes / name / 'tools.sh').write_text('true\n')
        for name, make in (('headdir', lambda g: (g.mkdir(), (g / 'HEAD').write_text('x'))),
                           ('gitfile', lambda g: g.write_text('gitdir: /nowhere\n')),
                           ('link', lambda g: g.symlink_to(self.tmp))):
            (scopes / name).mkdir()
            make(scopes / name / '.git')
        self.assertEqual(reconcile.nested_repos(self.decl), ['scopes/gitfile', 'scopes/headdir', 'scopes/link'])
        with mock.patch.object(reconcile, 'backup_push'), mock.patch.object(reconcile, 'log'):
            reconcile.commit_decl(self.dom, 'c')
        files = self.history('ls-files').stdout.split()
        for name in ('emptyfile', 'emptydir', 'other'):
            self.assertIn(f'scopes/{name}/tools.sh', files)

    def test_directory_that_becomes_a_repository_is_dropped_not_frozen(self):
        self.start()
        plain = self.decl / 'scopes' / 'plain'
        plain.mkdir()
        (plain / 'tools.sh').write_text('true\n')
        with mock.patch.object(reconcile, 'backup_push'), mock.patch.object(reconcile, 'log'):
            reconcile.commit_decl(self.dom, 'one')
            self.assertIn('scopes/plain/tools.sh', self.history('ls-files').stdout.split())
            (plain / '.git').mkdir()
            (plain / '.git' / 'HEAD').write_text('ref: refs/heads/main\n')
            reconcile.commit_decl(self.dom, 'two')
        self.assertNotIn('scopes/plain/tools.sh', self.history('ls-files').stdout.split())

    def mount(self, kind):
        with mock.patch.object(context, 'log'):
            return [r for r in context._history_mount(self.dom, kind) if r[1] == '/d/decl/.git']

    def test_older_sessions_of_any_kind_refuse_every_setup(self):
        """an older version's sessions could make their read-only mounts writable."""
        from domains.model import Session
        self.start()
        for kind in ('project', 'tool', 'service'):
            with self.subTest(kind=kind), \
                    mock.patch.object(Domain, 'live_sessions', return_value=[Session('s', kind, 'x', (), ())]):
                with self.assertRaisesRegex(context.Refuse, 'older version'):
                    context.guard_dotgit(self.dom)
                self.assertIn('older version', self.mount_fails())
                self.assertEqual(self.mount('project'), [(self.dom.decl_git, '/d/decl/.git', False)])

    def test_record_that_cannot_be_written_stops_writers_only(self):
        """any refusal: kinds that can't write decl/ start, with the history."""
        self.start()
        self.dom.path('state', 'decl.git.dotgit').unlink()
        with mock.patch.object(Path, 'replace', side_effect=OSError(28, 'No space left on device')):
            self.assertIn('No space left', self.mount_fails())
            self.assertEqual(self.mount('project'), [(self.dom.decl_git, '/d/decl/.git', False)])

    def test_any_error_while_setting_up_is_a_refusal(self):
        """never a session with decl/.git half set up; kinds that can't write decl/ start."""
        with mock.patch.object(context, 'write_decl_pointer', side_effect=RuntimeError('boom')):
            self.assertIn('boom', self.mount_fails())
            self.assertIn('do not run git', self.mount_fails())
            self.assertEqual(self.mount('project'), [(self.dom.path('state', 'decl.git.empty'), '/d/decl/.git', False)])
        self.assertTrue(any((a / 'objects').is_dir() for a in self.asides()))

    def test_identity_survives_a_changed_device_number(self):
        """st_dev changes across reboots on btrfs; the file system's id does not."""
        self.start()
        real = os.fstat

        def other_dev(fd):
            st = real(fd)
            fields = list(st)
            fields[2] = st.st_dev + 1
            return os.stat_result(fields)
        with mock.patch.object(context.os, 'fstat', other_dev):
            self.assertTrue(context.guard_dotgit(self.dom))

    def fresh_history(self):
        """A domain with no older decl/.git: the history made by ensure_decl_git."""
        shutil.rmtree(self.dotgit)
        with mock.patch.object(context, 'log'), mock.patch.object(reconcile, 'log'):
            reconcile.ensure_decl_git(self.dom)

    def test_history_is_made_under_the_lock(self):
        import fcntl
        import threading
        shutil.rmtree(self.dotgit)
        held = []
        real = reconcile._init_history

        def init(*a):
            def probe():
                with open(self.dom.path('state', 'decl.git.lock'), 'a') as f:
                    try:
                        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        held.append(False)
                    except BlockingIOError:
                        held.append(True)
            t = threading.Thread(target=probe)
            t.start()
            t.join()
            return real(*a)
        with mock.patch.object(reconcile, '_init_history', init), mock.patch.object(reconcile, 'log'), \
                mock.patch.object(context, 'log'):
            reconcile.ensure_decl_git(self.dom)
        self.assertEqual(held, [True])
        self.assertTrue((self.dom.decl_git / 'HEAD').is_file())
        self.assertTrue(context.has_history(self.dom))

    def test_history_without_head_is_left_to_the_user(self):
        """Not a history this tool made: never removed, moved or used; nothing recorded until then."""
        shutil.rmtree(self.dotgit)
        self.dom.decl_git.mkdir(parents=True)
        (self.dom.decl_git / 'keep').write_text('x')
        with mock.patch.object(reconcile, 'log'), mock.patch.object(context, 'log'), \
                self.assertRaisesRegex(Fail, 'has no HEAD: move it away by hand'):
            reconcile.ensure_decl_git(self.dom)
        self.assertEqual(os.listdir(self.dom.decl_git), ['keep'])
        (self.decl / 'new.toml').write_text('a = 1\n')
        with mock.patch.object(reconcile, 'log'), mock.patch.object(context, 'log'), self.assertRaises(Fail):
            reconcile.commit_decl(self.dom, 'apply')
        self.assertEqual(os.listdir(self.dom.decl_git), ['keep'])

    def test_older_containers_of_any_kind_refuse_every_setup(self):
        """Services of an older version had decl/ read-write; they are not sessions."""
        with mock.patch.object(Domain, 'uncovered_containers', return_value=['old-svc']):
            self.assertIn('old-svc', self.mount_fails())
        self.assertTrue((self.dotgit / 'objects').is_dir(), 'decl/.git untouched')

    def test_uncovered_containers_are_those_without_the_label(self):
        listed = [('svc', {'domain.service': 'old/s', 'domain.domain': 'old'}),
                  ('new', {'domain.domain': 'old', 'domain.decl-cover': '1'})]
        with mock.patch.object(Domain, 'uncovered_containers', _real_uncovered), \
                mock.patch.object(Podman, 'containers', return_value=listed) as ps:
            self.assertEqual(self.dom.uncovered_containers(check=True), ['svc'])
        self.assertEqual(ps.call_args.args, ('domain.domain=old',))
        self.assertEqual(ps.call_args.kwargs, {'check': True})
        from domains.util import DECL_COVER, label_args
        self.assertIn(f'{DECL_COVER}=1', label_args('d'))

    def test_refused_setup_mounts_nothing_over_a_link(self):
        self.start()
        shutil.rmtree(self.dotgit)
        self.dotgit.symlink_to(self.tmp)
        with mock.patch.object(Domain, 'uncovered_containers', return_value=['old-svc']):
            self.assertEqual(self.mount('project'), [])
            self.assertIn('older version', self.mount_fails())

    def test_index_refresh_that_failed_is_made_at_the_next_start(self):
        self.commit_first()
        (self.decl / 'scopes' / 'base' / 'Containerfile').write_text('FROM parent\n')
        real = context.ensure_decl_dotgit

        def refused(dom, index=False):
            if index:
                raise context.Refuse('no')
            return real(dom, index)
        with mock.patch.object(reconcile, 'backup_push'), mock.patch.object(reconcile, 'log'), \
                mock.patch.object(context, 'ensure_decl_dotgit', refused):
            reconcile.commit_decl(self.dom, 'change')
        self.assertTrue(self.dom.path('state', 'decl.git.index-stale').exists())
        self.assertNotEqual((self.dotgit / 'index').read_bytes(), (self.dom.decl_git / 'index').read_bytes())
        self.assertEqual(self.mount_fails(), '')
        self.assertEqual((self.dotgit / 'index').read_bytes(), (self.dom.decl_git / 'index').read_bytes())
        self.assertFalse(self.dom.path('state', 'decl.git.index-stale').exists())

    def test_nested_repositories_log_says_not_to_run_git(self):
        self.start()
        (self.decl / 'scopes' / 'base' / 'sub' / '.git').mkdir(parents=True)
        (self.decl / 'scopes' / 'base' / 'sub' / '.git' / 'HEAD').write_text('ref: refs/heads/main\n')
        with mock.patch.object(reconcile, 'backup_push'), mock.patch.object(reconcile, 'log') as said:
            reconcile.commit_decl(self.dom, 'change')
        self.assertTrue(any('do not run git' in c.args[0] for c in said.call_args_list if 'not recorded' in c.args[0]))

    def test_safety_checks_on_running_sessions_fail_rather_than_see_none(self):
        from domains import cli, tools
        with mock.patch.object(Domain, 'live_sessions', return_value=[]) as live:
            cli.require_idle(self.dom, ['old/p'])
            tools.in_use(self.dom, 'x')
        self.assertEqual([c.kwargs for c in live.call_args_list], [{'check': True}, {'check': True}])

    def test_git_runs_in_the_c_locale(self):
        """what git says is matched in English, whatever the user's locale."""
        self.assertEqual((reconcile.GIT_ENV['LC_ALL'], reconcile.GIT_ENV['LANGUAGE']), ('C', ''))
        seen = []
        real = reconcile.run

        def spy(argv, check=True, **kw):
            seen.append(kw.get('env') or {})
            return real(argv, check=check, **kw)
        with mock.patch.dict(os.environ, {'LANGUAGE': 'de', 'LC_ALL': 'de_DE.UTF-8'}), \
                mock.patch.object(reconcile, 'run', spy):
            self.start()
        self.assertTrue(seen)
        self.assertTrue(all(e.get('LC_ALL') == 'C' and e.get('LANGUAGE') == '' for e in seen))

    def test_head_directory_in_decl_git_is_renamed_not_walked(self):
        from domains import util
        self.start()
        (self.dotgit / 'HEAD').unlink()
        (self.dotgit / 'HEAD' / 'deep').mkdir(parents=True)
        with mock.patch.object(util, 'log') as said, mock.patch.object(context, 'log'), \
                mock.patch.object(util.shutil, 'rmtree', side_effect=AssertionError('walked')):
            context._history_mount(self.dom, 'admin')
        self.assertEqual((self.dotgit / 'HEAD').read_text(), 'ref: refs/heads/main\n')
        stale = list(self.dotgit.glob('.stale-HEAD-*'))
        self.assertEqual(len(stale), 1)
        self.assertTrue((stale[0] / 'deep').is_dir())
        self.assertTrue(any('remove it by hand' in c.args[0] and 'do not run git' in c.args[0]
                            for c in said.call_args_list))

    def test_commit_waits_while_older_containers_run(self):
        self.start()
        (self.decl / 'new.toml').write_text('a = 1\n')
        ran = []
        with mock.patch.object(Domain, 'uncovered_containers', return_value=['old-svc']), \
                mock.patch.object(reconcile, 'run', side_effect=lambda *a, **kw: ran.append(a)), \
                mock.patch.object(reconcile, 'backup_push') as push, mock.patch.object(reconcile, 'log') as said:
            reconcile.commit_decl(self.dom, 'apply')
        self.assertEqual(ran, [], 'no git runs')
        push.assert_not_called()
        self.assertTrue(any('not recorded' in c.args[0] and 'old-svc' in c.args[0] for c in said.call_args_list))
        with mock.patch.object(reconcile, 'backup_push'), mock.patch.object(reconcile, 'log'):
            reconcile.commit_decl(self.dom, 'apply')
        self.assertEqual(self.history('log', '--format=%s').stdout.split(), ['apply'])

    def test_backup_push_reads_the_account_of_the_history_only(self):
        seen = []

        def spy(argv, check=True, **kw):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, '', '')
        with mock.patch.object(reconcile, 'run', spy):
            reconcile.backup_push(self.dom, ['git'])
        self.assertIn(['git', 'config', '--local', '--get', 'github.account'], seen)

    def test_labelled_containers_with_sys_admin_are_older(self):
        """labelled by a version that still gave CAP_SYS_ADMIN: they can undo a mount."""
        listed = [('svc', {'domain.domain': 'old'}),
                  ('admin', {'domain.domain': 'old', 'domain.decl-cover': '1'}),
                  ('new', {'domain.domain': 'old', 'domain.decl-cover': '1'})]
        caps = {'admin': {'CAP_CHOWN', 'CAP_SYS_ADMIN'}, 'new': {'CAP_CHOWN'}}
        with mock.patch.object(Domain, 'uncovered_containers', _real_uncovered), \
                mock.patch.object(Podman, 'containers', return_value=listed), \
                mock.patch.object(Podman, 'container_traits', return_value=caps) as inspect:
            self.assertEqual(self.dom.uncovered_containers(check=True), ['admin', 'svc'])
        self.assertEqual(inspect.call_args.args, (['admin', 'new'],))
        self.assertEqual(inspect.call_args.kwargs, {'check': True})

    def test_container_traits_leave_out_a_container_gone_since(self):
        def engine(self, *args, check=True, **kw):
            names = [a for a in args[4:]] if args[:2] == ('container', 'inspect') else []
            if args[:2] == ('container', 'exists'):
                return subprocess.CompletedProcess(args, 1 if args[2] == 'gone' else 0, '', '')
            out = ''.join(f'{n}\t["CAP_CHOWN"]\n' for n in names if n not in ('gone', 'broken'))
            rc = 125 if {'gone', 'broken'} & set(names) else 0
            return subprocess.CompletedProcess(args, rc, out, 'no such container')
        with mock.patch.object(Podman, '__call__', engine):
            pod = Podman('podman')
            self.assertEqual(pod.container_traits(['a', 'gone'], check=True), {'a': {'CAP_CHOWN'}})
            with self.assertRaisesRegex(Fail, 'inspect failed'):
                pod.container_traits(['a', 'broken'], check=True)
            self.assertEqual(pod.container_traits(['a', 'broken']), {'a': {'CAP_CHOWN'}})

    def test_archiving_waits_when_sessions_cannot_be_listed(self):
        from domains import tools
        self.dom.update_state('tool-units', lambda st: st.setdefault('t', {}).update(unused_since=0))
        with mock.patch.object(tools, 'live_units', return_value={'t': 'image'}), \
                mock.patch.object(tools, 'in_use', side_effect=Fail('podman ps failed')), \
                mock.patch.object(tools, 'archive') as archive, mock.patch.object(tools, 'log') as said:
            tools.archive_unused(self.dom)
        archive.assert_not_called()
        self.assertTrue(any('archiving later' in c.args[0] for c in said.call_args_list))

    def test_loose_objects_are_packed_as_commits_go(self):
        self.fresh_history()
        with mock.patch.object(reconcile, 'LOOSE_LIMIT', 6), mock.patch.object(reconcile, 'backup_push'), \
                mock.patch.object(reconcile, 'log'):
            for i in range(6):
                (self.decl / f'f{i}.toml').write_text(f'a = {i}\n')
                reconcile.commit_decl(self.dom, f'c{i}')
        loose = int(self.history('count-objects').stdout.split()[0])
        self.assertLessEqual(loose, 6)
        self.assertTrue(list((self.dom.decl_git / 'objects' / 'pack').glob('*.pack')))
        self.assertEqual(len(self.history('log', '--format=%s').stdout.split()), 6)

    def test_shown_text_escapes_control_characters(self):
        import io
        from domains import util
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            util.log('name\x1b]0;x\x07\x9bJ end\n\tnext')
        self.assertEqual(err.getvalue(), 'name\\x1b]0;x\\x07\\x9bJ end\n\tnext\n')

    def test_containers_with_decl_writable_and_uncovered_are_older(self):
        out = ('svc\t["CAP_CHOWN"]\t[{"Destination":"/d/decl","RW":true}]\n'
               'adm\t["CAP_CHOWN"]\t[{"Destination":"/d/decl","RW":true},{"Destination":"/d/decl/.git","RW":false}]\n'
               'ro\t["CAP_CHOWN"]\t[{"Destination":"/d/decl","RW":false}]\n'
               'odd\t["CAP_CHOWN"]\t{"x":1}\n')

        def engine(self, *args, check=True, **kw):
            return subprocess.CompletedProcess(args, 0, out, '')
        with mock.patch.object(Podman, '__call__', engine):
            traits = Podman('podman').container_traits(['svc', 'adm', 'ro', 'odd'], check=True)
        self.assertIn('DECL_UNCOVERED', traits['svc'])
        self.assertNotIn('DECL_UNCOVERED', traits['adm'])
        self.assertNotIn('DECL_UNCOVERED', traits['ro'])
        self.assertEqual(traits['odd'], {'?'})
        listed = [(n, {'domain.domain': 'old', 'domain.decl-cover': '1'}) for n in traits]
        with mock.patch.object(Domain, 'uncovered_containers', _real_uncovered), \
                mock.patch.object(Podman, 'containers', return_value=listed), \
                mock.patch.object(Podman, 'container_traits', return_value=traits):
            self.assertEqual(self.dom.uncovered_containers(check=True), ['odd', 'svc'])

    def test_container_exists_that_hangs_fails(self):
        def engine(self, *args, check=True, **kw):
            if args[:2] == ('container', 'exists'):
                raise subprocess.TimeoutExpired(args, kw.get('timeout'))
            return subprocess.CompletedProcess(args, 125, '', 'no such container')
        with mock.patch.object(Podman, '__call__', engine), self.assertRaisesRegex(Fail, 'inspect failed'):
            Podman('podman').container_traits(['a'], check=True)

    def test_objects_that_cannot_be_counted_are_said(self):
        self.fresh_history()
        real = reconcile.run

        def no_count(argv, check=True, **kw):
            if 'count-objects' in argv:
                return subprocess.CompletedProcess(argv, 128, b'', b'fatal: broken')
            return real(argv, check=check, **kw)
        (self.decl / 'a.toml').write_text('a = 1\n')
        with mock.patch.object(reconcile, 'run', no_count), mock.patch.object(reconcile, 'backup_push'), \
                mock.patch.object(reconcile, 'log') as said:
            reconcile.commit_decl(self.dom, 'first')
        self.assertTrue(any('could not be counted' in c.args[0] for c in said.call_args_list))

    def test_long_name_renamed_out_of_gits_way_stays_within_name_max(self):
        from domains import util
        d = self.tmp / 'long'
        d.mkdir()
        (d / ('n' * 255)).write_text('x\n')
        fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
        try:
            new = util.rename_stale(fd, 'n' * 255)
        finally:
            os.close(fd)
        self.assertTrue((d / new).is_file())

    def test_nested_repository_with_a_line_break_is_shown_in_one_line(self):
        self.fresh_history()
        nested = self.decl / 'a\nwarning: forged'
        (nested / '.git').mkdir(parents=True)
        (nested / '.git' / 'HEAD').write_text('ref: refs/heads/main\n')
        with mock.patch.object(reconcile, 'backup_push'), mock.patch.object(reconcile, 'log') as said:
            reconcile.commit_decl(self.dom, 'first')
        shown = [c.args[0] for c in said.call_args_list if 'git repositories inside' in c.args[0]]
        self.assertTrue(shown and 'a\\x0awarning: forged' in shown[0])

    def test_status_escapes_a_stored_error(self):
        import io
        from domains import status
        self.dom.update_state('apply', lambda st: st.update(time=0, ok=False, error='bad \x1b]0;x\x07 name'))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status.show(self.dom)
        self.assertIn('bad \\x1b]0;x\\x07 name', out.getvalue())
        self.assertNotIn('\x1b', out.getvalue())

    def test_status_shows_problem_names_in_one_line_whatever_their_bytes(self):
        import io
        from domains import status
        (self.decl / 'tools' / 'bad\nname\x1b.toml').parent.mkdir(exist_ok=True)
        (self.decl / 'tools' / 'bad\nname\x1b.toml').write_text('x = 1\n')
        (self.decl / os.fsdecode(b'tools/\xff.toml')).write_text('x = 1\n')
        dom = Domain('old')
        self.assertTrue(any('bad\\x0aname\\x1b' in p for p in dom.problems), dom.problems)
        dom.problems.append('tool x: broken\nFAKE line\x1b')       # a parser's message may quote the file
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw, encoding='utf-8')
        with contextlib.redirect_stdout(out):
            status.show(dom)
            out.flush()
        shown = raw.getvalue()
        self.assertIn(b'PROBLEM: tool bad\\x0aname\\x1b', shown)
        self.assertIn(b'\\udcff', shown)
        self.assertIn(b'broken\\x0aFAKE line\\x1b', shown)
        self.assertNotIn(b'\x1b', shown)

    def doctor_shows(self, problem, encoding):
        """What doctor prints of a domain's PROBLEM on a strict stdout in ENCODING."""
        import io
        from domains import install
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw, encoding=encoding)      # strict, as a terminal's stdout
        dom = mock.Mock(problems=[problem])
        with contextlib.redirect_stdout(out), mock.patch.object(install, 'all_domains', return_value=['old']), \
                mock.patch.object(install, 'Domain', return_value=dom):
            try:
                install.doctor()
            except Exception as exc:    # noqa: the checks after the domain's line need a real machine
                self.assertNotIsInstance(exc, UnicodeError)
            out.flush()
        return raw.getvalue().decode(encoding)

    def test_doctor_shows_each_check_in_one_line(self):
        shown = self.doctor_shows('tool a\udcff\nFAKE ok line\x1b', 'utf-8')
        self.assertIn('tool a\\udcff\\x0aFAKE ok line\\x1b', shown)
        self.assertNotIn('\x1b', shown)

    def test_doctor_shows_any_name_on_an_ascii_terminal(self):
        self.assertIn('tool fix-\\xfc', self.doctor_shows('tool fix-\xfc', 'ascii'))

    def test_history_made_where_something_cannot_be_removed_fails(self):
        path = self.tmp / 'h'
        (path / 'refs' / 'heads').mkdir(parents=True)
        def remove(path, strict=True):
            if strict:
                raise PermissionError(13, 'Permission denied')
        with mock.patch.object(reconcile, 'remove', remove), self.assertRaises(OSError):
            reconcile._init_history(GIT, path, {**os.environ, **reconcile.GIT_ENV})

    def test_a_name_that_is_not_utf8_is_shown_escaped(self):
        from domains.util import escape_name
        self.assertEqual(escape_name(os.fsdecode(b'a\xffb\n')), 'a\\udcffb\\x0a')

    def test_escaped_text_is_encodable_anywhere(self):
        from domains.util import escape_text
        self.assertEqual(escape_text(os.fsdecode(b'a\xff\x1b\nb')), 'a\\udcff\\x1b\nb')

    def test_status_escapes_undeclared_data_caches_and_archives(self):
        import io
        from domains import status
        self.dom.path('projects', 'p\x1b[2K\nPROBLEM: b').mkdir(parents=True)
        self.dom.path('caches', 'c\x1b[1K\nPROBLEM: c').mkdir(parents=True)
        self.dom.path('archive', 'tools').mkdir(parents=True)
        self.dom.path('archive', 'tools', 't\x1b[3K.tar.zst').write_text('')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status.show(self.dom)
        text = out.getvalue()
        self.assertNotIn('\x1b', text)
        self.assertNotIn('\nPROBLEM', text)
        self.assertIn('p\\x1b[2K\\x0aPROBLEM: b', text)
        self.assertIn('c\\x1b[1K\\x0aPROBLEM: c', text)
        self.assertIn('t\\x1b[3K.tar.zst', text)

    def test_text_files_are_read_and_written_as_utf8(self):
        """Every read_text, write_text, open and os.fdopen in the tool names its encoding: the locale's
        may not be UTF-8. Not checked: subprocess calls with text=True, which decode with the
        locale's encoding."""
        import ast
        import domains
        src, missing = Path(domains.__file__).parent, []
        for path in src.rglob('*.py'):
            if path.parent.name == 'remote':        # runs on other hosts, reads only its own ASCII files
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
                if not isinstance(node, ast.Call):
                    continue
                f, kws = node.func, {k.arg for k in node.keywords}
                name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ''
                mode = node.args[1].value if len(node.args) > 1 and isinstance(node.args[1], ast.Constant) else 'r'
                stream = (isinstance(f, ast.Name) and name == 'open') or (
                    isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == 'os'
                    and name == 'fdopen')       # not os.open (flags) nor tarfile.open
                text = name in ('read_text', 'write_text') or (stream and 'b' not in str(mode))
                if text and 'encoding' not in kws:
                    missing.append(f'{path.relative_to(src)}:{node.lineno}')
        self.assertEqual(missing, [])

    def test_env_files_are_rewritten_in_any_locale(self):
        path = self.tmp / 'env'
        path.write_text('NAME=fix-\xfc\n', encoding='utf-8')
        self.in_c_locale('from domains.util import update_env_file\n'
                         'update_env_file(pathlib.Path(sys.argv[1]), "OTHER", "x")\n'
                         'update_env_file(pathlib.Path(sys.argv[1]), "OTHER", "y")', path)
        self.assertEqual(path.read_text(encoding='utf-8'), 'NAME=fix-\xfc\nOTHER=y\n')

    def in_c_locale(self, code, *args):
        """CODE's output, run with this tool in the C locale (ASCII, no UTF-8 mode)."""
        import domains
        env = {**os.environ, 'LC_ALL': 'C', 'PYTHONUTF8': '0', 'PYTHONPATH': str(Path(domains.__file__).parents[1])}
        return subprocess.run([sys.executable, '-X', 'utf8=0', '-c', 'import sys, pathlib\n' + code, *map(str, args)],
                              env=env, check=True, capture_output=True, text=True).stdout

    def test_markers_are_written_as_utf8_in_any_locale(self):
        path = self.tmp / 'marker'
        self.in_c_locale('from domains.util import write_atomic\n'
                         'write_atomic(pathlib.Path(sys.argv[1]), "fix-\\xfc\\n")', path)
        self.assertEqual(path.read_text(encoding='utf-8'), 'fix-\xfc\n')


class Labels(unittest.TestCase):
    def test_label_args_sets_every_label_this_tool_reads(self):
        """an image's labels never stand in for the container's."""
        from domains.util import OWN_LABELS, label_args
        got = label_args('d', {'domain.kind': 'project', 'domain.decl-cover': '1'})
        pairs = [got[i + 1] for i in range(0, len(got), 2)]
        self.assertTrue(all(got[i] == '--label' for i in range(0, len(got), 2)))
        self.assertEqual(pairs[0], 'domain.domain=d')
        self.assertEqual(sorted(pairs[1:]), sorted(
            f'{k}={"project" if k == "domain.kind" else "1" if k == "domain.decl-cover" else ""}' for k in OWN_LABELS))
        from domains.model import _session
        self.assertIn('domain.session', OWN_LABELS)
        self.assertIn('domain.launcher', OWN_LABELS)
        with self.assertRaises(ValueError):
            label_args('d', {'domain.other': 'x'})
        self.assertFalse(_session('d', 'n', dict(p.split('=', 1) for p in pairs)).covered is False)

    def test_every_container_sets_its_labels(self):
        src = Path(reconcile.__file__).parent
        found = 0
        for path in src.rglob('*.py'):
            text = path.read_text()
            for match in re.finditer(r"'run', '--rm'", text):
                start = text.rfind('\n', 0, match.start())
                stmt = text[start:text.find('\n\n', match.start())].split('for key')[0]
                found += 1
                self.assertIn('label_args(', stmt, f'{path.name}: {stmt[:200]}')
                self.assertNotIn("'--label'", stmt, f'{path.name}: labels set by hand (images\' build labels are fine)')
        self.assertGreaterEqual(found, 8)

    def test_sessions_say_they_cover_decl_git(self):
        text = (Path(reconcile.__file__).parent / 'sessions.py').read_text()
        blocks = [text[m.start():text.index('})', m.start())] for m in re.finditer(r'label_args\(dom\.name, \{', text)]
        sessions = [b for b in blocks if "'domain.session': '1'" in b]
        self.assertEqual(len(sessions), 2)
        for b in sessions:
            self.assertIn("DECL_COVER: '1'", b)

    def test_enter_sets_up_decl_git_before_anything_else(self):
        """a refused start leaves no snapshot, log line or broker behind."""
        import inspect
        from domains import sessions
        text = inspect.getsource(sessions.enter)
        first = text.index('context.mounts_for(')
        for later in ('snapshots.take(', 'SessionBroker(', 'append_log(', 'agents.prepare('):
            self.assertLess(first, text.index(later), later)




class EnvNames(unittest.TestCase):
    def test_secret_names_are_not_the_launchers(self):
        from domains.util import SECRET_NAME
        for name in ('DOMAIN', 'DOMAIN_NESTED', 'DOMAIN_FORWARDED_PORTS'):
            self.assertIsNone(SECRET_NAME.fullmatch(name), name)
        for name in ('TOKEN', 'DOMAINS', 'MY_DOMAIN', '_X'):
            self.assertIsNotNone(SECRET_NAME.fullmatch(name), name)

    def test_declared_env_keeps_only_variable_names(self):
        with mock.patch('domains.util.log'):
            self.assertEqual(declared_env({'A': 1, 'B=C': 'x', '': 'y', '1A': 'z'}, 't'), {'A': '1'})


class DeclaredEnv(MachineTest):
    def test_launcher_names_are_dropped(self):
        with mock.patch('domains.util.log') as log:
            env = declared_env({'A': 1, 'DOMAIN': 'x', 'DOMAIN_LOCK_STAGE': 'inner', 'DOMAINS': 'y',
                                'MY_DOMAIN': 'z'}, 'scope base')
        self.assertEqual(env, {'A': '1', 'DOMAINS': 'y', 'MY_DOMAIN': 'z'})
        self.assertEqual(log.call_count, 2)

    def test_every_declared_env_is_filtered(self):
        self.domain('one', {**simple(),
                            'scopes/base/scope.toml': '[env]\nDOMAIN_LOCK_STAGE = "inner"\nS = "1"\n',
                            'projects/app/project.toml': 'scope = "base"\n[env]\nDOMAIN = "two"\nP = "1"\n'})
        dom = Domain('one')
        with mock.patch('domains.util.log'), mock.patch.object(context, 'mounts_for', return_value=[]), \
                mock.patch.object(Domain, 'image', return_value='img'):
            _, env, _ = context.project_container(dom, 'app')
        self.assertEqual((env['S'], env['P'], env['DOMAIN']), ('1', '1', 'one'))
        self.assertNotIn('DOMAIN_LOCK_STAGE', env)


    def test_service_env_drops_launcher_names(self):
        from helpers import simple as simple_
        self.domain('svc', {**simple_(), 'services/s.toml':
                            'project = "app"\ncommand = ["x"]\nenv = { DOMAIN_NESTED = "1", DOMAIN_SESSION = "admin", A = "1" }\n'})
        from domains import locks
        dom = Domain('svc')
        locks.lock(dom)
        with mock.patch('domains.services.log'):
            spec = services.spec(dom, 's')
        self.assertEqual(spec['env'], {'A': '1'})


class Launches(unittest.TestCase):
    def test_every_container_drops_sys_admin(self):
        src = Path(reconcile.__file__).parent
        found = 0
        for path in src.rglob('*.py'):
            text = path.read_text()
            for match in re.finditer(r"'run', '--rm'", text):
                start = text.rfind('\n', 0, match.start())
                stmt = text[start:text.find('\n\n', match.start())].split('for key')[0]
                found += 1
                self.assertTrue(any(k in stmt for k in ('NO_SYS_ADMIN', 'session_options', '--cap-drop=all')),
                                f'{path.name}: {stmt[:200]}')
        self.assertGreaterEqual(found, 7)


class StoredSecrets(unittest.TestCase):
    def test_a_reserved_name_stored_earlier_can_be_removed_not_set(self):
        s = {'secrets': ['DOMAIN_NESTED'], 'domain': 'd', 'name': 's'}
        with mock.patch.object(services, 'secret_names', return_value={'DOMAIN_NESTED'}), \
                mock.patch.object(services, 'store_secret') as store, \
                mock.patch.object(services, 'label', return_value='d/s'), mock.patch('builtins.print'):
            services.secret_command(None, s, 'DOMAIN_NESTED', unset=True)
            store.assert_called_once_with(None, s, 'DOMAIN_NESTED', None)
            with self.assertRaises(Fail):
                services.secret_command(None, s, 'DOMAIN_NESTED')


class SessionOptions(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        self.tmp = Path(tempfile.mkdtemp(prefix='domains-test-'))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        patcher = mock.patch.dict(os.environ, {'XDG_CACHE_HOME': str(self.tmp)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.default = self.tmp / 'seccomp.json'
        self.default.write_text(json.dumps({'defaultAction': 'SCMP_ACT_ERRNO', 'syscalls': [
            {'names': ['read'], 'action': 'SCMP_ACT_ALLOW'},
            {'names': ['setns', 'sethostname'], 'action': 'SCMP_ACT_ALLOW', 'includes': {'caps': ['CAP_SYS_ADMIN']}},
            {'names': ['setns', 'sethostname'], 'action': 'SCMP_ACT_ERRNO', 'excludes': {'caps': ['CAP_SYS_ADMIN']}},
            {'names': ['chroot'], 'action': 'SCMP_ACT_ALLOW', 'includes': {'caps': ['CAP_SYS_CHROOT']}}]}))
        patcher = mock.patch.object(Podman, 'SECCOMP_DEFAULTS', (str(self.tmp / 'missing'), str(self.default)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_no_sys_admin_ever(self):
        # With CAP_SYS_ADMIN in the container, a session could remount its read-only mounts. Also
        # dropped: a containers.conf default_capabilities could list it.
        for nested in (True, False):
            opts = Podman.session_options(nested)
            self.assertEqual(opts[opts.index('--cap-drop') + 1], 'SYS_ADMIN')
            self.assertFalse([o for i, o in enumerate(opts) if 'SYS_ADMIN' in o and opts[i - 1] != '--cap-drop'])

    def test_sessions_nest_only_with_the_profile(self):
        from domains import sessions
        dom = mock.Mock()
        dom.nested.return_value = True
        self.assertTrue(sessions.session_nested(dom, 'base'))
        with mock.patch.object(Podman, 'SECCOMP_DEFAULTS', (str(self.tmp / 'missing'),)), \
                mock.patch('domains.platform.engine.log'):
            self.assertFalse(sessions.session_nested(dom, 'base'), 'session-init must not try to nest')
        dom.nested.return_value = False
        self.assertFalse(sessions.session_nested(dom, 'base'))

    def test_profile_not_writable_means_no_nested_containers(self):
        os.environ['XDG_CACHE_HOME'] = str(self.default)       # a file: mkdir fails
        with mock.patch('domains.platform.engine.log'):
            self.assertIsNone(Podman.session_seccomp())
        os.environ['XDG_CACHE_HOME'] = str(self.tmp / 'cache')
        (self.tmp / 'cache' / 'domains' / 'session-seccomp.json').mkdir(parents=True)   # replace fails
        with mock.patch('domains.platform.engine.log'):
            self.assertIsNone(Podman.session_seccomp())
        self.assertEqual([p.name for p in (self.tmp / 'cache' / 'domains').iterdir()], ['session-seccomp.json'],
                         'no temporary file left')

    def test_nested_sessions_get_the_tun_device_for_their_network(self):
        with mock.patch('os.path.exists', return_value=True):
            opts = Podman.session_options(True)
        self.assertIn('/dev/net/tun', opts)
        with mock.patch('os.path.exists', return_value=False):
            self.assertNotIn('/dev/net/tun', Podman.session_options(True), 'podman refuses a missing device')
        self.assertNotIn('/dev/fuse', Podman.session_options(False))

    def test_seccomp_as_with_sys_admin(self):
        opts = Podman.session_options(True)
        path = opts[opts.index('--security-opt', opts.index('/dev/fuse')) + 1].removeprefix('seccomp=')
        with open(path) as f:
            rules = json.load(f)['syscalls']
        allowed = {n for r in rules if r['action'] == 'SCMP_ACT_ALLOW' and 'caps' not in r.get('includes', {})
                   for n in r['names']}
        self.assertTrue({'read', 'setns', 'sethostname'} <= allowed, 'nested Podman needs setns')
        self.assertNotIn('chroot', allowed, 'other capabilities keep their conditions')
        self.assertFalse([r for r in rules if r['action'] == 'SCMP_ACT_ERRNO' and 'setns' in r['names']])
        self.assertNotIn('seccomp', ' '.join(Podman.session_options(False)))

    def test_no_default_profile(self):
        with mock.patch.object(Podman, 'SECCOMP_DEFAULTS', (str(self.tmp / 'missing'),)), \
                mock.patch('domains.platform.engine.log') as log:
            self.assertIsNone(Podman.session_seccomp())
            self.assertNotIn('seccomp', ' '.join(Podman.session_options(True)))
        log.assert_called()


if __name__ == '__main__':
    unittest.main()
