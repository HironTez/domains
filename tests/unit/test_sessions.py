import unittest

from domains import forge
from domains.model import Domain
from domains.sessions import admin_command
from domains.util import Fail

from helpers import MachineTest, simple

PINNED = 'registry.example/app:1@sha256:' + '0' * 64


class AdminCommand(MachineTest):
    """What a session's `domain ...` request may turn into on the main machine."""

    def setUp(self):
        super().setUp()
        files = simple()
        files.update({'projects/other/project.toml': 'scope = "base"\n',
                      'services/api.toml': 'project = "app"\ncommand = ["run"]\n',
                      'services/ui.toml': '[build]\nproject = "other"\nrepo = "ui"\n',
                      'services/db.toml': f'image = "{PINNED}"\n'})
        self.domain('one', files)
        self.domain('two', simple('[20100, 20199]'))
        self.dom = Domain('one')

    def test_admin_session(self):
        self.assertEqual(admin_command(self.dom, ['status']), ['status', 'one'])
        self.assertEqual(admin_command(self.dom, ['service', 'list']), ['service', 'list', 'one'])
        self.assertEqual(admin_command(self.dom, ['service', 'logs', 'db', '-n', '5']),
                         ['service', 'logs', 'one/db', '--lines', '5'])
        self.assertEqual(admin_command(self.dom, ['service', 'secret', 'one/db', 'PW', '--generate']),
                         ['service', 'secret', 'one/db', 'PW', '--generate'])

    def test_only_its_own_domain(self):
        for argv in (['status', 'two'], ['service', 'list', 'two'], ['service', 'stop', 'two/db']):
            with self.subTest(argv=argv), self.assertRaisesRegex(Fail, 'can only manage one'):
                admin_command(self.dom, argv)

    def test_never_removals_exposure_or_relock(self):
        for argv in (['service', 'rm', 'db'], ['service', 'purge', 'db'], ['service', 'expose', 'db'],
                     ['relock', 'one'], ['rollback', 'one'], ['apply', 'one'], ['service', 'seed', 'db']):
            with self.subTest(argv=argv), self.assertRaisesRegex(Fail, 'not available'):
                admin_command(self.dom, argv)

    def test_options_are_allowlisted(self):
        for argv in (['service', 'logs', 'db', '--follow'], ['service', 'logs', 'db', '-n', 'x'],
                     ['service', 'stop', 'db', '--generate'], ['service', 'list', '--wait', '3'],
                     ['service', 'secret', 'db', 'bad name'], ['service', 'secret', 'db'],
                     ['service', 'stop', '../x'], [], ['--help'], 'status', [1]):
            with self.subTest(argv=argv), self.assertRaises(Fail):
                admin_command(self.dom, argv)

    def test_project_session_gets_only_its_services(self):
        self.assertEqual(admin_command(self.dom, ['service', 'restart', 'api'], project='app'),
                         ['service', 'restart', 'one/api'])
        self.assertEqual(admin_command(self.dom, ['service', 'logs', 'ui'], project='other'),
                         ['service', 'logs', 'one/ui'])
        for argv in (['service', 'restart', 'ui'], ['service', 'restart', 'db']):
            with self.subTest(argv=argv), self.assertRaisesRegex(Fail, 'manages only'):
                admin_command(self.dom, argv, project='app')
        for argv in (['status'], ['service', 'stop', 'api'], ['service', 'list']):
            with self.subTest(argv=argv), self.assertRaisesRegex(Fail, 'not available in a project session'):
                admin_command(self.dom, argv, project='app')


class Accounts(unittest.TestCase):
    def test_parse_account(self):
        self.assertEqual(forge.parse_account('bot'), ('bot', 'github.com'))
        self.assertEqual(forge.parse_account('bot@git.example.com'), ('bot', 'git.example.com'))
        for bad in ('', None, '@host', 'a b', 'bot@', '../x'):
            with self.subTest(bad=bad), self.assertRaises(Fail):
                forge.parse_account(bad)

    def test_account_name_round_trips(self):
        for text in ('bot', 'bot@git.example.com'):
            self.assertEqual(forge.account_name(*forge.parse_account(text)), text)

    def test_logged_in(self):
        status = ('github.com\n  ✓ Logged in to github.com account bot (keyring)\n'
                  'git.example.com\n  ✓ Logged in to git.example.com as other (GH_TOKEN)\n')
        self.assertEqual(forge.logged_in(status), ['bot', 'other@git.example.com'])


if __name__ == '__main__':
    unittest.main()
