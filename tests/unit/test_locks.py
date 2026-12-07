import unittest

from domains import locks
from domains.model import Domain
from domains.util import Fail

from helpers import MachineTest, simple

SSH_ALLOC = '\n[hosts.server]\nuser = "{}"\n'


class Ports(MachineTest):
    def test_overlap_with_a_locked_domain_is_refused(self):
        self.domain('one', simple('[20000, 20099]'))
        locks.lock(Domain('one'))
        self.domain('two', simple('[20050, 20199]'))
        with self.assertRaisesRegex(Fail, 'overlap with domain one'):
            locks.lock(Domain('two'))

    def test_adjacent_ranges_are_fine(self):
        self.domain('one', simple('[20000, 20099]'))
        locks.lock(Domain('one'))
        self.domain('two', simple('[20100, 20199]'))
        self.assertEqual(locks.lock(Domain('two'))['ports'], [20100, 20199])

    def test_bad_ranges(self):
        for ports in ('[500, 600]', '[20100, 20000]', '[20000]', '["a", "b"]', '[20000, 70000]'):
            with self.subTest(ports=ports):
                self.domain('one', simple(ports))
                with self.assertRaisesRegex(Fail, 'ports must be'):
                    locks.lock(Domain('one'))

    def test_edit_after_locking_is_drift_not_effect(self):
        decl = self.domain('one', simple('[20000, 20099]'))
        locks.lock(Domain('one'))
        (decl / 'domain.toml').write_text('schema = 1\nports = [30000, 30099]\n')
        dom = Domain('one')
        self.assertEqual(dom.lock()['ports'], [20000, 20099])
        self.assertEqual(dom.port_range(), (20000, 20099))
        self.assertIn('ports', locks.drift(dom))

    def test_relock_adopts_and_rechecks(self):
        self.domain('one', simple('[20000, 20099]'))
        locks.lock(Domain('one'))
        decl = self.domain('two', simple('[20100, 20199]'))
        locks.lock(Domain('two'))
        (decl / 'domain.toml').write_text('schema = 1\nports = [20050, 20150]\n')
        with self.assertRaisesRegex(Fail, 'overlap'):
            locks.relock(Domain('two'))
        (decl / 'domain.toml').write_text('schema = 1\nports = [20200, 20299]\n')
        old, new = locks.relock(Domain('two'))
        self.assertEqual((old['ports'], new['ports']), ([20100, 20199], [20200, 20299]))
        self.assertEqual(locks.drift(Domain('two')), [])


class HostAllocations(MachineTest):
    def setUp(self):
        super().setUp()
        self.host('server', 'kind = "ssh"\naddress = "server.example.net"\n')

    def test_two_domains_cant_share_an_account(self):
        self.domain('one', simple('[20000, 20099]', SSH_ALLOC.format('svc')))
        locks.lock(Domain('one'))
        self.domain('two', simple('[20100, 20199]', SSH_ALLOC.format('svc')))
        with self.assertRaisesRegex(Fail, 'user svc already belongs to domain one'):
            locks.lock(Domain('two'))

    def test_root_and_unknown_keys_are_refused(self):
        for alloc in ('user = "root"', 'user = "a"\nuid = 5', 'user = "bad name"'):
            with self.subTest(alloc=alloc):
                self.domain('one', simple(extra=f'\n[hosts.server]\n{alloc}\n'))
                with self.assertRaises(Fail):
                    locks.lock(Domain('one'))

    def test_unknown_host(self):
        self.domain('one', simple(extra='\n[hosts.nowhere]\nuser = "a"\n'))
        with self.assertRaisesRegex(Fail, "unknown host 'nowhere'"):
            locks.lock(Domain('one'))

    def test_relock_refuses_an_account_change(self):
        decl = self.domain('one', simple(extra=SSH_ALLOC.format('svc')))
        locks.lock(Domain('one'))
        (decl / 'domain.toml').write_text(simple(extra=SSH_ALLOC.format('other'))['domain.toml'])
        self.assertIn('hosts.server', locks.drift(Domain('one')))
        with self.assertRaisesRegex(Fail, 'the account changes'):
            locks.relock(Domain('one'))

    def test_ssh_host_is_not_a_device(self):
        self.domain('one', simple(extra='\n[devices.server]\nandroid_user = 10\n'))
        with self.assertRaisesRegex(Fail, 'is not a device'):
            locks.lock(Domain('one'))


if __name__ == '__main__':
    unittest.main()
