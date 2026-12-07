"""The container engine. Podman (rootless) is the one implementation.

Everything engine-specific that the rest of the tool relies on is collected here, so a second
engine is one class: the session options (nested containers), the network option that reaches
chosen ports of the host's loopback, image mounts and `unshare`.
"""
import re

from .. import config
from ..util import Fail, run

MIN_PODMAN = (5, 0)


class Podman:
    name = 'podman'

    def __init__(self, path):
        self.path = path

    def __call__(self, *args, check=True, capture=True, **kwargs):
        result = run([self.path, *args], check=False, text=True, capture_output=capture, **kwargs)
        if check and result.returncode:
            raise Fail(f'podman {args[0]} failed: {(result.stderr or "").strip()[-2000:]}')
        return result

    def argv(self, *args):
        return [self.path, *args]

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

    def containers(self, *filters, all=False):
        """[(name, {label: value})] of containers matching label filters."""
        args = ['ps', '--format', '{{.Names}}\t{{json .Labels}}']
        if all:
            args.insert(1, '-a')
        for f in filters:
            args += ['--filter', f'label={f}']
        found = []
        import json
        for line in self(*args, check=False).stdout.splitlines():
            name, _, labels = line.partition('\t')
            try:
                found.append((name, json.loads(labels) or {}))
            except ValueError:
                found.append((name, {}))
        return found

    @staticmethod
    def session_options(nested):
        """Options for a session container. Nested containers need SYS_ADMIN, /dev/fuse and no
        SELinux label (label=nested blocks inner /proc mounts). No --privileged, default seccomp.
        NET_ADMIN: the session's own firewall rules (localhost and the reached ports)."""
        opts = ['--security-opt', 'label=disable', '--cap-add', 'NET_ADMIN']
        if nested:
            opts = ['--security-opt', 'label=disable', '--security-opt', 'systempaths=unconfined',
                    '--cap-add', 'SYS_ADMIN,NET_ADMIN', '--device', '/dev/fuse']
        return opts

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
