"""Devices: hardware a domain's sessions may use in a narrow, checked way (an Android phone's apps).

A device is a host whose kind also provides a DeviceKind (hosts/<name>.toml on this machine). A
domain that declares `[devices.<name>]` gets, in its sessions, the `device` command and a socket
at /d/devices/<name>/broker.sock. Sessions never get the device's own access (adb would be root on
a phone): the broker on this machine checks every request against the domain's allocation (its
Android user, its registered apps) and runs it.

Protocol (one request per connection): the client sends one JSON line {"argv": [...]}; the broker
answers with frames: KIND (1 byte) + length (4 bytes, big endian) + data, where KIND is
  o / e   stdout / stderr data
  u       upload request: JSON {"arg": i}; the client sends 8 bytes size + the file named argv[i]
  x       exit code (last frame)
"""
import json
import os
import secrets
import socketserver
import struct
import subprocess
import threading
import time
from pathlib import Path

from .model import Domain, all_domains
from .util import Fail, log

IDLE = 1800             # DeviceKind.idle() after this many seconds without a request
MAX_UPLOAD = 2 * 1024 ** 3


class DeviceKind:
    """What a kind of device provides; see plugins/android for the one implementation."""
    usage = ''

    def validate_allocation(self, dom, host, alloc):
        return alloc

    def clash(self, mine, theirs):
        return None

    def available(self, host, alloc):
        """Whether sessions get this device (an allocation may be services-only)."""
        return True

    def handle(self, host, dom, alloc, argv, channel):
        """Run one request; returns the exit code. Raise Fail for an error message."""
        raise NotImplementedError

    def idle(self, host, dom, alloc):
        """No request for IDLE seconds (e.g. stop the domain's Android user)."""

    def info(self, host, dom, alloc):
        """Lines for `domain status`."""
        return []


class Channel:
    """The broker side of one request: output frames and uploads."""

    def __init__(self, sock, rfile):
        self.sock, self.rfile = sock, rfile
        self.uploads = []

    def frame(self, kind, data):
        if data:
            data = data if isinstance(data, bytes) else data.encode()
            self.sock.sendall(kind + struct.pack('>I', len(data)) + data)

    def out(self, data):
        self.frame(b'o', data)

    def err(self, data):
        self.frame(b'e', data)

    def upload(self, index, suffix=''):
        """Ask the client for the file named by argv[index]; returns a local path (deleted after
        the request)."""
        self.frame(b'u', json.dumps({'arg': index}))
        size = struct.unpack('>Q', self.rfile.read(8))[0]
        if size > MAX_UPLOAD:
            raise Fail('upload too large')
        stage = Path.home() / '.cache' / 'domains' / 'uploads'
        stage.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = stage / f'{secrets.token_hex(8)}{suffix}'
        self.uploads.append(path)
        with open(path, 'wb') as stream:
            os.fchmod(stream.fileno(), 0o600)
            remaining = size
            while remaining:
                chunk = self.rfile.read(min(remaining, 1 << 20))
                if not chunk:
                    raise Fail('upload truncated')
                stream.write(chunk)
                remaining -= len(chunk)
        return str(path)

    def run(self, argv, timeout=600):
        """Run argv on this machine, its output to the client; returns the exit code."""
        result = subprocess.run(argv, capture_output=True, timeout=timeout)
        self.out(result.stdout)
        self.err(result.stderr)
        return result.returncode

    def cleanup(self):
        for path in self.uploads:
            path.unlink(missing_ok=True)


def device_dir(dom, name):
    return dom.path('devices', name)


def allocations(dom):
    """{device: (host, alloc)} of a domain: locked allocations whose host is a device."""
    from . import hosts
    found = {}
    for name, alloc in dom.lock().get('devices', {}).items():
        try:
            host = hosts.get(name)
        except Fail as exc:
            log(f'{dom.name}: device {name}: {exc}')
            continue
        if host.devices is not None and host.devices.available(host, alloc):
            found[name] = (host, alloc)
    return found


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        dom_name, device = self.server.target
        channel = Channel(self.request, self.rfile)
        rc = 1
        try:
            request = json.loads(self.rfile.readline(65536))
            argv = request.get('argv')
            if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
                raise Fail('bad request')
            dom = Domain(dom_name)
            found = allocations(dom).get(device)
            if found is None:
                raise Fail(f'{device} is not a device of {dom_name}')
            host, alloc = found
            if not argv or argv[0] in ('help', '-h', '--help'):
                channel.out(host.devices.usage)
                rc = 0
            else:
                if not host.connected():
                    raise Fail(f'device {device} not connected')
                self.server.broker.used(dom_name, device)
                log(f'device broker {dom_name}/{device}: {" ".join(argv[:2])}')
                rc = host.devices.handle(host, dom, alloc, argv, channel)
        except (BrokenPipeError, ConnectionResetError):
            return
        except (Fail, ValueError, OSError, subprocess.SubprocessError) as exc:
            try:
                channel.err(f'device: {exc}\n')
            except OSError:
                return
        finally:
            channel.cleanup()
        try:
            channel.frame(b'x', str(rc))
        except OSError:
            pass


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class Broker:
    """Serves data/devices/<name>/broker.sock of every domain with a device allocation."""

    def __init__(self):
        self.servers = {}
        self.last_use = {}
        self.lock = threading.Lock()

    def used(self, domain, device):
        with self.lock:
            self.last_use[(domain, device)] = time.monotonic()

    def scan(self):
        wanted = set()
        for domain in all_domains():
            try:
                dom = Domain(domain)
                wanted |= {(domain, name) for name in allocations(dom)}
            except Exception as exc:    # noqa: BLE001 - its sessions write its declarations: never stop the others
                log(f'device broker: {domain}: {exc}')
        for key in set(self.servers) - wanted:
            self.servers.pop(key).shutdown()
            log(f'device broker: stopped {key[0]}/{key[1]}')
        for key in wanted - set(self.servers):
            domain, name = key
            try:
                directory = device_dir(Domain(domain), name)
            except Exception as exc:    # noqa: BLE001 - its sessions write its declarations: never stop the others
                log(f'device broker: {domain}: {exc}')
                continue
            directory.mkdir(parents=True, exist_ok=True)
            sock = directory / 'broker.sock'
            sock.unlink(missing_ok=True)
            server = Server(str(sock), Handler)
            server.target, server.broker = key, self
            os.chmod(sock, 0o600)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.servers[key] = server
            log(f'device broker: serving {domain}/{name} at {sock}')

    def idle(self):
        with self.lock:
            stale = [k for k, t in self.last_use.items() if time.monotonic() - t >= IDLE]
            for key in stale:
                self.last_use.pop(key)
        for domain, name in stale:
            try:
                dom = Domain(domain)
                host, alloc = allocations(dom)[name]
                if host.connected():
                    host.devices.idle(host, dom, alloc)
            except Exception as exc:   # noqa: BLE001 - never stop the broker over one device
                log(f'device broker: {domain}/{name}: {exc}')

    def serve(self):
        while True:
            self.scan()
            for _ in range(6):
                time.sleep(10)
            self.idle()


def session_args(dom):
    """Podman arguments that give a session the domain's devices, and their names."""
    args, names = [], []
    for name in allocations(dom):
        directory = device_dir(dom, name)
        directory.mkdir(parents=True, exist_ok=True)
        args += ['-v', f'{directory}:/d/devices/{name}:ro']
        names.append(name)
    return args, names
