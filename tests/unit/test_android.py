"""The phone as a device: permissions, special access and settings (adb faked)."""
import subprocess
import unittest

from domains.plugins import android
from domains.util import Fail

PKG = 'com.example.alarm'
OTHER = 'com.example.other'

DUMPSYS = f'''\
    declared permissions:
      {PKG}.DYNAMIC_RECEIVER_NOT_EXPORTED_PERMISSION: prot=signature
    requested permissions:
      android.permission.POST_NOTIFICATIONS
      android.permission.CAMERA
      android.permission.ACCESS_NOTIFICATION_POLICY
      android.permission.REQUEST_IGNORE_BATTERY_OPTIMIZATIONS
      android.permission.USE_FULL_SCREEN_INTENT
      android.permission.VIBRATE
    install permissions:
      android.permission.ACCESS_NOTIFICATION_POLICY: granted=true
      android.permission.USE_FULL_SCREEN_INTENT: granted=true
      android.permission.VIBRATE: granted=true
    User 0: ceDataInode=1 installed=true hidden=false
      installReason=0
      runtime permissions:
        android.permission.POST_NOTIFICATIONS: granted=true, flags=[ USER_SENSITIVE_WHEN_GRANTED]
        android.permission.CAMERA: granted=true, flags=[ ]
    User 10: ceDataInode=1 installed=true hidden=false
      installReason=0
      runtime permissions:
        android.permission.POST_NOTIFICATIONS: granted=false, flags=[ ]
        android.permission.CAMERA: granted=true, flags=[ ]

Queries:
  system apps queryable: false
'''


class FakeAdb:
    def __init__(self):
        self.calls = []
        self.settings = {('system', 'vibrate_on', 10): None, ('global', 'zen_mode', None): '0',
                         ('global', 'mode_ringer', None): '2'}
        self.volume = {4: 6}
        self.uid_mode = 'allow'

    def shell(self, *argv, check=False, timeout=600):
        self.calls.append(argv)
        out, rc = '', 0
        if argv[:2] == ('dumpsys', 'package'):
            out = DUMPSYS
        elif argv[:3] == ('cmd', 'package', 'query-services'):
            out = f'1 services found:\n  Service #0:\n    priority=0\n    {PKG}/.listener.ListenerService\n'
        elif argv[:2] == ('settings', 'get'):
            user = int(argv[3]) if argv[2] == '--user' else None
            value = self.settings.get((argv[-2], argv[-1], user))
            out = 'null' if value is None else value
        elif argv[:2] == ('settings', 'put'):
            user = int(argv[3]) if argv[2] == '--user' else None
            self.settings[(argv[-3], argv[-2], user)] = argv[-1]
        elif argv[:3] == ('cmd', 'audio', 'get-stream-volume'):
            out = f'AudioManager.getStreamVolume({argv[3]}) -> {self.volume.get(int(argv[3]), 5)}\n'
        elif argv[:3] == ('cmd', 'audio', 'get-max-volume'):
            out = f'AudioManager.getStreamMaxVolume({argv[3]}) -> 7\n'
        elif argv[:3] == ('cmd', 'audio', 'get-min-volume'):
            out = f'AudioManager.getStreamMinVolume({argv[3]}) -> {1 if argv[3] == "4" else 0}\n'
        elif argv[:3] == ('cmd', 'audio', 'set-volume'):
            self.volume[int(argv[3])] = int(argv[4])
        elif argv[:2] == ('appops', 'get'):
            out = f'Uid mode: {argv[-1]}: {self.uid_mode}\n{argv[-1]}: ignore; time=+2m ago\n'
        elif argv[:3] == ('pm', 'list', 'packages'):
            out = f'package:{PKG} uid:10320\n'
        elif argv[:2] == ('dumpsys', 'notification'):
            out = ('  Notification listeners:\n    Approved uids for user 10: [1010320]\n'
                   '  Condition providers:\n    Approved uids for user 0: [10320]\n'
                   '    Approved uids for user 10: [1010188]\n')
        elif argv[:3] == ('dumpsys', 'deviceidle', 'whitelist') and len(argv) == 3:
            out = f'system-excidle,com.android.x,10111\nuser,{PKG},10320\n'
        elif argv[:2] == ('dumpsys', 'user'):
            out = 'UserInfo{10:x:410} 10=RUNNING_UNLOCKED\n'
        return subprocess.CompletedProcess(argv, rc, out, '')


class Channel:
    def __init__(self):
        self.stdout, self.stderr = [], []

    def out(self, data):
        self.stdout.append(data)

    def err(self, data):
        self.stderr.append(data)


class Dom:
    name = 'acme'

    def state(self, name):
        return {'packages': [PKG]}


class Phone(unittest.TestCase):
    def setUp(self):
        self.adb = FakeAdb()
        self.channel = Channel()
        self.session = android.Session.__new__(android.Session)
        self.session.dom, self.session.channel, self.session.user = Dom(), self.channel, 10
        self.session.adb = self.adb
        self.session.host = type('Host', (), {'name': 'phone'})()

    def changes(self):
        reads = {'get', 'list', 'query-services', 'get-stream-volume', 'get-max-volume', 'get-min-volume'}
        return [c for c in self.adb.calls
                if not (set(c[:3]) & reads) and c[:2] not in (('dumpsys', 'package'), ('dumpsys', 'notification'),
                                                                ('dumpsys', 'user'))
                and c != ('dumpsys', 'deviceidle', 'whitelist')]

    def out(self):
        return ''.join(self.channel.stdout)

    # ---- permissions

    def test_permissions_shows_this_users_grants_and_special_access(self):
        self.assertEqual(self.session.permissions([PKG]), 0)
        out = self.out()
        self.assertIn('POST_NOTIFICATIONS: runtime, not granted', out)     # user 10's, not user 0's
        self.assertIn('CAMERA: runtime, granted', out)
        self.assertIn('VIBRATE: install-time, granted', out)
        self.assertIn('USE_FULL_SCREEN_INTENT: special access, app-op allow', out)   # the uid's mode wins
        self.assertIn('ACCESS_NOTIFICATION_POLICY: dnd-access off', out)   # approved in user 0 only
        self.assertIn('REQUEST_IGNORE_BATTERY_OPTIMIZATIONS: battery-unrestricted on', out)
        self.assertIn('notification-listener: off', out)
        self.assertNotIn('DYNAMIC_RECEIVER', out)                          # declared, not requested
        self.adb.uid_mode = 'default'                                      # then the package's
        self.assertEqual(self.session.access_state(PKG, 'USE_FULL_SCREEN_INTENT'), 'ignore')

    def test_grant_runs_each_kind_in_the_domains_user(self):
        rc = self.session.grant([PKG, 'POST_NOTIFICATIONS', 'android.permission.USE_FULL_SCREEN_INTENT',
                                 'notification-listener', 'ACCESS_NOTIFICATION_POLICY', 'battery-unrestricted'])
        self.assertEqual(rc, 0)
        self.assertEqual(self.changes(), [
            ('pm', 'grant', '--user', '10', PKG, 'android.permission.POST_NOTIFICATIONS'),
            ('appops', 'set', '--user', '10', '--uid', PKG, 'USE_FULL_SCREEN_INTENT', 'allow'),
            ('appops', 'set', '--user', '10', PKG, 'USE_FULL_SCREEN_INTENT', 'allow'),
            ('cmd', 'notification', 'allow_listener', f'{PKG}/.listener.ListenerService', '10'),
            ('cmd', 'notification', 'allow_dnd', PKG, '10'),
            ('dumpsys', 'deviceidle', 'whitelist', f'+{PKG}'),
        ])

    def test_revoke_is_the_opposite(self):
        self.session.revoke([PKG, 'CAMERA', 'USE_FULL_SCREEN_INTENT', 'notification-listener', 'dnd-access',
                             'REQUEST_IGNORE_BATTERY_OPTIMIZATIONS'])
        self.assertEqual(self.changes(), [
            ('pm', 'revoke', '--user', '10', PKG, 'android.permission.CAMERA'),
            ('appops', 'set', '--user', '10', '--uid', PKG, 'USE_FULL_SCREEN_INTENT', 'deny'),
            ('appops', 'set', '--user', '10', PKG, 'USE_FULL_SCREEN_INTENT', 'deny'),
            ('cmd', 'notification', 'disallow_listener', f'{PKG}/.listener.ListenerService', '10'),
            ('cmd', 'notification', 'disallow_dnd', PKG, '10'),
            ('dumpsys', 'deviceidle', 'whitelist', f'-{PKG}'),
        ])

    def test_nothing_runs_when_one_permission_is_refused(self):
        for bad, why in (('RECORD_AUDIO', 'does not request'), ('VIBRATE', 'install-time'),
                         ('SYSTEM_ALERT_WINDOW', 'does not request'), ('a;reboot', 'bad permission'),
                         ('android.permission.CAMERA x', 'bad permission')):
            with self.subTest(bad), self.assertRaisesRegex(Fail, why):
                self.session.grant([PKG, 'CAMERA', bad])
        self.assertEqual(self.changes(), [])

    def test_only_the_domains_apps(self):
        with self.assertRaisesRegex(Fail, 'not an app of domain acme'):
            self.session.grant([OTHER, 'CAMERA'])
        with self.assertRaisesRegex(Fail, 'not an app of domain acme'):
            self.session.permissions([OTHER])
        self.assertEqual(self.changes(), [])

    # ---- settings

    def test_set_a_per_user_setting(self):
        self.assertEqual(self.session.setting(['set', 'vibration', '0']), 0)
        self.assertEqual(self.changes(), [('settings', 'put', '--user', '10', 'system', 'vibrate_on', '0')])
        self.assertEqual(''.join(self.channel.stderr), 'vibration: default -> 0\n')

    def test_set_a_whole_phone_setting(self):
        self.session.setting(['set', 'do-not-disturb', 'alarms'])
        self.session.setting(['set', 'ringer-mode', 'vibrate'])
        self.session.setting(['set', 'stay-awake', '3'])
        self.assertEqual(self.changes(), [('cmd', 'notification', 'set_dnd', 'alarms'),
                                          ('cmd', 'audio', 'set-ringer-mode', 'VIBRATE'),
                                          ('settings', 'put', 'global', 'stay_on_while_plugged_in', '3')])

    def test_volume_within_the_streams_range(self):
        self.session.setting(['set', 'alarm-volume', '7'])
        self.assertEqual(self.adb.volume[4], 7)
        for bad in ('0', '8', '-1', '3 '):       # the alarm stream's minimum is 1
            with self.subTest(bad), self.assertRaisesRegex(Fail, 'not one of'):
                self.session.setting(['set', 'alarm-volume', bad])

    def test_values_and_names_are_checked(self):
        for args, why in ((['set', 'vibration', '2'], 'not one of'), (['set', 'vibration', '1;reboot'], 'not one of'),
                          (['set', 'ring-vibration-intensity', '4'], 'not one of'),
                          (['set', 'screen-off-timeout', '5'], 'not one of'),
                          (['set', 'adb_enabled', '1'], 'unknown setting'), (['get', 'x'], 'unknown setting'),
                          (['set', 'vibration'], 'usage')):
            with self.subTest(args), self.assertRaisesRegex(Fail, why):
                self.session.setting(args)
        self.assertEqual(self.changes(), [])

    def test_list_and_get(self):
        self.session.setting(['get', 'do-not-disturb'])
        self.assertEqual(self.out(), 'off\n')
        self.channel.stdout.clear()
        self.session.setting(['list'])
        self.assertEqual(len(self.out().splitlines()), len(android.SETTINGS))
        self.assertIn('(whole phone)', self.out())
        self.assertIn('(this Android user)', self.out())

    def test_dispatch_knows_the_new_commands(self):
        for command in ('permissions', 'grant', 'revoke', 'setting'):
            self.assertIn(command, android.COMMANDS)
            self.assertIn(command, android.USAGE)


if __name__ == '__main__':
    unittest.main()
