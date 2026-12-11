"""Android plugin: rooted Android phones as hosts (services) and devices (apps for sessions).

Enable it in config.toml (`plugins = ["android"]`), then describe the phone:

    # ~/.config/domains/hosts/phone.toml
    kind = "android"
    serial = "R5CN..."              # optional: adb serial, if more than one device is attached

    [[links]]                       # optional: phone side of a relay service on this machine,
    service = "shared/relay"        # e.g. reverse tethering: while that service runs, keep
    socket = "localabstract:relay"  # `adb reverse SOCKET tcp:PORT` in place and (after each
    port = 31416                    # reconnect) start the app's ACTION once
    component = "com.example.relay/.MainActivity"
    action = "com.example.relay.START"

A domain that runs services there:          A domain whose sessions use apps there:
    [hosts.phone]                               [devices.phone]
    uid = 2901          # 2900-2999             android_user = 10   # its own Android user
    memory = "4g"       # cap for all services
    size_gb = 32        # its storage image

The phone needs root (Magisk) and `domain host setup phone` once: it installs a small Alpine
runtime with Podman under /data/domains (each domain gets an ext4 image and a UID), plus a
Magisk module that starts it at boot. See docs/android.md.
"""
import hashlib
import os
import re
import secrets
import shlex
import struct
import subprocess
import tempfile
import zipfile
from pathlib import Path

from ... import config
from ...devices import DeviceKind
from ...hosts import register
from ...hosts.remote import DsvcKind, Transport
from ...util import Fail, log, run

RUNTIME = config.FILES / 'plugins' / 'android' / 'runtime'
RT = '/data/domains/.runtime'
ALPINE = 'https://dl-cdn.alpinelinux.org/alpine/latest-stable/releases/aarch64'
UIDS = range(2900, 3000)                      # Android's OEM-reserved UIDs
SIZE = re.compile(r'\d+[kmg]?', re.I)
DOMAIN = re.compile(r'[a-z0-9-]+')            # what the runtime accepts as a domain name
PKG = re.compile(r'[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+')
ACTIVITY = re.compile(r'[A-Za-z0-9_.$]+')
EXTRA_KEY = re.compile(r'[A-Za-z0-9_.-]+')


class Adb(Transport):
    def __init__(self, serial=None):
        self.serial = serial

    def adb(self, *args, input=None, check=True, timeout=600, text=True):
        argv = ['adb', *(['-s', self.serial] if self.serial else []), *args]
        try:
            result = run(argv, check=False, text=text, capture_output=True, input=input, timeout=timeout)
        except FileNotFoundError:
            raise Fail('adb is not installed')
        except subprocess.TimeoutExpired:
            raise Fail(f'adb {args[0]} timed out after {timeout} s')
        if check and result.returncode:
            err = result.stderr if text else result.stderr.decode(errors='replace')
            raise Fail(f'adb {args[0]} failed: {err.strip()[-2000:]}')
        return result

    def connected(self):
        try:
            return self.adb('get-state', check=False, timeout=10).stdout.strip() == 'device'
        except Fail:
            return False

    def root(self, command, check=True, timeout=900):
        """A root shell command on the phone (no pty; adb shell v2 returns the exit code)."""
        if "'" in command:
            raise Fail('internal: quote in a phone command')
        return self.adb('shell', '-T', f"su -c '{command}'", check=check, timeout=timeout)

    def shell(self, *argv, check=False, timeout=600):
        """A command as Android's shell user (not root)."""
        return self.adb('shell', '-T', ' '.join(shlex.quote(a) for a in argv), check=check, timeout=timeout)

    def _command(self, argv):
        for arg in argv:
            if not re.fullmatch(r'[A-Za-z0-9_./-]+', arg):
                raise Fail(f'internal: argument {arg!r} for the phone')
        return f'sh {RT}/runtime.sh enter {" ".join(argv)}'

    def run(self, argv, input=None, timeout=900):
        command = self._command(argv)
        staged = None
        if input is not None:
            # adb exec-in ends the remote command when stdin closes: stage the input as a file.
            staged = self.stage(input if isinstance(input, bytes) else input.encode())
            command = f'{command} < {staged}; rc=$?; rm -f {staged}; exit $rc'
        return self.root(command, check=False, timeout=timeout)

    def stage(self, data):
        stage = Path.home() / '.cache' / 'domains' / 'adb'     # on disk: /tmp may be a small tmpfs
        stage.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, local = tempfile.mkstemp(dir=stage, prefix='domains-')
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
            remote = f'/data/local/tmp/{Path(local).name}'
            self.adb('push', local, remote)
        finally:
            os.unlink(local)
        return remote

    def popen(self, argv, stdin=None, stdout=subprocess.PIPE):
        if stdin is not None:
            raise Fail('internal: streaming input to the phone is not supported (use run(input=...))')
        command = self._command(argv)
        return subprocess.Popen(['adb', *(['-s', self.serial] if self.serial else []), 'shell', '-T',
                                 f"su -c '{command}'"], stdout=stdout, stderr=subprocess.PIPE)


def _transport(host):
    return Adb(host.conf.get('serial'))


@register
class Android(DsvcKind):
    name = 'android'
    image_prefix = 'phone-'
    service_options = {'sysv_shm': bool}

    def validate_config(self, name, conf):
        unknown = set(conf) - {'kind', 'serial', 'links'}
        if unknown:
            raise Fail(f'host {name}: unknown keys {", ".join(sorted(unknown))}')
        if 'serial' in conf and not re.fullmatch(r'[A-Za-z0-9._:-]+', str(conf['serial'])):
            raise Fail(f'host {name}: bad serial')
        for link in conf.get('links', []):
            if (not isinstance(link, dict) or not isinstance(link.get('service'), str) or '/' not in link['service']
                    or not re.fullmatch(r'localabstract:[A-Za-z0-9._-]+', str(link.get('socket', '')))
                    or not isinstance(link.get('port'), int)
                    or not re.fullmatch(r'[a-z][a-z0-9_.]*/[A-Za-z0-9_.$]+', str(link.get('component', '')))
                    or not re.fullmatch(r'[A-Za-z0-9_.]+', str(link.get('action', '')))):
                raise Fail(f'host {name}: each [[links]] needs service = "DOMAIN/SERVICE", '
                           'socket = "localabstract:NAME", port, component = "pkg/.Activity", action')
        return conf

    # ---- allocations ---------------------------------------------------
    def validate_allocation(self, dom, host, alloc):
        if not DOMAIN.fullmatch(dom.name):
            raise Fail(f'{dom.name}: domains on Android hosts need a name of a-z, 0-9 and - only')
        unknown = set(alloc) - {'uid', 'memory', 'size_gb'}
        if unknown:
            raise Fail(f'{dom.name}: [hosts.{host.name}]: unknown keys {", ".join(sorted(unknown))}')
        uid = alloc.get('uid')
        if not isinstance(uid, int) or uid not in UIDS:
            raise Fail(f'{dom.name}: [hosts.{host.name}] uid must be in {UIDS.start}-{UIDS.stop - 1}')
        memory = str(alloc.get('memory', '4g'))
        if not SIZE.fullmatch(memory):
            raise Fail(f'{dom.name}: [hosts.{host.name}] memory must look like 4g')
        size = alloc.get('size_gb', 32)
        if not isinstance(size, int) or size < 1:
            raise Fail(f'{dom.name}: [hosts.{host.name}] size_gb must be a positive number')
        return {'uid': uid, 'memory': memory, 'size_gb': size}

    def clash(self, mine, theirs):
        return f'uid {mine["uid"]}' if mine['uid'] == theirs.get('uid') else None

    def relock_refusal(self, old, new):
        if old.get('uid') != new.get('uid'):
            return f'the uid of a domain on the phone never changes ({old.get("uid")} -> {new.get("uid")})'
        return None

    def validate_service(self, dom, name, spec):
        if 'user' in spec:
            raise Fail(f'service {name}: user is not supported on Android hosts')
        if not DOMAIN.fullmatch(name):
            raise Fail(f'service {name}: services on Android hosts need a name of a-z, 0-9 and - only')
        for volume in spec.get('volumes', {}).values():
            if not DOMAIN.fullmatch(volume):
                raise Fail(f'service {name}: volume names on Android hosts are a-z, 0-9 and - only')

    # ---- the agent -----------------------------------------------------
    def transport(self, host, dom, alloc):
        return _transport(host)

    def host_transport(self, host):
        return _transport(host)

    def agent_argv(self, host, dom, alloc):
        return ['dsvc']

    def connected(self, host):
        return _transport(host).connected()

    def parse_list(self, text):
        """The runtime's `dsvc list` prints a table: NAME STATE [since ...] mem=... ports=..."""
        found = []
        for line in text.splitlines():
            fields = line.split()
            if len(fields) >= 2:
                ports = next((f[6:] for f in fields if f.startswith('ports=')), '')
                found.append({'name': fields[0], 'state': fields[1],
                              'since': ' '.join(fields[3:5]) if len(fields) > 4 and fields[2] == 'since' else '',
                              'ports': [p for p in ports.split(',') if p],
                              'memory': next((f[4:] for f in fields if f.startswith('mem=')), '')})
        return found

    def prepare(self, host, dom, alloc):
        adb = _transport(host)
        if adb.root(f'test -x {RT}/rootfs/usr/local/sbin/domains-runtime', check=False).returncode:
            raise Fail(f'host {host.name}: the runtime is not installed (run: domain host setup {host.name})')
        low, high = dom.port_range()
        adb.root(f'sh {RT}/runtime.sh domain {dom.name} {alloc["uid"]} {alloc["size_gb"]} '
                 f'{low} {high} {alloc["memory"]}')

    def link(self, host, dom, alloc, forward, reverse):
        adb = _transport(host)
        low, high = dom.port_range()
        listed = adb.adb('forward', '--list', check=False).stdout
        for port in sorted(forward):
            if f'tcp:{port} tcp:{port}' not in listed:
                adb.adb('forward', f'tcp:{port}', f'tcp:{port}')
        for line in listed.splitlines():          # forwards of this domain's range no longer wanted
            m = re.search(r'tcp:(\d+) tcp:\d+', line)
            if m and low <= int(m[1]) <= high and int(m[1]) not in forward:
                adb.adb('forward', '--remove', f'tcp:{m[1]}', check=False)
        listed = adb.adb('reverse', '--list', check=False).stdout
        for port in sorted(reverse):
            if f'tcp:{port} tcp:{port}' not in listed:
                adb.adb('reverse', f'tcp:{port}', f'tcp:{port}')
        host.dsvc(dom, 'uplinks', *map(str, sorted(reverse)))

    def link_state(self, host, dom, alloc):
        return True if self.connected(host) else 'not connected'

    def forwarded(self, host):
        return _transport(host).adb('forward', '--list', check=False).stdout

    # ---- machine-level -------------------------------------------------
    def keepalive(self, host, domains):
        """Relay links of this phone (hosts/<name>.toml [[links]]) after reconnects."""
        from ...platform import manager
        from ...services import unit_name
        adb = _transport(host)
        listed = None
        for link in host.conf.get('links', []):
            domain, _, service = link['service'].partition('/')
            if not manager().is_active(unit_name(domain, service)):
                continue
            if listed is None:
                listed = adb.adb('reverse', '--list', check=False).stdout
            if f'{link["socket"]} tcp:{link["port"]}' in listed:
                continue
            adb.adb('reverse', link['socket'], f'tcp:{link["port"]}')
            adb.adb('shell', 'am', 'start', '-a', link['action'], '-n', link['component'], check=False)
            log(f'{host.name}: link {link["socket"]} -> 127.0.0.1:{link["port"]}, started {link["component"]}')

    def shell(self, host, dom, alloc):
        serial = host.conf.get('serial')
        os.execvp('adb', ['adb', *(['-s', serial] if serial else []), 'shell', '-t',
                          f"su -c 'sh {RT}/runtime.sh enter'"])

    def setup(self, host, args):
        """Install or update the runtime, its tools and the Magisk boot module."""
        adb = _transport(host)
        if not adb.connected():
            raise Fail(f'host {host.name} not connected')
        tmp = '/data/local/tmp/domains-setup'
        adb.adb('shell', f'rm -rf {tmp}; mkdir -p {tmp}')
        for name in ('runtime.sh', 'domains-runtime', 'dpodman', 'dsvc', 'sysvshm/libsysvshm.so'):
            adb.adb('push', str(RUNTIME / name), f'{tmp}/{Path(name).name}')
        adb.adb('push', str(RUNTIME / 'magisk-module'), f'{tmp}/module')
        adb.root(f'mkdir -p {RT} && chmod 711 /data/domains && chmod 700 {RT} && '
                 f'cp {tmp}/runtime.sh {RT}/runtime.sh && chmod 700 {RT}/runtime.sh')
        if adb.root(f'test -x {RT}/rootfs/bin/busybox', check=False).returncode:
            release = run(['curl', '-fsSL', f'{ALPINE}/latest-releases.yaml'], capture_output=True, text=True).stdout
            m = re.search(r'flavor: alpine-minirootfs\n(?:.*\n)*?\s+file: (\S+)\n(?:.*\n)*?\s+sha256: (\w+)', release)
            if not m:
                raise Fail('could not find the Alpine minirootfs release')
            with tempfile.TemporaryDirectory() as tmpdir:
                local = Path(tmpdir) / m[1]
                run(['curl', '-fsSL', '-o', str(local), f'{ALPINE}/{m[1]}'])
                if hashlib.sha256(local.read_bytes()).hexdigest() != m[2]:
                    raise Fail('Alpine minirootfs checksum mismatch')
                adb.adb('push', str(local), f'{tmp}/rootfs.tar.gz')
            adb.root(f'sh {RT}/runtime.sh install {tmp}/rootfs.tar.gz', timeout=1800)
        usr = f'{RT}/rootfs/usr/local'
        adb.root(f'mkdir -p {usr}/sbin {usr}/bin && cp {tmp}/domains-runtime {usr}/sbin/ && '
                 f'cp {tmp}/dpodman {tmp}/dsvc {usr}/bin/ && '
                 f'mkdir -p {usr}/lib/domains && cp {tmp}/libsysvshm.so {usr}/lib/domains/ && '
                 f'chmod 644 {usr}/lib/domains/libsysvshm.so && '
                 f'chmod 755 {usr}/sbin/domains-runtime {usr}/bin/dpodman {usr}/bin/dsvc && '
                 f'mkdir -p /data/adb/modules/domains && cp {tmp}/module/* /data/adb/modules/domains/ && '
                 f'chmod 755 /data/adb/modules/domains/service.sh')
        log('installing runtime packages (the phone needs internet access)')
        adb.root(f'sh {RT}/runtime.sh enter domains-runtime install; rc=$?; rm -rf {tmp}; exit $rc', timeout=1800)
        log(f'{host.name}: runtime ready; boot module installed (/data/adb/modules/domains)')


# --------------------------------------------------------------------------
# The phone as a device: apps in the domain's own Android user

USAGE = """\
  info                              Android user, registered apps
  install APK [--grant]             install into this domain's Android user (registers the app)
  uninstall PACKAGE
  start PACKAGE [ACTIVITY]          launcher activity by default
  stop|clear PACKAGE                force-stop / clear app data
  logcat PACKAGE [-n LINES] [-f]    only that app's log lines
  instrument PACKAGE/RUNNER [-e KEY VALUE]...   e.g. instrumentation tests
  screenshot > FILE.png             only while this domain's user is on screen
  input tap X Y | swipe X1 Y1 X2 Y2 [MS] | keyevent KEY... | text STRING
  ui                                UI hierarchy (uiautomator) as XML
  permissions PACKAGE               what the app requests and what it has in this user
  grant|revoke PACKAGE PERMISSION...   runtime permissions (POST_NOTIFICATIONS, CAMERA, ...),
                                    special access (SCHEDULE_EXACT_ALARM, USE_FULL_SCREEN_INTENT,
                                    SYSTEM_ALERT_WINDOW, ...), notification-listener, dnd-access,
                                    battery-unrestricted
  setting [list] | get NAME | set NAME VALUE   vibration, volumes, ringer, do not disturb, ...
"""


def apk_package(path):
    """Package name from an APK's binary AndroidManifest.xml."""
    data = zipfile.ZipFile(path).read('AndroidManifest.xml')
    strings, pos = [], 8
    while pos < len(data):
        ctype, hsize, csize = struct.unpack_from('<HHI', data, pos)
        if ctype == 0x0001:  # string pool
            count, _, flags, start = struct.unpack_from('<IIII', data, pos + 8)
            utf8 = flags & 0x100
            for i in range(count):
                off = pos + start + struct.unpack_from('<I', data, pos + hsize + 4 * i)[0]
                if utf8:  # UTF-16 length (1-2 bytes, skipped), then UTF-8 byte length (1-2 bytes)
                    off += 1 if data[off] < 0x80 else 2
                    n = data[off]
                    off += 1
                    if n & 0x80:
                        n = ((n & 0x7f) << 8) | data[off]
                        off += 1
                    strings.append(data[off:off + n].decode('utf-8', 'replace'))
                else:
                    n = struct.unpack_from('<H', data, off)[0]
                    strings.append(data[off + 2:off + 2 + 2 * n].decode('utf-16le', 'replace'))
        elif ctype == 0x0102:  # start element
            name = struct.unpack_from('<I', data, pos + 20)[0]
            if strings[name] == 'manifest':
                astart, asize, acount = struct.unpack_from('<HHH', data, pos + 24)
                for i in range(acount):
                    a = pos + 16 + astart + i * asize
                    aname, raw = struct.unpack_from('<II', data, a + 4)
                    if strings[aname] == 'package':
                        return strings[raw]
        if csize <= 0:
            break
        pos += csize
    raise Fail('no package name in AndroidManifest.xml')


def apps_state(dom, device):
    return f'device-{device}-apps'


class Session:
    """One request of a domain to the phone."""

    def __init__(self, host, dom, alloc, channel):
        self.host, self.dom, self.channel = host, dom, channel
        self.user = alloc['android_user']
        self.adb = _transport(host)

    def apps(self):
        return set(self.dom.state(apps_state(self.dom, self.host.name)).get('packages', []))

    def change_apps(self, add=(), remove=()):
        def change(state):
            state['packages'] = sorted((set(state.get('packages', [])) | set(add)) - set(remove))
        self.dom.update_state(apps_state(self.dom, self.host.name), change)

    def other_users(self):
        users = re.findall(r'UserInfo\{(\d+):', self.adb.shell('pm', 'list', 'users').stdout)
        return [int(u) for u in users if int(u) != self.user]

    def installed_for(self, package, user):
        out = self.adb.shell('pm', 'list', 'packages', '--user', str(user), package).stdout
        return f'package:{package}' in out.split()

    def registered(self, package):
        if not PKG.fullmatch(package or ''):
            raise Fail(f'bad package name {package!r}')
        if package not in self.apps():
            raise Fail(f'{package} is not an app of domain {self.dom.name} (install it with `device install`)')
        return package

    def ensure_user(self):
        if self.user == 0:
            return
        if f'{self.user}=RUNNING_UNLOCKED' not in self.adb.shell('dumpsys', 'user').stdout:
            self.channel.err(f'starting Android user {self.user}...\n')
            self.adb.shell('am', 'start-user', '-w', str(self.user), check=True)

    def foreground(self):
        current = self.adb.shell('am', 'get-current-user').stdout.strip()
        if current != str(self.user):
            raise Fail(f'the screen shows Android user {current}, not this domain\'s user {self.user}')

    def run(self, *argv, timeout=600):
        result = self.adb.shell(*argv, timeout=timeout)
        self.channel.out(result.stdout)
        self.channel.err(result.stderr)
        return result.returncode

    def info(self, args):
        self.channel.out(f'domain {self.dom.name}: Android user {self.user}\n'
                         f'apps: {", ".join(sorted(self.apps())) or "(none)"}\n')
        return 0

    def install(self, args):
        files = [i for i, a in enumerate(args, 1) if a != '--grant']
        if len(files) != 1:
            raise Fail('usage: install APK [--grant]')
        payload = self.channel.upload(files[0], '.apk')
        package = apk_package(payload)
        if not PKG.fullmatch(package):
            raise Fail(f'bad package name {package!r}')
        if package not in self.apps() and self.installed_for(package, self.user):
            raise Fail(f'{package} is already installed in Android user {self.user} outside this domain '
                       f'(admin on the main machine: domain device adopt {self.dom.name} {self.host.name} {package})')
        for other in self.other_users():
            if self.installed_for(package, other):
                raise Fail(f'{package} is installed in another Android user ({other}); '
                           'one APK is shared by all users, so it is refused')
        self.ensure_user()
        flags = ['-r', '-t'] + (['-g'] if '--grant' in args else [])
        result = self.adb.adb('install', '--user', str(self.user), *flags, payload, check=False, timeout=900)
        self.channel.out(result.stdout)
        self.channel.err(result.stderr)
        if result.returncode == 0:
            self.change_apps(add=[package])
        return result.returncode

    def uninstall(self, args):
        package = self.registered(args[0] if args else '')
        rc = self.run('pm', 'uninstall', '--user', str(self.user), package)
        if rc == 0 or not self.installed_for(package, self.user):
            self.change_apps(remove=[package])
        return rc

    def start(self, args):
        package = self.registered(args[0] if args else '')
        self.ensure_user()
        activity = args[1] if len(args) > 1 else None
        if not activity:
            found = self.adb.shell('cmd', 'package', 'resolve-activity', '--brief', '--user', str(self.user),
                                   '-c', 'android.intent.category.LAUNCHER', package).stdout.split()
            if not found or '/' not in found[-1]:
                raise Fail(f'{package} has no launcher activity; pass one')
            activity = found[-1].split('/', 1)[1]
        if not ACTIVITY.fullmatch(activity):
            raise Fail(f'bad activity {activity!r}')
        # No -W: it waits forever for an activity in a background (not displayed) Android user.
        return self.run('am', 'start', '--user', str(self.user), '-n', f'{package}/{activity}', timeout=60)

    def stop(self, args):
        return self.run('am', 'force-stop', '--user', str(self.user), self.registered(args[0] if args else ''))

    def clear(self, args):
        return self.run('pm', 'clear', '--user', str(self.user), self.registered(args[0] if args else ''))

    def app_uid(self, package):
        out = self.adb.shell('pm', 'list', 'packages', '-U', '--user', str(self.user), package).stdout
        m = re.search(rf'package:{re.escape(package)} uid:(\d+)', out)
        if not m:
            raise Fail(f'{package} is not installed in Android user {self.user}')
        return self.user * 100000 + int(m[1]) % 100000

    def logcat(self, args):
        package = self.registered(args[0] if args else '')
        uid = str(self.app_uid(package))
        lines = args[args.index('-n') + 1] if '-n' in args and args.index('-n') + 1 < len(args) else '200'
        if not lines.isdigit():
            raise Fail('-n needs a number')
        if '-f' in args:
            serial = self.host.conf.get('serial')
            proc = subprocess.Popen(['adb', *(['-s', serial] if serial else []), 'shell', '-T',
                                     f'logcat --uid={uid} -T {lines}'],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            try:
                for chunk in iter(lambda: proc.stdout.read1(65536), b''):
                    self.channel.out(chunk)
            finally:
                proc.kill()
            return 0
        return self.run('logcat', '-d', f'--uid={uid}', '-t', lines)

    def instrument(self, args):
        if not args:
            raise Fail('usage: instrument PACKAGE/RUNNER [-e KEY VALUE]...')
        target, rest = args[0], args[1:]
        package, _, runner = target.partition('/')
        self.registered(package)
        if not ACTIVITY.fullmatch(runner or ''):
            raise Fail('instrument needs PACKAGE/RUNNER')
        argv = ['am', 'instrument', '--user', str(self.user), '-w', '-r']
        while rest:
            if rest[0] != '-e' or len(rest) < 3:
                raise Fail('usage: instrument PACKAGE/RUNNER [-e KEY VALUE]...')
            key, value, rest = rest[1], rest[2], rest[3:]
            if not EXTRA_KEY.fullmatch(key) or '\n' in value:
                raise Fail(f'bad extra {key!r}')
            argv += ['-e', key, value]
        self.ensure_user()
        return self.run(*argv, target, timeout=3600)

    def screenshot(self, args):
        self.foreground()
        data = self.adb.adb('exec-out', 'screencap', '-p', check=False, text=False).stdout
        self.channel.out(data)
        return 0 if data.startswith(b'\x89PNG') else 1

    def input(self, args):
        self.foreground()
        kinds = {'tap': r'\d+ \d+', 'swipe': r'\d+ \d+ \d+ \d+( \d+)?',
                 'keyevent': r'[A-Z0-9_]+( [A-Z0-9_]+)*', 'text': r'[^\n]*'}
        if not args or args[0] not in kinds or not re.fullmatch(kinds[args[0]], ' '.join(args[1:])):
            raise Fail('input: tap X Y | swipe X1 Y1 X2 Y2 [MS] | keyevent KEY... | text STRING')
        return self.run('input', *args)

    def ui(self, args):
        self.foreground()
        name = f'/data/local/tmp/domain-ui-{secrets.token_hex(4)}.xml'
        return self.run('sh', '-c', f'uiautomator dump {name} >/dev/null && cat {name}; rm -f {name}')

    # ---- permissions and special access of the domain's apps

    def package_dump(self, package):
        """Requested permissions, and per permission its grant in this Android user."""
        out = self.adb.shell('dumpsys', 'package', package).stdout
        requested, granted, section, user = [], {}, None, None
        for line in out.splitlines():
            text = line.strip()
            m = re.match(r'User (\d+):', text)
            if m:
                user = int(m[1])
            elif text in ('requested permissions:', 'install permissions:', 'runtime permissions:'):
                section = text.split()[0]
            elif section and PERMISSION.fullmatch(text.split(':')[0].split(',')[0]):
                name = text.split(':')[0].split(',')[0]
                if section == 'requested':
                    requested.append(name)
                elif section == 'install' or user == self.user:
                    granted[name] = (section, 'granted=true' in text)
            elif text.endswith(':') or not text:
                section = None
        return requested, granted

    def listeners(self, package):
        out = self.adb.shell('cmd', 'package', 'query-services', '--user', str(self.user), '--brief',
                             '-a', 'android.service.notification.NotificationListenerService').stdout
        return [w for w in out.split() if w.startswith(f'{package}/')]

    def access_state(self, package, name):
        if name == 'notification-listener':
            enabled = self.adb.shell('settings', 'get', '--user', str(self.user), 'secure',
                                     'enabled_notification_listeners').stdout
            return any(c.startswith(f'{package}/') for c in enabled.strip().split(':'))
        if name == 'dnd-access':
            uid = self.app_uid(package)
            out = self.adb.shell('dumpsys', 'notification').stdout
            providers = out.split('Condition providers:', 1)[-1]
            m = re.search(rf'Approved uids for user {self.user}: \[([^\]]*)\]', providers)
            return bool(m) and str(uid) in re.findall(r'\d+', m[1])
        if name == 'battery-unrestricted':
            out = self.adb.shell('dumpsys', 'deviceidle', 'whitelist').stdout
            return any(line.split(',')[1:2] == [package] for line in out.splitlines())
        # The uid's mode wins over the package's unless it is "default".
        out = self.adb.shell('appops', 'get', '--user', str(self.user), package, APPOPS[name]).stdout
        uid = re.search(rf'Uid mode: {APPOPS[name]}: (\w+)', out)
        pkg = re.search(rf'^{APPOPS[name]}: (\w+)', out, re.M)
        if uid and uid[1] != 'default':
            return uid[1]
        return pkg[1] if pkg else 'default'

    def permissions(self, args):
        if len(args) != 1:
            raise Fail('usage: permissions PACKAGE')
        package = self.registered(args[0])
        requested, granted = self.package_dump(package)
        lines = []
        for name in requested:
            short = name.removeprefix('android.permission.')
            kind, ok = granted.get(name, (None, False))
            if short in APPOPS:
                lines.append(f'{short}: special access, app-op {self.access_state(package, short)}')
            elif short in ACCESS_ALIASES:
                access = ACCESS_ALIASES[short]
                lines.append(f'{short}: {access} {"on" if self.access_state(package, access) else "off"}')
            elif kind == 'runtime':
                lines.append(f'{short}: runtime, {"granted" if ok else "not granted"}')
            elif kind == 'install':
                lines.append(f'{short}: install-time, {"granted" if ok else "not granted"}')
            else:
                lines.append(f'{short}: not grantable here')
        if self.listeners(package):
            lines.append(f'notification-listener: '
                         f'{"on" if self.access_state(package, "notification-listener") else "off"}')
        self.channel.out(f'{package} in Android user {self.user}:\n' +
                         ''.join(f'  {line}\n' for line in lines))
        return 0

    def grant(self, args):
        return self.change_permissions(args, True)

    def revoke(self, args):
        return self.change_permissions(args, False)

    def change_permissions(self, args, on):
        verb = 'grant' if on else 'revoke'
        if len(args) < 2:
            raise Fail(f'usage: {verb} PACKAGE PERMISSION...')
        package = self.registered(args[0])
        requested, granted = self.package_dump(package)
        steps = []
        for raw in args[1:]:
            short = raw.removeprefix('android.permission.')
            access = ACCESS_ALIASES.get(short, short)
            name = raw if '.' in raw else f'android.permission.{raw}'
            if access == 'notification-listener':
                components = self.listeners(package)
                if not components:
                    raise Fail(f'{package} has no notification listener service')
                steps += [('cmd', 'notification', 'allow_listener' if on else 'disallow_listener', c, str(self.user))
                          for c in components]
            elif access == 'dnd-access':
                steps.append(('cmd', 'notification', 'allow_dnd' if on else 'disallow_dnd', package, str(self.user)))
            elif access == 'battery-unrestricted':
                steps.append(('dumpsys', 'deviceidle', 'whitelist', f'{"+" if on else "-"}{package}'))
            elif short in APPOPS:
                if name not in requested:
                    raise Fail(f'{package} does not request {name}')
                for uid in (['--uid'], []):     # both modes: the uid's one wins when set
                    steps.append(('appops', 'set', '--user', str(self.user), *uid, package, APPOPS[short],
                                  'allow' if on else 'deny'))
            elif not PERMISSION.fullmatch(name):
                raise Fail(f'bad permission {raw!r}')
            elif name not in requested:
                raise Fail(f'{package} does not request {name}')
            elif granted.get(name, (None,))[0] == 'runtime':
                steps.append(('pm', verb, '--user', str(self.user), package, name))
            else:
                raise Fail(f'{name} is not a runtime permission or special access; '
                           'install-time permissions are granted when the app is installed')
        self.ensure_user()
        return max(self.run(*step, timeout=60) for step in steps)

    # ---- phone settings

    def setting(self, args):
        self.ensure_user()          # per-user settings of a stopped user cannot be read
        if args == ['list'] or not args:
            for name, spec in SETTINGS.items():
                scope = 'this Android user' if spec.get('per_user') else 'whole phone'
                self.channel.out(f'{name:34} {self.setting_get(name):>8}   {spec["help"]} ({scope})\n')
            return 0
        if args[0] == 'get' and len(args) == 2:
            self.channel.out(self.setting_get(self.setting_name(args[1])) + '\n')
            return 0
        if args[0] == 'set' and len(args) == 3:
            name, value = self.setting_name(args[1]), args[2]
            spec = SETTINGS[name]
            allowed = spec['values']
            if callable(allowed):
                allowed = allowed(self)
            if not re.fullmatch(allowed, value):
                raise Fail(f'{name}: {value!r} is not one of: {spec["help"]}')
            old = self.setting_get(name)
            rc = self.run(*spec['set'](self, value), timeout=60)
            self.channel.err(f'{name}: {old} -> {self.setting_get(name)}\n')
            return rc
        raise Fail('usage: setting [list] | get NAME | set NAME VALUE')

    def setting_name(self, name):
        if name not in SETTINGS:
            raise Fail(f'unknown setting {name!r} (device setting list)')
        return name

    def setting_get(self, name):
        return SETTINGS[name]['get'](self)

    def settings_value(self, namespace, key, per_user):
        user = ['--user', str(self.user)] if per_user else []
        value = self.adb.shell('settings', 'get', *user, namespace, key).stdout.strip()
        return value if value not in ('', 'null') else 'default'


PERMISSION = re.compile(r'[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)*\.[A-Z][A-Z0-9_]*|[A-Z][A-Z0-9_]*')

# Special access stored as app-ops: permission (as the app requests it) -> app-op.
APPOPS = {
    'SCHEDULE_EXACT_ALARM': 'SCHEDULE_EXACT_ALARM',
    'USE_FULL_SCREEN_INTENT': 'USE_FULL_SCREEN_INTENT',
    'SYSTEM_ALERT_WINDOW': 'SYSTEM_ALERT_WINDOW',
    'WRITE_SETTINGS': 'WRITE_SETTINGS',
    'MANAGE_EXTERNAL_STORAGE': 'MANAGE_EXTERNAL_STORAGE',
    'REQUEST_INSTALL_PACKAGES': 'REQUEST_INSTALL_PACKAGES',
    'PACKAGE_USAGE_STATS': 'GET_USAGE_STATS',
    'TURN_SCREEN_ON': 'TURN_SCREEN_ON',
}
# Special access with its own switch; the permission an app requests for it is an alias.
ACCESS_ALIASES = {
    'BIND_NOTIFICATION_LISTENER_SERVICE': 'notification-listener',
    'ACCESS_NOTIFICATION_POLICY': 'dnd-access',
    'REQUEST_IGNORE_BATTERY_OPTIMIZATIONS': 'battery-unrestricted',
}


def _system(key, values, help, per_user=True, namespace='system'):
    return {'per_user': per_user, 'values': values, 'help': help,
            'get': lambda s: s.settings_value(namespace, key, per_user),
            'set': lambda s, v: ('settings', 'put', *(['--user', str(s.user)] if per_user else []),
                                 namespace, key, v)}


STREAMS = {'ring': 2, 'music': 3, 'alarm': 4, 'notification': 5}
RINGER = {'0': 'silent', '1': 'vibrate', '2': 'normal'}
ZEN = {'0': 'off', '1': 'priority', '2': 'none', '3': 'alarms'}


def _volume(stream):
    def get(s):
        out = s.adb.shell('cmd', 'audio', 'get-stream-volume', str(STREAMS[stream])).stdout
        return out.split('->')[-1].strip() or '?'

    def bound(s, which):
        out = s.adb.shell('cmd', 'audio', f'get-{which}-volume', str(STREAMS[stream])).stdout
        found = re.findall(r'\d+', out.split('->')[-1]) if '->' in out else []
        if not found:
            raise Fail(f'could not read the {which}imum {stream} volume')
        return int(found[0])

    def values(s):
        return '|'.join(str(i) for i in range(bound(s, 'min'), bound(s, 'max') + 1))
    return {'values': values, 'help': f'{stream} volume, from its minimum to its maximum', 'get': get,
            'set': lambda s, v: ('cmd', 'audio', 'set-volume', str(STREAMS[stream]), v)}


# What sessions may change on the phone, with the values they may set. Settings of the whole
# phone also change it for other domains and the phone's owner.
SETTINGS = {
    'vibration': _system('vibrate_on', '[01]', '1 on, 0 off: all vibration and haptics'),
    'vibrate-when-ringing': _system('vibrate_when_ringing', '[01]', '1 on, 0 off'),
    'haptic-feedback': _system('haptic_feedback_enabled', '[01]', '1 on, 0 off: touch feedback'),
    **{f'{kind}-vibration-intensity': _system(f'{kind}_vibration_intensity', '[0-3]',
                                              '0 off, 1 low, 2 medium, 3 high')
       for kind in ('ring', 'notification', 'alarm', 'media')},
    'haptic-feedback-intensity': _system('haptic_feedback_intensity', '[0-3]', '0 off, 1 low, 2 medium, 3 high'),
    'screen-off-timeout': _system('screen_off_timeout', r'[1-9]\d{3,7}', 'milliseconds (1000-99999999)'),
    'stay-awake': _system('stay_on_while_plugged_in', '[0-7]',
                          'stay on while charging: 0 never, sum of 1 AC, 2 USB, 4 wireless',
                          per_user=False, namespace='global'),
    'ringer-mode': {'values': 'normal|vibrate|silent', 'help': 'normal, vibrate or silent',
                    'get': lambda s: RINGER.get(s.settings_value('global', 'mode_ringer', False), 'default'),
                    'set': lambda s, v: ('cmd', 'audio', 'set-ringer-mode', v.upper())},
    'do-not-disturb': {'values': 'off|priority|alarms|none', 'help': 'off, priority, alarms or none',
                       'get': lambda s: ZEN.get(s.settings_value('global', 'zen_mode', False), 'default'),
                       'set': lambda s, v: ('cmd', 'notification', 'set_dnd', v)},
    **{f'{stream}-volume': _volume(stream) for stream in STREAMS},
}


COMMANDS = ('info', 'install', 'uninstall', 'start', 'stop', 'clear', 'logcat', 'instrument',
            'screenshot', 'input', 'ui', 'permissions', 'grant', 'revoke', 'setting')


class AndroidDevice(DeviceKind):
    usage = USAGE
    admin_actions = ('adopt',)     # `domain device adopt DOMAIN/DEVICE PACKAGE` on this machine

    def validate_allocation(self, dom, host, alloc):
        unknown = set(alloc) - {'android_user'}
        if unknown:
            raise Fail(f'{dom.name}: [devices.{host.name}]: unknown keys {", ".join(sorted(unknown))}')
        user = alloc.get('android_user')
        if not isinstance(user, int) or isinstance(user, bool) or user < 0:
            raise Fail(f'{dom.name}: [devices.{host.name}] android_user must be an Android user id (0 = primary)')
        return {'android_user': user}

    def clash(self, mine, theirs):
        same = mine['android_user'] == theirs.get('android_user')
        return f'android_user {mine["android_user"]}' if same else None

    def handle(self, host, dom, alloc, argv, channel):
        command, args = argv[0], argv[1:]
        if command not in COMMANDS:
            raise Fail(f'unknown command {command!r} (device help)')
        return getattr(Session(host, dom, alloc, channel), command)(args)

    def idle(self, host, dom, alloc):
        user = alloc['android_user']
        if user != 0:
            _transport(host).shell('am', 'stop-user', str(user))
            log(f'device broker: stopped idle Android user {user} ({dom.name})')

    def info(self, host, dom, alloc):
        apps = sorted(dom.state(apps_state(dom, host.name)).get('packages', []))
        return [f'Android user {alloc["android_user"]}, apps: {", ".join(apps) or "none"}']

    def adopt(self, host, dom, package):
        """Admin on this machine: register an app already installed in the domain's user."""
        if not PKG.fullmatch(package or ''):
            raise Fail(f'bad package name {package!r}')
        dom.update_state(apps_state(dom, host.name),
                         lambda s: s.__setitem__('packages', sorted(set(s.get('packages', [])) | {package})))


Android.devices = AndroidDevice()

