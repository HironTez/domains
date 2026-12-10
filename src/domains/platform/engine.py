"""The container engine. Podman (rootless) is the one implementation.

Everything engine-specific that the rest of the tool relies on is collected here, so a second
engine is one class: the session options (nested containers), the network option that reaches
chosen ports of the host's loopback, image mounts and `unshare`.
"""
import contextlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from .. import config
from ..util import NO_SYS_ADMIN, Fail, log, run

MIN_PODMAN = (5, 0)

# Podman follows a symbolic link in the source of a bind mount, and sessions write directories
# that are mount sources (an admin session can put a link where /d/projects/<p> was). Every
# container this tool starts runs mount_check.py first (an OCI hook, before anything of the image
# runs): each bind mount from under the domains root must be what its source names, reached
# without following a link. A check here, before Podman runs, would leave a moment for the swap.
SYSTEM_HOOKS = ('/usr/share/containers/oci/hooks.d', '/etc/containers/oci/hooks.d')
HOOK = config.FILES / 'platform' / 'mount_check.py'     # a real file, also from a zipapp


def state_home():
    return Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local' / 'state') / 'domains'


def mount_log():
    return state_home() / 'mount-check.log'


def hooks_dir():
    """The directory of this tool's OCI hook (written when it differs: the package may have
    moved, or the interpreter changed)."""
    path = state_home() / 'hooks'
    text = json.dumps({'version': '1.0.0',
                       'hook': {'path': sys.executable,
                                'args': [sys.executable, '-I', str(HOOK), str(mount_log())]},
                       'when': {'annotations': {r'^domain\.root$': '.+'}},
                       'stages': ['createContainer']}, indent=1) + '\n'
    hook = path / 'domain-mount-check.json'
    try:
        current = hook.read_text(encoding='utf-8')
    except OSError:
        current = None
    if current != text:
        path.mkdir(parents=True, exist_ok=True)
        tmp = hook.with_name(f'.{hook.name}.{os.getpid()}.tmp')
        try:
            tmp.write_text(text, encoding='utf-8')
            os.replace(tmp, hook)
        finally:
            tmp.unlink(missing_ok=True)
    return path


def _command_at(args):
    """Index of the podman command in ARGS (after global options such as --events-backend file)."""
    i = 0
    while i < len(args) and args[i].startswith('-'):
        i += 1 if '=' in args[i] else 2
    return i if i < len(args) else None


@contextlib.contextmanager
def refusals(argv):
    """Say why mount_check refused a start of ARGV, if it did (crun only says a hook failed)."""
    def seen():
        try:
            st = mount_log().stat()
            return st.st_ino, st.st_size, st.st_mtime_ns
        except OSError:
            return None
    hooked = '--hooks-dir' in argv
    before = seen() if hooked else None
    try:
        yield
    finally:
        if hooked and seen() not in (before, None):
            try:
                log(mount_log().read_text(encoding='utf-8', errors='replace').splitlines()[-1])
            except (OSError, IndexError):
                pass


class Podman:
    name = 'podman'

    def __init__(self, path):
        self.path = path

    def __call__(self, *args, check=True, capture=True, **kwargs):
        argv = self.argv(*args)
        with refusals(argv):
            result = run(argv, check=False, text=True, capture_output=capture, **kwargs)
        if check and result.returncode:
            raise Fail(f'podman {args[0]} failed: {(result.stderr or "").strip()[-2000:]}')
        return result

    def argv(self, *args):
        """The command line of podman ARGS: one that runs or creates a container gets
        mount_check.py as an OCI hook, and the domain.root annotation it checks against."""
        i = _command_at(args)
        if i is None or args[i] not in ('run', 'create'):
            return [self.path, *args]
        hooks = []
        for d in (*(x for x in SYSTEM_HOOKS if os.path.isdir(x)), hooks_dir()):   # --hooks-dir replaces them
            hooks += ['--hooks-dir', str(d)]
        root = os.path.abspath(config.get().root)
        return [self.path, *hooks, *args[:i + 1], '--annotation', f'domain.root={root}', *args[i + 1:]]

    def image_exists(self, ref):
        return self('image', 'exists', ref, check=False).returncode == 0

    def image_label(self, ref, label):
        return self('image', 'inspect', ref, '--format', f'{{{{index .Labels "{label}"}}}}',
                    check=False).stdout.strip()

    def image_id(self, ref):
        return self('image', 'inspect', '-f', '{{.Id}}', ref, check=False).stdout.strip()

    def unshare(self, *argv):
        return self('unshare', *argv)

    def remove(self, name):
        self('rm', '-f', '-t', '3', '--ignore', name, check=False)

    def containers(self, *filters, all=False, check=False):
        """[(name, {label: value})] of containers matching label filters. CHECK: fail if the
        engine does (else nothing is listed then)."""
        args = ['ps', '--format', '{{.Names}}\t{{json .Labels}}']
        if all:
            args.insert(1, '-a')
        for f in filters:
            args += ['--filter', f'label={f}']
        found = []
        import json
        try:
            listed = self(*args, check=check, timeout=30)
        except subprocess.TimeoutExpired:
            if check:
                raise Fail('podman ps did not answer within 30 s') from None
            return []
        for line in listed.stdout.splitlines():
            name, _, labels = line.partition('\t')
            try:
                found.append((name, json.loads(labels) or {}))
            except ValueError:
                found.append((name, {}))
        return found

    def container_traits(self, names, check=False):
        """{name: what tells an older version's container} of the containers NAMES: its effective
        capabilities, and DECL_UNCOVERED if it has /d/decl read-write with nothing mounted over
        /d/decl/.git ('?': not readable). One gone since is left out. CHECK: fail if the engine
        does (else one it can't tell about is left out)."""
        import json
        found = {}

        def traits(caps, mounts):
            out = set(json.loads(caps) or ())
            if mounts:
                rw = {m.get('Destination'): m.get('RW') for m in json.loads(mounts) or ()}
                if rw.get('/d/decl') is True and '/d/decl/.git' not in rw:
                    out.add('DECL_UNCOVERED')
            return out

        def inspect(batch):
            try:
                result = self('container', 'inspect', '--format',
                              '{{.Name}}\t{{json .EffectiveCaps}}\t{{json .Mounts}}', *batch, check=False, timeout=30)
            except subprocess.TimeoutExpired:
                result = subprocess.CompletedProcess([], 1, '', 'podman inspect did not answer within 30 s')
            for line in result.stdout.splitlines():
                name, _, rest = line.partition('\t')
                caps, _, mounts = rest.partition('\t')
                try:
                    found[name.lstrip('/')] = traits(caps, mounts)
                except (ValueError, TypeError, AttributeError):
                    found[name.lstrip('/')] = {'?'}
            return result

        def exists(name):
            try:
                return self('container', 'exists', name, check=False, timeout=30).returncode
            except subprocess.TimeoutExpired:
                return -1

        names = list(names)
        if names and inspect(names).returncode:
            for name in names:      # one gone since makes the whole call fail
                if name in found:
                    continue
                result = inspect([name])
                if result.returncode and check and exists(name) != 1:
                    raise Fail(f'podman container inspect failed: {(result.stderr or "").strip()[-2000:]}')
        return found

    @staticmethod
    def session_options(nested):
        """Options for a session container. Nested containers need /dev/fuse and no SELinux label
        (label=nested blocks inner /proc mounts). No --privileged. NET_ADMIN: the session's own
        firewall rules (localhost and the reached ports). No CAP_SYS_ADMIN: with it, a session
        could remount the read-only mounts Podman made; session-init runs a nested session one
        level down, in namespaces of its own, where it has that capability but its mounts are
        locked. /dev/net/tun lets pasta connect that level's network."""
        opts = ['--security-opt', 'label=disable', '--cap-add', 'NET_ADMIN', *NO_SYS_ADMIN]
        if nested:
            opts += ['--security-opt', 'systempaths=unconfined', '--device', '/dev/fuse',
                     *(Podman.session_seccomp() or [])]
            if os.path.exists('/dev/net/tun'):      # without it, the session shares the container's network
                opts += ['--device', '/dev/net/tun']
        return opts

    SECCOMP_DEFAULTS = ('/etc/containers/seccomp.json', '/usr/share/containers/seccomp.json')

    @staticmethod
    def session_seccomp():
        """Podman's default seccomp profile as it applies to a container with CAP_SYS_ADMIN. The
        default profile also blocks the syscalls that capability governs (setns, sethostname...),
        which nested Podman needs one level down, where the session has it. The kernel still checks
        the capability, so this allows what such a container could call anyway. None if that
        fails: the session then runs without nested containers (sessions.py)."""
        import json
        source = next((Path(p) for p in Podman.SECCOMP_DEFAULTS if Path(p).is_file()), Path(Podman.SECCOMP_DEFAULTS[-1]))
        try:
            profile = json.loads(source.read_text(encoding='utf-8'))
            rules = []
            for rule in profile['syscalls']:
                if 'CAP_SYS_ADMIN' in rule.get('excludes', {}).get('caps', []):
                    continue
                if 'CAP_SYS_ADMIN' in rule.get('includes', {}).get('caps', []):
                    rule = {**rule, 'includes': {k: v for k, v in rule['includes'].items() if k != 'caps'}}
                rules.append(rule)
            text = json.dumps({**profile, 'syscalls': rules}, indent=1)
            path = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache') / 'domains' / 'session-seccomp.json'
            if not path.is_file() or path.read_text(encoding='utf-8') != text:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
                try:
                    tmp.write_text(text, encoding='utf-8')
                    os.replace(tmp, path)
                finally:
                    tmp.unlink(missing_ok=True)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            log(f'warning: seccomp profile from {source}: {exc}; this session has no nested containers')
            return None
        return ['--security-opt', f'seccomp={path}']

    @staticmethod
    def network(reach=(), loopback_publish=False):
        """Network option: reach these ports of the host's loopback (same number inside), and with
        published ports, deliver them to the container's loopback too (dev servers often listen
        on 127.0.0.1 only, which a plain forward to the interface address doesn't reach)."""
        opts = [f'-T,{p}' for p in sorted(set(reach))]
        if loopback_publish:
            opts.insert(0, '--host-lo-to-ns-lo')
        return ['--network', 'pasta:' + ','.join(opts)] if opts else []

    @staticmethod
    def image_mount(image, target, subpath=None):
        spec = f'type=image,source={image},destination={target}'
        if subpath:
            spec += f',subpath={subpath}'
        return ['--mount', spec]

    def version(self):
        out = self('version', '--format', '{{.Client.Version}}', check=False).stdout.strip()
        m = re.match(r'(\d+)\.(\d+)', out)
        return (int(m[1]), int(m[2])) if m else None


_engine = None


def engine():
    global _engine
    if _engine is None:
        _engine = Podman(config.get().engine)
    return _engine


def podman(*args, **kwargs):
    return engine()(*args, **kwargs)


def reset():
    global _engine
    _engine = None
