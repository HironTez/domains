"""ssh hosts: any Linux machine with rootless Podman and an account per domain.

    # ~/.config/domains/hosts/server.toml
    kind = "ssh"
    address = "server.example.net"
    port = 22                       # optional
    identity = "~/.ssh/id_domains"  # optional: key for every account on this host
    python = "python3"              # optional: the interpreter that runs the agent there

    # decl/domain.toml of a domain
    [hosts.server]
    user = "dom-work"               # the domain's own account on the host

The agent (remote/dsvc.py) is copied to the account and runs its services with rootless Podman.
A link unit per (host, domain) on this machine keeps one `ssh -N` running with the domain's port
forwards: service ports from the host to this machine's 127.0.0.1, uplinks the other way.
"""
import hashlib
import shlex
import socket
import subprocess
import time
from pathlib import Path

from . import register
from .remote import DsvcKind, Transport
from ..util import Fail, NAME, run

AGENT = Path(__file__).resolve().parent.parent / 'remote' / 'dsvc.py'
AGENT_PATH = '.local/share/domains/dsvc.py'      # relative to the account's home
KEYS = {'kind', 'address', 'port', 'identity', 'python', 'options'}


def _options(conf, control=True):
    opts = ['-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '-o', 'ServerAliveInterval=15',
            '-o', 'ServerAliveCountMax=3', '-p', str(conf.get('port', 22))]
    if conf.get('identity'):
        opts += ['-i', str(Path(conf['identity']).expanduser()), '-o', 'IdentitiesOnly=yes']
    for option in conf.get('options', []):
        opts += ['-o', option]
    if control:
        sockets = Path.home() / '.cache' / 'domains' / 'ssh'
        sockets.mkdir(mode=0o700, parents=True, exist_ok=True)
        opts += ['-o', 'ControlMaster=auto', '-o', f'ControlPath={sockets}/%C', '-o', 'ControlPersist=120']
    return opts


class SshTransport(Transport):
    def __init__(self, conf, user):
        self.conf, self.user = conf, user

    def _argv(self, argv, tty=False):
        return ['ssh', *_options(self.conf), *(['-t'] if tty else []),
                f'{self.user}@{self.conf["address"]}', '--', ' '.join(shlex.quote(a) for a in argv)]

    def run(self, argv, input=None, timeout=900):
        data = input.encode() if isinstance(input, str) else input     # build contexts are bytes
        try:
            result = run(self._argv(argv), check=False, input=data, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise Fail(f'{self.user}@{self.conf["address"]}: timed out after {timeout} s')
        return subprocess.CompletedProcess(result.args, result.returncode,
                                           result.stdout.decode(errors='replace'),
                                           result.stderr.decode(errors='replace'))

    def popen(self, argv, stdin=None, stdout=subprocess.PIPE):
        return subprocess.Popen(self._argv(argv), stdin=stdin, stdout=stdout)

    def connected(self):
        return _reachable(self.conf)


_probe = {}


def _reachable(conf):
    """TCP reachability of the host's ssh port (cached 10 s); no credentials needed."""
    key = (conf['address'], conf.get('port', 22))
    when, ok = _probe.get(key, (0, False))
    if time.monotonic() - when > 10:
        try:
            socket.create_connection(key, timeout=3).close()
            ok = True
        except OSError:
            ok = False
        _probe[key] = (time.monotonic(), ok)
    return ok


def link_unit(host, dom):
    return f'domain-link-{host.name}.{dom.name}'


@register
class Ssh(DsvcKind):
    name = 'ssh'

    def validate_config(self, name, conf):
        unknown = set(conf) - KEYS
        if unknown:
            raise Fail(f'host {name}: unknown keys {", ".join(sorted(unknown))}')
        if not isinstance(conf.get('address'), str) or not conf['address'] or conf['address'].startswith('-'):
            raise Fail(f'host {name}: address = "..." is required')
        port = conf.get('port', 22)
        if not isinstance(port, int) or not 1 <= port <= 65535:
            raise Fail(f'host {name}: bad port')
        options = conf.get('options', [])
        if not isinstance(options, list) or not all(isinstance(o, str) and '=' in o for o in options):
            raise Fail(f'host {name}: options must be a list of "Key=value" ssh options')
        return conf

    def validate_allocation(self, dom, host, alloc):
        unknown = set(alloc) - {'user'}
        if unknown:
            raise Fail(f'{dom.name}: [hosts.{host.name}]: unknown keys {", ".join(sorted(unknown))}')
        user = alloc.get('user')
        if not isinstance(user, str) or not NAME.fullmatch(user) or user == 'root':
            raise Fail(f'{dom.name}: [hosts.{host.name}] needs user = "ACCOUNT" (a non-root account of the domain)')
        return {'user': user}

    def clash(self, mine, theirs):
        return f'user {mine["user"]}' if mine['user'] == theirs.get('user') else None

    def relock_refusal(self, old, new):
        if old.get('user') != new.get('user'):
            return (f'the account changes ({old.get("user")} -> {new.get("user")}): the services and '
                    f'their data stay with the old account. Remove them first (domain service rm), '
                    f'then remove [hosts.<name>], relock, and add the new account.')
        return None

    def transport(self, host, dom, alloc):
        return SshTransport(host.conf, alloc['user'])

    def agent_argv(self, host, dom, alloc):
        return [host.conf.get('python', 'python3'), AGENT_PATH]

    def connected(self, host):
        return _reachable(host.conf)

    def prepare(self, host, dom, alloc):
        """Install or update the agent in the account and bind the account to the domain."""
        transport = self.transport(host, dom, alloc)
        data = AGENT.read_bytes()
        have = transport.run([host.conf.get('python', 'python3'), AGENT_PATH, 'hash'], timeout=60)
        if have.returncode == 255:
            raise Fail(f'{alloc["user"]}@{host.conf["address"]}: ssh failed: {have.stderr.strip()[-500:]}')
        if have.stdout.strip() != hashlib.sha256(data).hexdigest():
            transport.push(data, AGENT_PATH, '0755')
        low, high = dom.port_range()
        result = host.dsvc(dom, 'init', str(low), str(high), check=False)
        if result.returncode:
            raise Fail(f'{host.name}: {(result.stderr + result.stdout).strip()}')
        return result.stdout.strip()

    def link(self, host, dom, alloc, forward, reverse):
        from ..platform import Unit, manager
        name = link_unit(host, dom)
        if not forward and not reverse:
            if name in manager().units(name):
                manager().uninstall(name)
                manager().reload()
            return
        argv = ['ssh', *_options(host.conf, control=False), '-N', '-o', 'ExitOnForwardFailure=yes']
        for port in sorted(forward):
            argv += ['-L', f'127.0.0.1:{port}:127.0.0.1:{port}']
        for port in sorted(reverse):
            argv += ['-R', f'127.0.0.1:{port}:127.0.0.1:{port}']
        argv.append(f'{alloc["user"]}@{host.conf["address"]}')
        unit = Unit(name, f'domains: ports of {dom.name} to and from host {host.name}', argv,
                    stop_timeout=10)
        if manager().install(unit):
            manager().reload()
            manager().enable(name)
            manager().restart(name)
        elif not manager().is_active(name):
            manager().start(name)

    def link_state(self, host, dom, alloc):
        from ..platform import manager
        name = link_unit(host, dom)
        if not manager().units(name):
            return True
        state = manager().state(name)
        return True if state is True else f'link {state}'

    def shell(self, host, dom, alloc):
        import os
        argv = ['ssh', *_options(host.conf, control=False), '-t', f'{alloc["user"]}@{host.conf["address"]}']
        os.execvp(argv[0], argv)

