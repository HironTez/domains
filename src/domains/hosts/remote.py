"""The common base of hosts that run services through a `dsvc` agent reached over a transport.

A transport runs a command on the host (ssh, adb shell, ...). The agent on the other side speaks
one protocol whatever the host is (see remote/dsvc.py for the verbs), so a new kind of host only
says how to reach it, how to install the agent, and how ports travel between the machines.
"""
import json
import shlex
import subprocess

from . import HostKind
from ..util import Fail


class Transport:
    """Runs commands on one host. `argv` is a list; implementations quote it for their shell."""

    def run(self, argv, input=None, timeout=900):
        """CompletedProcess (text) of argv on the host."""
        raise NotImplementedError

    def popen(self, argv, stdin=None, stdout=subprocess.PIPE):
        """A Popen of argv on the host (binary streams: backups, build contexts, seeds)."""
        raise NotImplementedError

    def push(self, data, remote_path, mode='0644'):
        """Write bytes to a file on the host (atomically, via a temp file and rename)."""
        quoted = shlex.quote(remote_path)
        script = (f'umask 077; mkdir -p "$(dirname {quoted})" && cat > {quoted}.tmp && '
                  f'chmod {mode} {quoted}.tmp && mv {quoted}.tmp {quoted}')
        proc = self.popen(['sh', '-c', script], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        out, _ = proc.communicate(data)
        if proc.returncode:
            raise Fail(f'could not write {remote_path} on the host: {out.decode(errors="replace")[-500:]}')

    def connected(self):
        raise NotImplementedError


class DsvcKind(HostKind):
    """A host kind whose services are run by a dsvc agent: subclasses provide `transport()` and
    `agent_argv()` (the agent's command line for a domain) and keep the agent installed."""

    def transport(self, host, dom, alloc):
        raise NotImplementedError

    def agent_argv(self, host, dom, alloc):
        raise NotImplementedError

    def dsvc(self, host, dom, alloc, args, input=None, timeout=900):
        argv = [*self.agent_argv(host, dom, alloc), dom.name, *args]
        return self.transport(host, dom, alloc).run(argv, input=input, timeout=timeout)

    def stream(self, host, dom, alloc, args, stdin=None):
        argv = [*self.agent_argv(host, dom, alloc), dom.name, *args]
        return self.transport(host, dom, alloc).popen(argv, stdin=stdin)

    def parse_list(self, text):
        """`dsvc list` output -> [{name, state, since, ports}]."""
        try:
            return json.loads(text or '[]')
        except ValueError:
            raise Fail(f'unexpected answer from the agent: {text.strip()[:200]}')

    def connected(self, host):
        return self.host_transport(host).connected()

    def host_transport(self, host):
        """A transport to the host itself (no domain), for `connected` and `setup`."""
        raise NotImplementedError
