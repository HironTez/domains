"""Sessions: interactive containers of a domain (`domain enter`, `domain admin`, `project enter`).

    domain session    the root scope's image; every scope's tools; projects read-only
    admin session     like a domain session, plus every project read-write, and `domain ...` /
                      `project enter` on this machine through the session broker (below)
    project session   the project's scope image; its home is /d/projects/<project>; declarations
                      read-only except its own scopes; `--rw OTHER` adds another project
                      read-write, `--port HOST[:CONTAINER]` publishes on this machine's loopback

Every session reaches, on its own localhost, the services of its domain (wherever they run), the
shared services that list the domain as a consumer, and in a project session what that project's
own services reach. Nothing else of this machine's network.
"""
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from . import agents, config, context, devices, services, snapshots, tools
from .platform import engine, storage
from .platform.engine import refusals
from .util import DECL_COVER, SECRET_NAME, Fail, declared_env, label_args, log, name_ok, parse_ports, proc_start

ADMIN_CLIENT = config.ASSETS / 'admin-client'
DEVICE_CLIENT = config.ASSETS / 'device'
INTERACTIVE_PORT = re.compile(r'\d{1,5}(:\d{1,5})?')

# What sessions may run on this machine through the broker (admin_command): CLI -> action ->
# what the third word names ('domain': the session's domain, 'child': one of its services,
# 'secret': a service and a secret name).
ADMIN_ACTIONS = {
    'service': {'list': 'domain', 'status': 'child', 'logs': 'child', 'start': 'child',
                'stop': 'child', 'restart': 'child', 'backup': 'child', 'backups': 'child',
                'secrets': 'child', 'secret': 'secret'},
}
PROJECT_ACTIONS = {   # a project session, for its own project's services only
    'service': {'secrets': 'child', 'secret': 'secret', 'start': 'child', 'restart': 'child',
                'logs': 'child', 'status': 'child'},
}


def service_owner(dom, name):
    """The project a service runs (project = ...) or is built from ([build] project = ...)."""
    meta = dom.services.get(name) or {}
    return meta.get('project') or (meta.get('build') or {}).get('project')


def admin_command(dom, argv, project=None):
    """A session's `domain ...` request -> the argv of `domain` to run on this machine, or Fail.

    Admin session (project None): ADMIN_ACTIONS plus `status`. Project session: PROJECT_ACTIONS,
    only for services of that project. Always only the session's own domain, and only the options
    --lines and --wait (and --generate/--unset for `secret`). A target may omit the domain
    (`api` = `DOMAIN/api`). `secret` sets a value but never shows one."""
    actions = ADMIN_ACTIONS if project is None else PROJECT_ACTIONS
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise Fail('bad request')
    words, options, flags = [], [], []
    rest = list(argv)
    while rest:
        arg = rest.pop(0)
        if arg in ('--lines', '-n', '--wait'):
            if not rest or not rest[0].isdigit():
                raise Fail(f'{arg} needs a number')
            options += ['--lines' if arg == '-n' else arg, rest.pop(0)]
        elif arg in ('--generate', '--unset'):
            flags.append(arg)
        elif arg.startswith('-'):
            raise Fail(f'option {arg} is not available in a session')
        else:
            words.append(arg)
    if not words:
        raise Fail('bad request')

    def target(given, kind):
        domain, _, child = (given or '').rpartition('/') if kind != 'domain' else (given or '', '', '')
        if kind != 'domain':
            if not child:
                raise Fail('name the service')
            name_ok('service', child)
        if domain and domain != dom.name:
            raise Fail(f'this is a session of {dom.name}; it can only manage {dom.name}')
        return f'{dom.name}/{child}' if kind != 'domain' else dom.name

    if project is None and words[0] == 'status' and len(words) <= 2 and not options and not flags:
        return ['status', target(words[1] if len(words) == 2 else None, 'domain')]
    allowed = actions.get(words[0], {})
    kind = allowed.get(words[1]) if len(words) >= 2 else None
    if kind is None or len(words) > (4 if kind == 'secret' else 3):
        where = 'an admin session' if project is None else 'a project session'
        raise Fail(f'not available in {where} (run it on the main machine): domain ' + ' '.join(argv)
                   + '\nallowed: ' + ('domain status | ' if project is None else '')
                   + 'domain service ' + '|'.join(actions['service']))
    if kind == 'domain' and (options or flags):
        raise Fail(f'domain {words[0]} {words[1]} takes no options')
    if kind == 'secret':
        if len(words) != 4 or not SECRET_NAME.fullmatch(words[3]) or options or len(flags) > 1:
            raise Fail(f'usage: domain {words[0]} secret SERVICE NAME [--generate | --unset]')
    elif flags:
        raise Fail(f'{flags[0]} only goes with `domain {words[0]} secret`')
    child = target(words[2] if len(words) >= 3 else None, 'domain' if kind == 'domain' else 'child')
    if project is not None and service_owner(dom, child.partition('/')[2]) != project:
        raise Fail(f'a project session of {project} manages only the services of {project} '
                   '(project = ... or [build] project = ...)')
    return [words[0], words[1], child, *words[3:], *options, *flags]


class SessionBroker:
    """Runs commands on this machine for an admin or project session.

    The container can't reach this machine's Podman, service manager or hosts. Its `domain` and
    `project` clients (assets/admin-client) pass their stdin/stdout/stderr over a socket mounted
    only into this session; the broker runs the command on them.
    - `domain ...`: admin_command (service controls of the session's own domain; secrets can be
      set but never read). LAN exposure, removals, relock and rollback stay on the main machine.
    - `project enter DOMAIN/PROJECT [--rw OTHER]... [--port PORT]...` (admin sessions only):
      starts the project session the main machine would start, on the admin's terminal. An admin
      session can already write every project of its domain, so --rw grants nothing new.
    Nothing reaches another domain. Commands end with the client (socket closed) or the session.

    Client -> broker: one JSON line {"project", "command", "rw", "ports"} or {"domain": [ARGS]}
    with the three fds, then single bytes: W (window resized), I (interrupt).
    Broker -> client: {"exit": N} or {"error": "..."}.
    """

    def __init__(self, dom, project=None):
        self.dom = dom
        self.project = project
        self.dir = Path(tempfile.mkdtemp(prefix=f'domain-{dom.name}-{project or "admin"}-',
                                         dir=os.environ.get('XDG_RUNTIME_DIR') or None))
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(self.dir / 'enter.sock'))
        self.listener.listen()
        self.children = set()
        self.lock = threading.Lock()
        self.closed = False
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def request_argv(self, request):
        """(cli, args) of one request."""
        if 'domain' in request:
            args = admin_command(self.dom, request['domain'], self.project)
            who = f'project={self.project} ' if self.project else ''
            self.dom.append_log('admin', f'{who}domain {" ".join(args)}')
            return 'domain', args
        if self.project:
            raise Fail('only `domain service ...` works in a project session')
        project = name_ok('project', request.get('project'))
        command = request.get('command') or []
        writes = request.get('rw') or []
        ports = request.get('ports') or []
        if not all(isinstance(x, list) and all(isinstance(a, str) for a in x)
                   for x in (command, writes, ports)):
            raise Fail('bad command')
        args = ['enter', f'{self.dom.name}/{project}']
        for item in writes:
            domain, _, other = item.rpartition('/')
            if domain and domain != self.dom.name:
                raise Fail(f'--rw {item}: only projects of {self.dom.name}')
            args += ['--rw', name_ok('project', other)]
        for port in ports:          # checked again by enter (range, conflicts)
            if not INTERACTIVE_PORT.fullmatch(port):
                raise Fail(f'--port {port}: use HOST_PORT or HOST_PORT:CONTAINER_PORT')
            args += ['--port', port]
        args += ['--', *command] if command else []
        return 'project', args

    def handle(self, conn):
        fds, child = [], None
        try:
            data, fds, _, _ = socket.recv_fds(conn, 65536, 3)
            while b'\n' not in data:
                more = conn.recv(65536)
                if not more:
                    raise Fail('incomplete request')
                data += more
            line, _, rest = data.partition(b'\n')
            request = json.loads(line)
            if len(fds) != 3 or not isinstance(request, dict):
                raise Fail('expected a request with stdin, stdout and stderr')
            cli, args = self.request_argv(request)
            argv, env = config.self_command(cli)
            with self.lock:
                if self.closed:
                    raise Fail('the session is ending')
                child = subprocess.Popen([*argv, *args], stdin=fds[0], stdout=fds[1], stderr=fds[2],
                                         start_new_session=True, env={**os.environ, **env})
                self.children.add(child)
            for fd in fds:
                os.close(fd)
            fds = []
            threading.Thread(target=self.control, args=(conn, child, rest), daemon=True).start()
            code = child.wait()
            reply = {'exit': code if code >= 0 else 128 - code}
        except (Fail, ValueError, OSError) as exc:
            reply = {'error': str(exc)}
        finally:
            for fd in fds:
                os.close(fd)
            if child:
                with self.lock:
                    self.children.discard(child)
        try:
            conn.sendall(json.dumps(reply).encode() + b'\n')
            conn.shutdown(socket.SHUT_RDWR)   # also wakes the control thread
        except OSError:
            pass
        conn.close()

    @staticmethod
    def control(conn, child, pending):
        signals = {ord('W'): signal.SIGWINCH, ord('I'): signal.SIGINT}
        while True:
            for byte in pending:
                if byte in signals and child.poll() is None:
                    try:
                        os.killpg(child.pid, signals[byte])
                    except OSError:
                        pass
            try:
                pending = conn.recv(64)
            except OSError:
                pending = b''
            if not pending:     # client gone: end what it started
                if child.poll() is None:
                    child.terminate()
                return

    def close(self):
        with self.lock:
            self.closed = True
            children = list(self.children)
        try:
            self.listener.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.listener.close()
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()        # the reaper removes what is left
        shutil.rmtree(self.dir, ignore_errors=True)


def writable_projects(dom, project, given):
    """Validate `project enter ... --rw OTHER`: other projects of the same domain, with data."""
    writes = []
    for item in given or []:
        domain, _, other = item.rpartition('/')
        if domain and domain != dom.name:
            raise Fail(f'--rw {item}: only projects of {dom.name} (the domain wall)')
        name_ok('project', other)
        if other not in dom.projects:
            raise Fail(f'--rw {item}: project {other!r} is not declared in {dom.name}')
        if other == project:
            raise Fail(f'--rw {item}: {project} is this session\'s own project (already writable)')
        if not dom.path('projects', other).is_dir():
            raise Fail(f'--rw {item}: project data missing; run `domain apply {dom.name}`')
        if other not in writes:
            writes.append(other)
    return writes


def session_ports(dom, given):
    """Validate `--port HOST[:CONTAINER]`: ports the session publishes on this machine's
    127.0.0.1 while it runs (never on the LAN). HOST lies in the domain's port range and isn't a
    declared service's port, another session's or otherwise in use. Returns [(host, container)]."""
    if not given:
        return []
    if not dom.has_ports():
        raise Fail(f'--port: {dom.name} has no port range (ports = [LOW, HIGH] in decl/domain.toml)')
    low, high = dom.port_range()
    entries = []
    for item in given:
        if not INTERACTIVE_PORT.fullmatch(item):
            raise Fail(f'--port {item}: use HOST_PORT or HOST_PORT:CONTAINER_PORT')
        entries.append(int(item) if item.isdigit() else item)
    publish = parse_ports('--port', entries, low, high)
    taken = {}
    valid, _ = services.specs(dom, quiet=True)
    for name, s in valid.items():
        taken.update({h: f'service {name}' for h in s['ports']})
    for s in dom.live_sessions(check=True):
        taken.update({h: f'session {s.name}' for h, _ in s.ports})
    for host, _ in publish:
        if host in taken:
            raise Fail(f'--port {host}: already used by {taken[host]}')
        with socket.socket() as probe:
            # as servers do: a recently closed connection (TIME_WAIT) doesn't hold the port
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(('127.0.0.1', host))
            except OSError as exc:
                raise Fail(f'--port {host}: in use on this machine ({exc.strerror})')
    return publish


def network_args(dom, project, publish):
    """(podman arguments, reached ports) of a session's network."""
    reach = services.session_reach(dom, project)
    args = []
    for host, cont in publish:
        # pasta listens on each reached port inside the session: a server there couldn't bind it
        if cont in reach:
            raise Fail(f'--port {host}:{cont}: port {cont} inside the session already reaches a '
                       'service (pick another container port)')
        args += ['-p', f'127.0.0.1:{host}:{cont}']
    return args + engine().network(reach, loopback_publish=bool(publish)), reach


def manual_args():
    manual = config.get().manual
    if (manual / 'manual.md').is_file():
        return ['-v', f'{manual}:/d/manual:ro']
    log(f'warning: no manual at {manual}/manual.md; the session has no /d/manual')
    return []


def session_nested(dom, scope):
    """Whether a session of SCOPE runs nested containers: the scope allows them and the derived
    seccomp profile they need exists (engine.session_seccomp). Sets DOMAIN_NESTED (session-init)."""
    return bool(dom.nested(scope)) and engine().session_seccomp() is not None


def enter(dom, kind, project=None, command=None, writes=(), ports=()):
    """Run a session in the foreground; returns its exit code."""
    if dom.problems:
        raise Fail('declarations have problems; run `domain status ' + dom.name + '`')
    if kind == 'project':
        if project not in dom.projects:
            raise Fail(f'project {project!r} is not declared in {dom.name}')
        scope = dom.projects[project]['scope']
        if scope not in dom.scopes:
            raise Fail(f'project {project} is unbound: scope {scope!r} does not exist '
                       f'(use `project rebind {dom.name}/{project} SCOPE`)')
        if not dom.path('projects', project).is_dir():
            raise Fail(f'project data missing; run `domain apply {dom.name}`')
        chain = dom.chain(scope)
        home = f'/d/projects/{project}'
        target = f'{dom.name}/{project}'
        writes = writable_projects(dom, project, writes)
        for other in writes:
            if dom.projects[other]['scope'] != scope:
                log(f'note: {other} is bound to scope {dom.projects[other]["scope"]}; this session has '
                    f'the tools of {project} (scope {scope})')
    else:
        if writes:
            raise Fail('--rw only goes with project sessions')
        scope = dom.root_scope()
        chain = dom.order()[::-1]
        home = '/d/home'
        target = dom.name
        storage().subvolume(dom.path('home'))
    publish = session_ports(dom, ports)
    image = dom.image(scope)
    if not engine().image_exists(image):
        raise Fail(f'image {image} not built yet; run `domain apply {dom.name}`')
    context.ensure_identity(dom)
    # Before the snapshot, log line and broker: a refused start leaves nothing behind.
    mounts = context.mounts_for(dom, kind, project, writes)
    dom.path('tmp').mkdir(parents=True, exist_ok=True)
    agents.prepare(dom, [home, *(f'/d/projects/{p}' for p in writes)])

    if kind == 'project':
        caches = dom.project_caches(project)
        connected = dom.project_tools(project)
        for tool in connected:
            tools.ensure(dom, tool)
    else:
        caches = list(dom.caches)
        connected = [t for t in dom.tools if tools.live(dom, t)]
    t_args, t_env, t_path = tools.container_args(dom, connected)
    live = dom.live_sessions(check=True)
    others = [s for s in live if s.target == target]
    if kind == 'admin':
        busy = [f'{s.name} ({s.kind} {s.target})' for s in live]
        if busy:
            log('warning: other sessions are active in this domain:\n  ' + '\n  '.join(busy))
        snap = snapshots.take(dom, 'admin')
        if snap:
            log(f'admin session: snapshot {snap} taken of all scopes and projects')
        dom.append_log('admin', f'start pid={os.getpid()} snapshot={snap}')
    elif kind == 'domain':
        snap = snapshots.take(dom, 'domain-session', projects=False)
        if snap:
            log(f'domain session: snapshot {snap} taken of all scopes')
    else:
        snapshots.take(dom, f'session-{project}', scopes=chain, projects=False,
                       tools=[t for t in connected if dom.tools[t]['kind'] == 'volume'])

    dom.path('caches').mkdir(parents=True, exist_ok=True)
    for cache in caches:
        storage().subvolume(dom.path('caches', cache))
    inner = dom.data / home.removeprefix('/d/') / '.containers'
    inner.mkdir(exist_ok=True)
    n_args, reached = network_args(dom, project if kind == 'project' else None, publish)
    d_args, device_names = devices.session_args(dom)
    if device_names:
        d_args += ['-v', f'{DEVICE_CLIENT}:/usr/local/bin/device:ro']

    nested = session_nested(dom, scope)
    env = context.common_env(dom, scope)
    env.update({
        'HOME': home,
        'PATH': ':'.join([f'{home}/.local/bin', *t_path, context.scope_path(chain)]),
        'NPM_CONFIG_PREFIX': f'{home}/.local',
        'DOMAIN_SESSION': kind,
        'DOMAIN_SCOPE': scope,
        'DOMAIN_PROJECT': project or '',
        'DOMAIN_WRITABLE_PROJECTS': ' '.join(writes),
        'DOMAIN_SESSION_PORTS': ' '.join(f'{h}:{c}' for h, c in publish),
        'DOMAIN_INNER_CLEAN': '0' if others else '1',
        'DOMAIN_SHARED_SERVICES': ' '.join(f'{d}/{n}={p}' for d, n, p in services.consumer_services(dom)),
        'DOMAIN_FORWARDED_PORTS': ' '.join(map(str, reached)),
        'DOMAIN_DEVICES': ' '.join(device_names),
        'DOMAIN_TMP': '/d/tmp',
        'DOMAIN_NESTED': '1' if nested else '0',   # session-init: the lock
    })
    env.update(context.cache_env(dom, caches))
    env.update(t_env)
    if kind == 'project':   # project.toml [env]: e.g. where the project's services listen
        env.update(declared_env(dom.projects[project].get('env'), f'project {project}'))

    a_args, broker = [], None
    if kind in ('admin', 'project'):
        broker = SessionBroker(dom, project if kind == 'project' else None)
        a_args = ['-v', f'{broker.dir}:/run/domain-admin:ro',
                  '-v', f'{ADMIN_CLIENT}:/usr/local/bin/domain:ro',
                  '--env', 'DOMAIN_ENTER_SOCKET=/run/domain-admin/enter.sock']
        if kind == 'admin':
            a_args += ['-v', f'{ADMIN_CLIENT}:/usr/local/bin/project:ro']

    name = f'dom-{dom.name}-{project or kind}-{secrets.token_hex(3)}'
    tty = sys.stdin.isatty() and sys.stdout.isatty()
    argv = engine().argv('run', '--rm', '--init', '-i', *(['-t'] if tty else []),
                         '--name', name, '--hostname', f'{dom.name}-{project or kind}', '--pull=never',
                         *engine().session_options(nested),
                         *label_args(dom.name, {
                             'domain.session': '1', 'domain.kind': kind, 'domain.target': target, DECL_COVER: '1',
                             'domain.writes': ','.join(writes),
                             'domain.ports': ','.join(f'{h}:{c}' for h, c in publish),
                             'domain.launcher': f'{os.getpid()}:{proc_start(os.getpid())}'}))
    argv += [*context.base_args(),
             *context.volume_args(mounts), *t_args,
             # Shared by every session of the domain (not by its services): handoffs.
             '-v', f'{dom.path("tmp")}:/d/tmp:rw',
             # Concurrent sessions of one target must not share inner container state.
             '-v', '/var/lib/containers' if others else f'{inner}:/var/lib/containers',
             *context.volume_args(agents.instruction_mounts(dom, context.SESSION_MANUAL)),
             *manual_args(), *n_args, *d_args, *a_args, *context.terminfo_args(env['TERM']),
             '--workdir', home]
    for key, value in env.items():
        argv += ['--env', f'{key}={value}']
    argv += [image, context.INIT, *(command or [])]

    def stop(signum=None, _frame=None):
        engine().remove(name)
        if signum is not None:
            sys.exit(128 + signum)

    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, stop)
    try:
        with refusals(argv):
            return subprocess.run(argv).returncode
    finally:
        stop()
        if broker:
            broker.close()
        if kind == 'admin':
            dom.append_log('admin', f'end pid={os.getpid()}')


def enter_tool(dom, tool, command=None):
    """`tool enter DOMAIN/TOOL`: fill a volume tool. The root scope's image with the tool
    writable at /d/tools/<tool> and the domain's live image tools as read-only helpers."""
    if tool not in dom.tools:
        raise Fail(f'tool {tool!r} is not declared in {dom.name}')
    if dom.tools[tool]['kind'] != 'volume':
        raise Fail(f'tool {tool} is an image ({dom.tools[tool]["kind"]}); only volume tools are filled by hand')
    scope = dom.root_scope()
    image = dom.image(scope)
    if not engine().image_exists(image):
        raise Fail(f'image {image} not built yet; run `domain apply {dom.name}`')
    tools.ensure(dom, tool)
    users = [s for s in tools.in_use(dom, tool) if s.kind not in ('domain', 'admin')]
    if users:
        log(f'note: {tool} is mounted in running sessions: {", ".join(s.name for s in users)}')
    snapshots.take(dom, f'tool-{tool}', scopes=[], projects=False, tools=[tool])
    helpers = [t for t in dom.tools if t != tool and dom.tools[t]['kind'] != 'volume' and tools.live(dom, t)]
    h_args, h_env, h_path = tools.container_args(dom, helpers)
    t_path = [f'/d/tools/{tool}/{p}'.rstrip('/') for p in dom.tools[tool].get('path', [])]
    context.ensure_identity(dom)
    env = context.common_env(dom, scope)
    env.update(h_env)
    env.update({'HOME': f'/d/tools/{tool}', 'DOMAIN_SESSION': 'tool', 'DOMAIN_SCOPE': scope,
                'DOMAIN_TOOL': tool, 'DOMAIN_INNER_CLEAN': '1',
                'PATH': ':'.join([*t_path, *h_path, context.scope_path(dom.order()[::-1])])})
    env.update(declared_env(dom.tools[tool].get('env'), f'tool {tool}'))
    name = f'dom-{dom.name}-tool-{tool}-{secrets.token_hex(3)}'
    tty = sys.stdin.isatty() and sys.stdout.isatty()
    argv = engine().argv('run', '--rm', '--init', '-i', *(['-t'] if tty else []), '--name', name,
                         '--hostname', f'{dom.name}-tool-{tool}', '--pull=never',
                         *engine().session_options(False),
                         *label_args(dom.name, {
                             'domain.session': '1', 'domain.kind': 'tool', 'domain.target': f'{dom.name}/tool-{tool}',
                             DECL_COVER: '1', 'domain.launcher': f'{os.getpid()}:{proc_start(os.getpid())}'}),
                         *context.base_args(), '-v', f'{dom.path("identity")}:/d/identity:rw',
                         '-v', f'{dom.path("tools", tool)}:/d/tools/{tool}:rw', *h_args,
                         *context.terminfo_args(env['TERM']), '--workdir', f'/d/tools/{tool}')
    for key, value in env.items():
        argv += ['--env', f'{key}={value}']
    argv += [image, context.INIT, *(command or [])]
    try:
        with refusals(argv):
            return subprocess.run(argv).returncode
    finally:
        engine().remove(name)

