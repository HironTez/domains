"""Hosts: machines that run a domain's services.

`local` is this machine: it runs sessions and services (systemd user units, see services.py).
Every other host runs services only. It is configured per machine in
$XDG_CONFIG_HOME/domains/hosts/<name>.toml with a `kind`; each domain that uses it declares its
allocation there in decl/domain.toml:

    # ~/.config/domains/hosts/server.toml        # decl/domain.toml of a domain
    kind = "ssh"                                  [hosts.server]
    address = "server.example.net"                user = "dom-work"

A kind implements HostKind: how to reach the host (a transport), the domain's identity there
(validated and locked, see locks.py), and the `dsvc` agent that runs the domain's services on it.
Services on other hosts run images (pinned, or built on the host from a commit of a project),
never this machine's working trees. Their ports are forwarded to this machine's 127.0.0.1, so a
domain's sessions reach every service of the domain on `localhost:<port>` wherever it runs.

Built in: `ssh` (hosts/ssh.py). Plugins add more (domains.plugins.android: rooted Android phones).
"""
import importlib
import re

from .. import config
from ..util import Fail, name_ok

KINDS = {}
ARG = re.compile(r'[A-Za-z0-9_.-]+')


def register(cls):
    """Class decorator: a HostKind subclass becomes the kind named cls.name."""
    KINDS[cls.name] = cls()
    return cls


def load_plugins():
    for name in config.get().plugins:
        try:
            importlib.import_module(f'domains.plugins.{name_ok("plugin", name)}')
        except ImportError as exc:
            raise Fail(f'plugin {name!r} could not be loaded: {exc}')


class HostKind:
    """What a kind of host provides. Subclasses override what they support."""
    name = None
    image_prefix = 'svc-'          # images built on the host: localhost/<prefix><service>:<tag>
    service_options = {}           # extra service keys this kind accepts: key -> type
    devices = None                 # a DeviceKind if hosts of this kind are also devices

    def validate_config(self, name, conf):
        return conf

    def validate_allocation(self, dom, host, alloc):
        return alloc

    def clash(self, mine, theirs):
        """Why two domains' allocations on one host conflict (None: they don't)."""
        return None

    def relock_refusal(self, old, new):
        return None

    def validate_service(self, dom, name, spec):
        """Kind-specific limits on a service that runs on this kind of host."""

    def parse_list(self, text):
        raise NotImplementedError

    def connected(self, host):
        raise NotImplementedError

    def dsvc(self, host, dom, alloc, args, input=None, timeout=900):
        """Run `dsvc DOMAIN ARGS...` on the host; returns a CompletedProcess (text)."""
        raise NotImplementedError

    def stream(self, host, dom, alloc, args, stdin=None):
        """Popen of `dsvc DOMAIN ARGS...` (binary), stdout a pipe: backups, build contexts, seeds."""
        raise NotImplementedError

    def prepare(self, host, dom, alloc):
        """Make the domain ready on the host (its storage, the agent); idempotent."""

    def link(self, host, dom, alloc, forward, reverse):
        """Make the port links of a domain match: `forward` ports go from the host's 127.0.0.1
        to this machine's 127.0.0.1 (services there, reached by sessions here), `reverse` ports
        from this machine to the host (uplinks: services here, reached by services there).
        Idempotent; empty lists remove the links."""
        raise NotImplementedError

    def link_state(self, host, dom, alloc):
        """True if the links are in place, else a short reason."""
        return True

    def setup(self, host, args):
        raise Fail(f'host kind {self.name} has no setup')

    def shell(self, host, dom, alloc):
        raise Fail(f'host kind {self.name} has no shell')

    def keepalive(self, host, domains):
        """Called every 30 s by the reconciler: re-create what a reconnect or reboot lost."""


def _check_args(args):
    for arg in args:
        if not isinstance(arg, str) or not ARG.fullmatch(arg):   # names, tags, ports, secret names
            raise Fail(f'invalid argument {arg!r}')


class Host:
    def __init__(self, name, conf, kind):
        self.name, self.conf, self.kind = name, conf, kind
        self.local = name == config.LOCAL
        self.devices = kind.devices if kind else None

    def alloc(self, dom):
        alloc = dom.lock().get('hosts', {}).get(self.name)
        if alloc is None:
            raise Fail(f'{dom.name} has no allocation on host {self.name} ([hosts.{self.name}] in decl/domain.toml)')
        return alloc

    def connected(self):
        return self.kind.connected(self)

    def require(self):
        if not self.connected():
            raise Fail(f'host {self.name} not connected')

    def dsvc(self, dom, *args, input=None, check=True, timeout=900):
        _check_args(args)
        result = self.kind.dsvc(self, dom, self.alloc(dom), list(args), input=input, timeout=timeout)
        if check and result.returncode:
            raise Fail(f'{self.name}: dsvc {" ".join(args)}: {(result.stderr + result.stdout).strip()[-2000:]}')
        return result

    def stream(self, dom, *args, stdin=None):
        _check_args(args)
        return self.kind.stream(self, dom, self.alloc(dom), list(args), stdin=stdin)

    def __repr__(self):
        return f'Host({self.name}, {self.kind.name if self.kind else "local"})'


_cache = {}


def get(name):
    if name == config.LOCAL:
        return Host(name, {}, None)
    if name not in _cache:
        load_plugins()
        files = config.get().host_files()
        if name not in files:
            raise Fail(f'unknown host {name!r} (no {config.get().hosts_dir}/{name}.toml)')
        conf = files[name]
        kind = KINDS.get(conf.get('kind'))
        if kind is None:
            known = ', '.join(sorted(KINDS)) or 'none'
            raise Fail(f'host {name}: unknown kind {conf.get("kind")!r} (known: {known}; '
                       f'plugins are enabled in {config.get().path})')
        _cache[name] = Host(name, kind.validate_config(name, conf), kind)
    return _cache[name]


def configured():
    """Names of the hosts configured on this machine (besides local)."""
    return sorted(config.get().host_files())


def reset():
    _cache.clear()


from . import ssh  # noqa: E402,F401  (registers the built-in kind)
