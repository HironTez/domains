#!/usr/bin/env python3
"""dsvc DOMAIN VERB [ARGS]: one domain's services on an ssh host (rootless Podman).

Installed by `domain` into ~/.local/share/domains/dsvc.py of the domain's account on the host and
run over ssh as that account; one account serves one domain. Self-contained (Python 3.8+, no
dependencies), since it runs on machines `domain` doesn't otherwise manage.

    init LOW HIGH           bind this account to DOMAIN with its port range (refuses another domain)
    put SVC                 read a service spec (JSON) from stdin
    start SVC | ensure SVC  (re)create the container / only if its spec changed or it isn't running
    stop SVC | rm SVC       stop / remove (rm also drops the spec; data volumes stay)
    purge SVC               remove container, spec, secrets and data volumes
    list                    JSON: the declared services and their state
    logs SVC [N]            last N log lines (default 100)
    build SVC TAG           build localhost/svc-SVC:TAG from a context tar on stdin
    image-exists SVC TAG
    seed SVC VOLUME         unpack a tar from stdin into the service's volume
    secret-set SVC NAME     one line from stdin; secret-unset SVC NAME; secret-names SVC
    backup SVC              the spec's backup.command in the container; the backup goes to stdout
    uplinks [PORT...]       nothing to do: the ssh link puts them on this host's 127.0.0.1
    boot                    start every declared service that isn't running
    hash                    sha256 of this file (the installer compares it)

Every service publishes its ports on this host's 127.0.0.1 and reaches the domain's other ports
(its other services, the uplinks from the main machine) on its own localhost through pasta.
Other accounts on this host can connect to those loopback ports too: put mutually untrusted
domains on different hosts (docs/hosts.md).
"""
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tarfile

HOME = os.path.expanduser('~')
BASE = os.path.join(HOME, '.local', 'share', 'domains')
NAME = re.compile(r'[a-z0-9][a-z0-9._-]{0,62}$')
VAR = re.compile(r'[A-Za-z_][A-Za-z0-9_]*$')
TAG = re.compile(r'[0-9a-f]{1,64}$')
MEMORY = re.compile(r'[0-9]+[kmgKMG]?$')
VOLUME_PATH = re.compile(r'/[A-Za-z0-9._/-]*$')
USER = re.compile(r'[0-9]{1,10}(:[0-9]{1,10})?$')
ARGS = re.compile(r'--(health-cmd|health-interval|health-retries|health-timeout|health-start-period|'
                  r'workdir|entrypoint|stop-timeout|shm-size|read-only|init|tmpfs)(=[^\n]*)?$')
IMAGE_PREFIX = 'localhost/svc-'


def fail(message, code=1):
    sys.stderr.write('dsvc: %s\n' % message)
    sys.exit(code)


def podman(*args, check=False, capture=True, stdin=None):
    try:
        return subprocess.run(['podman', *args], check=check, stdin=stdin, universal_newlines=True,
                              stdout=subprocess.PIPE if capture else None,
                              stderr=subprocess.PIPE if capture else None)
    except FileNotFoundError:
        fail('podman is not installed on this host')


def write(path, text, mode=0o600):
    tmp = path + '.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, 'w') as stream:
        stream.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


class Domain:
    def __init__(self, name):
        if not NAME.match(name or ''):
            fail('bad domain name', 2)
        self.name = name
        self.root = os.path.join(BASE, name)
        self.etc = os.path.join(self.root, 'etc')
        self.services = os.path.join(self.root, 'services')
        self.secrets = os.path.join(self.root, 'secrets')
        self.volumes = os.path.join(self.root, 'volumes')
        self.run = os.path.join(self.root, 'run')

    def bound(self):
        owner = os.path.join(BASE, 'domain')
        if not os.path.isfile(owner):
            fail('this account is not set up for a domain (run: domain host prepare)', 2)
        with open(owner) as stream:
            if stream.read().strip() != self.name:
                fail('this account belongs to another domain', 2)
        for path in (self.services, self.secrets, self.volumes, self.run):
            os.makedirs(path, mode=0o700, exist_ok=True)
        return self

    def ports(self):
        try:
            with open(os.path.join(self.etc, 'ports')) as stream:
                low, high = (int(p) for p in stream.read().split())
            return low, high
        except (OSError, ValueError):
            fail('no port range for %s' % self.name)

    def spec_path(self, svc):
        return os.path.join(self.services, svc + '.json')

    def spec(self, svc):
        try:
            with open(self.spec_path(svc)) as stream:
                return json.load(stream)
        except FileNotFoundError:
            fail('no spec for %s' % svc)

    def specs(self):
        return sorted(f[:-5] for f in os.listdir(self.services) if f.endswith('.json'))

    def changed_flag(self, svc):
        return os.path.join(self.run, svc + '.changed')


def svc_name(value):
    if not NAME.match(value or ''):
        fail('bad name %r' % value, 2)
    return value


def validate(dom, spec):
    """Defense in depth: `domain` validates specs too, but only what passes here reaches podman."""
    low, high = dom.ports()
    if not isinstance(spec.get('image'), str) or not spec['image'] or spec['image'].startswith('-'):
        fail('invalid spec: image')
    for port in spec.get('ports', []):
        hp, cp = port.get('host'), port.get('container')
        if not isinstance(hp, int) or not low <= hp <= high:
            fail('port %r outside %d-%d' % (hp, low, high))
        if not isinstance(cp, int) or not 1 <= cp <= 65535:
            fail('bad container port %r' % cp)
    for port in spec.get('reach', []):      # the main machine checks whose ports these are
        if not isinstance(port, int) or not 1 <= port <= 65535:
            fail('bad reached port %r' % port)
    for key, value in spec.get('env', {}).items():
        if not VAR.match(key) or '\n' in str(value):
            fail('bad env entry %r' % key)
    for key in spec.get('secrets', []):
        if not isinstance(key, str) or not VAR.match(key):
            fail('bad secret name %r' % key)
    for path, name in spec.get('volumes', {}).items():
        if not VOLUME_PATH.match(path) or '..' in path.split('/') or not isinstance(name, str) or not NAME.match(name):
            fail('bad volume %r' % path)
    if not MEMORY.match(str(spec.get('memory', '512m'))):
        fail('bad memory')
    if 'user' in spec and not USER.match(str(spec['user'])):
        fail('bad user')
    for arg in spec.get('args', []):
        if not isinstance(arg, str) or not ARGS.match(arg):
            fail('podman argument not allowed: %r' % arg)
    if not all(isinstance(a, str) for a in spec.get('command', [])):
        fail('command must be a list of strings')
    if not all(isinstance(a, str) for a in spec.get('backup', {}).get('command', [])):
        fail('backup.command must be a list of strings')


def state(svc):
    out = podman('inspect', '-f', '{{.State.Status}}\t{{.State.StartedAt}}', svc).stdout or ''
    line = out.strip().splitlines()[0] if out.strip() else ''
    if '\t' not in line:
        return 'absent', ''
    status, started = line.split('\t', 1)
    return status, started


def selinux():
    return os.path.exists('/sys/fs/selinux/enforce')


def volume_dir(dom, svc, name, user=None):
    path = os.path.join(dom.volumes, svc, name)
    if not os.path.isdir(path):
        os.makedirs(path, mode=0o700)
        if user:
            podman('unshare', 'chown', '-R', user, path)
    return path


def secrets_file(dom, svc):
    return os.path.join(dom.secrets, svc + '.env')


def read_env(path):
    if not os.path.isfile(path):
        return []
    with open(path) as stream:
        return [line.rstrip('\n') for line in stream if '=' in line]


def start(dom, svc):
    spec = dom.spec(svc)
    validate(dom, spec)
    sec = secrets_file(dom, svc)
    lines = read_env(sec)
    have = {line.split('=', 1)[0] for line in lines}
    added = ['%s=%s' % (k, secrets.token_hex(32)) for k in spec.get('secrets', []) if k not in have]
    if added:
        lines += added
        write(sec, ''.join(line + '\n' for line in lines))
    envf = os.path.join(dom.run, svc + '.env')
    plain = ['%s=%s' % (k, v) for k, v in sorted(spec.get('env', {}).items())]
    write(envf, ''.join(line + '\n' for line in plain + lines))
    published = {p['container'] for p in spec.get('ports', [])}
    reach = sorted(set(spec.get('reach', [])) - published)
    network = 'pasta:' + ','.join('-T,%d' % p for p in reach) if reach else 'pasta'
    args = ['run', '-d', '--replace', '--name', svc, '--restart', 'always',
            '--label', 'domain.service=1', '--label', 'domain.domain=' + dom.name,
            '--network', network, '--security-opt', 'no-new-privileges',
            '--log-opt', 'max-size=10m', '--memory', str(spec.get('memory', '512m')),
            '--env-file', envf]
    for port in spec.get('ports', []):
        args += ['-p', '127.0.0.1:%d:%d' % (port['host'], port['container'])]
    if 'user' in spec:
        args += ['--user', str(spec['user'])]
    label = ':Z' if selinux() else ''
    for path, name in sorted(spec.get('volumes', {}).items()):
        args += ['-v', '%s:%s%s' % (volume_dir(dom, svc, name, spec.get('user')), path, label)]
    args += list(spec.get('args', []))
    args.append(spec['image'])
    args += list(spec.get('command', []))
    try:
        result = podman(*args)
    finally:
        os.unlink(envf)
    if result.returncode:
        sys.stderr.write(result.stderr)
        sys.exit(result.returncode)
    try:
        os.unlink(dom.changed_flag(svc))
    except FileNotFoundError:
        pass


def put(dom, svc):
    try:
        spec = json.load(sys.stdin)
    except ValueError:
        fail('invalid spec (not JSON)')
    validate(dom, spec)
    text = json.dumps(spec, sort_keys=True, indent=1)
    path = dom.spec_path(svc)
    old = open(path).read() if os.path.isfile(path) else None
    if old != text:
        write(path, text)
        open(dom.changed_flag(svc), 'w').close()
        print('changed')


def ensure(dom, svc):
    status, _ = state(svc)
    if os.path.exists(dom.changed_flag(svc)) or status != 'running':
        start(dom, svc)
        print('started (%s)' % ('changed' if status == 'running' else 'was ' + status))


def build(dom, svc, tag):
    ctx = os.path.join(dom.run, 'build-' + svc)
    shutil.rmtree(ctx, ignore_errors=True)
    os.makedirs(ctx, mode=0o700)
    try:
        with tarfile.open(fileobj=sys.stdin.buffer, mode='r|*') as tar:
            for member in tar:
                if member.issym() or member.islnk() or member.isdev() or os.path.isabs(member.name) \
                        or '..' in member.name.split('/'):
                    fail('unsafe path in build context: %s' % member.name)
                tar.extract(member, ctx, set_attrs=False)
        if not os.path.isfile(os.path.join(ctx, 'Containerfile')):
            fail('context has no Containerfile')
        image = '%s%s:%s' % (IMAGE_PREFIX, svc, tag)
        result = podman('build', '--layers', '--label', 'domain.service=' + svc, '-t', image,
                        '-f', os.path.join(ctx, 'Containerfile'), ctx)
        sys.stdout.write('\n'.join((result.stdout + result.stderr).splitlines()[-20:]) + '\n')
        if podman('image', 'exists', image).returncode:
            fail('build of %s failed' % svc)
    finally:
        shutil.rmtree(ctx, ignore_errors=True)
    tags = podman('images', '--filter', 'reference=%s%s' % (IMAGE_PREFIX, svc), '--format', '{{.Tag}}').stdout
    for old in [t for t in tags.split() if t != tag][1:]:       # keep the new one and the previous
        podman('rmi', '%s%s:%s' % (IMAGE_PREFIX, svc, old))
    print('built ' + image)


def seed(dom, svc, volume):
    spec = dom.spec(svc) if os.path.isfile(dom.spec_path(svc)) else {}
    path = volume_dir(dom, svc, volume)
    with tarfile.open(fileobj=sys.stdin.buffer, mode='r|*') as tar:
        for member in tar:
            if member.isdev() or os.path.isabs(member.name) or '..' in member.name.split('/') \
                    or (member.issym() and (os.path.isabs(member.linkname) or '..' in member.linkname.split('/'))) \
                    or member.islnk():
                fail('unsafe path in seed: %s' % member.name)
            tar.extract(member, path, set_attrs=False)
    if spec.get('user'):
        podman('unshare', 'chown', '-R', str(spec['user']), path)
    print('seeded %s/%s' % (svc, volume))


def secret_set(dom, svc, key):
    value = sys.stdin.read()
    if value.endswith('\n'):
        value = value[:-1]
    if '\n' in value:
        fail('secret value must be one line')
    path = secrets_file(dom, svc)
    lines = [line for line in read_env(path) if line.split('=', 1)[0] != key]
    write(path, ''.join(line + '\n' for line in lines + ['%s=%s' % (key, value)]))
    open(dom.changed_flag(svc), 'w').close()
    print('secret %s set for %s (applied at its next start)' % (key, svc))


def secret_unset(dom, svc, key):
    path = secrets_file(dom, svc)
    lines = read_env(path)
    kept = [line for line in lines if line.split('=', 1)[0] != key]
    if len(kept) == len(lines):
        fail('secret %s is not set for %s' % (key, svc))
    write(path, ''.join(line + '\n' for line in kept))
    open(dom.changed_flag(svc), 'w').close()
    print('secret %s removed from %s (applied at its next start)' % (key, svc))


def listing(dom):
    found = []
    for svc in dom.specs():
        status, started = state(svc)
        spec = dom.spec(svc)
        found.append({'name': svc, 'state': status, 'since': started,
                      'ports': ['%d->%d' % (p['host'], p['container']) for p in spec.get('ports', [])]})
    print(json.dumps(found))


def main(argv):
    if len(argv) == 1 and argv[0] == 'hash':
        with open(os.path.abspath(__file__), 'rb') as stream:
            print(hashlib.sha256(stream.read()).hexdigest())
        return
    if len(argv) < 2:
        sys.stderr.write(__doc__)
        sys.exit(2)
    dom, verb, args = Domain(argv[0]), argv[1], argv[2:]

    def arg(i, check=svc_name):
        if len(args) <= i:
            fail('%s: missing argument' % verb, 2)
        return check(args[i])

    if verb == 'init':
        os.makedirs(dom.etc, mode=0o700, exist_ok=True)
        owner = os.path.join(BASE, 'domain')
        if os.path.isfile(owner) and open(owner).read().strip() != dom.name:
            fail('this account belongs to domain %s' % open(owner).read().strip())
        write(owner, dom.name + '\n', 0o644)
        low, high = int(arg(0, str)), int(arg(1, str))
        write(os.path.join(dom.etc, 'ports'), '%d %d\n' % (low, high), 0o644)
        dom.bound()
        subprocess.run(['systemctl', '--user', 'enable', '--now', 'podman-restart.service'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        linger = subprocess.run(['loginctl', 'show-user', os.environ.get('USER', ''), '-p', 'Linger'],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True)
        if linger.stdout.strip() != 'Linger=yes':
            print('warning: lingering is off for this account; services stop when it logs out and '
                  'do not start at boot (as root: loginctl enable-linger %s)' % os.environ.get('USER', ''))
        return
    dom.bound()
    if verb == 'put':
        put(dom, arg(0))
    elif verb == 'start':
        start(dom, arg(0))
    elif verb == 'ensure':
        ensure(dom, arg(0))
    elif verb == 'stop':
        podman('stop', '-t', '20', arg(0))
    elif verb in ('rm', 'purge'):
        svc = arg(0)
        podman('rm', '-f', '-t', '20', '--ignore', svc)
        for path in (dom.spec_path(svc), dom.changed_flag(svc)):
            if os.path.exists(path):
                os.unlink(path)
        if verb == 'purge':
            if os.path.exists(secrets_file(dom, svc)):
                os.unlink(secrets_file(dom, svc))
            target = os.path.join(dom.volumes, svc)
            if os.path.isdir(target):
                podman('unshare', 'rm', '-rf', target)
    elif verb == 'list':
        listing(dom)
    elif verb == 'logs':
        lines = arg(1, str) if len(args) > 1 else '100'
        if not lines.isdigit():
            fail('bad line count', 2)
        podman('logs', '--tail', lines, arg(0), capture=False)
    elif verb == 'build':
        build(dom, arg(0), arg(1, lambda t: t if TAG.match(t) else fail('bad image tag', 2)))
    elif verb == 'image-exists':
        tag = arg(1, lambda t: t if TAG.match(t) else fail('bad image tag', 2))
        sys.exit(podman('image', 'exists', '%s%s:%s' % (IMAGE_PREFIX, arg(0), tag)).returncode)
    elif verb == 'seed':
        seed(dom, arg(0), arg(1))
    elif verb == 'secret-set':
        secret_set(dom, arg(0), arg(1, lambda k: k if VAR.match(k) else fail('bad variable name', 2)))
    elif verb == 'secret-unset':
        secret_unset(dom, arg(0), arg(1, lambda k: k if VAR.match(k) else fail('bad variable name', 2)))
    elif verb == 'secret-names':
        for line in read_env(secrets_file(dom, arg(0))):
            print(line.split('=', 1)[0])
    elif verb == 'backup':
        svc = arg(0)
        command = dom.spec(svc).get('backup', {}).get('command', [])
        if not command:
            fail('%s declares no backup' % svc)
        os.execvp('podman', ['podman', 'exec', svc, *command])
    elif verb == 'uplinks':
        for port in args:
            if not port.isdigit():
                fail('bad port %r' % port, 2)
    elif verb == 'boot':
        for svc in dom.specs():
            if state(svc)[0] != 'running':
                start(dom, svc)
    else:
        sys.stderr.write(__doc__)
        sys.exit(2)


if __name__ == '__main__':
    main(sys.argv[1:])
