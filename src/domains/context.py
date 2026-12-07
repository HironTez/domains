"""What a container of a domain sees: mounts, environment, identity, terminal, time zone.

Shared by sessions (sessions.py), project services (services.py) and the reconciler's helper
containers. Paths are the same in every container of a domain:

    /d/decl          declarations (read-only in project sessions)
    /d/identity      the domain's agent and forge logins (agents.py, forge.py)
    /d/projects/P    a project's data (its home in a project session)
    /d/scopes/S      tools a scope's tools.sh installed
    /d/caches/C      caches projects share
    /d/tools/T       tools (tools.py)
    /d/tmp           handoffs between the domain's sessions
    /d/manual        the user manual (read-only)
"""
import os
import re
from pathlib import Path

from . import agents, config, forge, tools
from .platform import storage
from .util import Fail

INIT = '/usr/local/libexec/domain-session-init'
HOSTS_FILE = config.ASSETS / 'hosts'             # `localhost` is 127.0.0.1 only (see the file)
CONTAINERS_CONF = config.ASSETS / 'containers.conf'
SESSION_INIT = config.ASSETS / 'session-init'
SESSION_MANUAL = config.ASSETS / 'AGENTS.session.md'
TERMINFO_DIRS = (Path.home() / '.terminfo', Path('/etc/terminfo'), Path('/usr/share/terminfo'))


def host_timezone():
    """This machine's time zone (containers would otherwise run in UTC)."""
    tz = os.environ.get('TZ', '').removeprefix(':')
    if re.fullmatch(r'[A-Za-z0-9_+/-]+', tz) and '..' not in tz:
        return tz
    try:
        return os.readlink('/etc/localtime').split('zoneinfo/', 1)[1]
    except (OSError, IndexError):
        return 'UTC'


def host_terminfo(term):
    """This machine's compiled terminfo entry for TERM, or None."""
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._+-]*', term or ''):
        return None
    for base in TERMINFO_DIRS:
        for sub in (term[0], f'{ord(term[0]):x}'):
            if (base / sub / term).is_file():
                return (base / sub / term).resolve()
    return None


def session_term():
    """The caller's TERM if this machine knows it (terminfo_args brings the entry along), else
    xterm-256color: without terminfo, readline can't redraw lines."""
    term = os.environ.get('TERM', '')
    return term if host_terminfo(term) else 'xterm-256color'


def terminfo_args(term):
    entry = host_terminfo(term)
    if not entry:
        return []
    return ['-v', f'{entry}:/d/terminfo/{term[0]}/{term}:ro',
            '--env', 'TERMINFO_DIRS=/d/terminfo:/etc/terminfo:/usr/share/terminfo']


def volume_args(mounts):
    args = []
    for source, target, writable in mounts:
        args += ['-v', f'{source}:{target}:{"rw" if writable else "ro"}']
    return args


def base_args():
    """Every session and project service: the hosts file, Podman's settings for nested
    containers, and the init script."""
    return ['--hosts-file', str(HOSTS_FILE),
            '-v', f'{CONTAINERS_CONF}:/etc/containers/containers.conf.d/90-domain.conf:ro',
            '-v', f'{SESSION_INIT}:{INIT}:ro']


def _history_mount(dom):
    """The declarations' history, read-only at /d/decl/.git (its mount point must be a directory;
    sessions can replace it, so it is checked each time)."""
    if not (dom.decl_git / 'HEAD').is_file():
        return []
    point = dom.decl / '.git'
    if point.is_symlink() or (point.exists() and not point.is_dir()):
        point.unlink()
    point.mkdir(exist_ok=True)
    return [(dom.decl_git, '/d/decl/.git', False)]


def mounts_for(dom, kind, project=None, writes=()):
    """(source, target, writable) of one session kind. `writes`: other projects a project
    session also gets read-write (--rw)."""
    d = dom.data
    m = [(dom.decl, '/d/decl', kind != 'project'),
         *_history_mount(dom),
         (d / 'identity', '/d/identity', True),
         (d / 'projects', '/d/projects', kind == 'admin')]
    if kind in ('project', 'service'):
        chain = dom.chain(dom.projects[project]['scope'])
        m.append((d / 'projects' / project, f'/d/projects/{project}', True))
        for other in writes:
            m.append((d / 'projects' / other, f'/d/projects/{other}', True))
        for s in chain:
            m.append((d / 'scopes' / s, f'/d/scopes/{s}', True))
            m.append((dom.decl / 'scopes' / s, f'/d/decl/scopes/{s}', kind == 'project'))
        for cache in dom.project_caches(project):
            m.append((d / 'caches' / cache, f'/d/caches/{cache}', True))
    else:
        m.append((d / 'scopes', '/d/scopes', True))
        m.append((d / 'home', '/d/home', True))
        m.append((d / 'caches', '/d/caches', True))
    return m


def scope_path(chain):
    return ':'.join([f'/d/scopes/{s}/bin' for s in chain] + ['/usr/local/bin', '/usr/bin', '/bin'])


def cache_env(dom, caches):
    env = {}
    for cache in caches:
        env.update({k: str(v) for k, v in dom.caches[cache].get('env', {}).items()})
    return env


def common_env(dom, scope=None):
    env = {'DOMAIN': dom.name, **forge.ENV, **agents.env(dom),
           'TERM': session_term(), 'LANG': 'C.UTF-8', 'TZ': host_timezone()}
    if scope:
        env.update(dom.env(scope))
    return env


def ensure_identity(dom):
    identity = dom.path('identity')
    for sub in agents.directories(dom):
        (identity / sub).mkdir(parents=True, exist_ok=True)
    forge.ensure_identity(identity)
    os.chmod(identity, 0o700)


def project_container(dom, project, kind='service', service=None):
    """(podman arguments, environment, image) of a container in a project's context: its scope
    image, mounts, caches and tools. For project services; sessions add more (sessions.py)."""
    scope = dom.projects[project]['scope']
    chain = dom.chain(scope)
    home = f'/d/projects/{project}'
    connected = dom.project_tools(project)
    for tool in connected:
        tools.ensure(dom, tool)
    t_args, t_env, t_path = tools.container_args(dom, connected)
    caches = dom.project_caches(project)
    for cache in caches:
        storage().subvolume(dom.path('caches', cache))
    ensure_identity(dom)
    env = common_env(dom, scope)
    env.update({'HOME': home, 'PATH': ':'.join([f'{home}/.local/bin', *t_path, scope_path(chain)]),
                'NPM_CONFIG_PREFIX': f'{home}/.local', 'DOMAIN_SESSION': kind,
                'DOMAIN_SCOPE': scope, 'DOMAIN_PROJECT': project, 'DOMAIN_INNER_CLEAN': '0'})
    if service:
        env['DOMAIN_SERVICE'] = service
    env.update(cache_env(dom, caches))
    env.update(t_env)
    env.update({k: str(v) for k, v in dom.projects[project].get('env', {}).items()})
    args = [*base_args(), *volume_args(mounts_for(dom, kind, project)), *t_args]
    return args, env, dom.image(scope)


def identity_container(dom, *command, stdin=None, interactive=False):
    """Run a command with the domain's identity (and nothing else) in its root scope's image:
    logging in to forge accounts, listing them."""
    import subprocess
    import sys

    from .platform import engine
    ensure_identity(dom)
    image = dom.image(dom.root_scope())
    if not engine().image_exists(image):
        raise Fail(f'image {image} not built yet; run `domain apply {dom.name}`')
    tty = interactive and sys.stdin.isatty() and sys.stdout.isatty()
    argv = engine().argv('run', '--rm', '-i', *(['-t'] if tty else []), '--pull=never',
                         '--security-opt', 'label=disable', '-v', f'{dom.path("identity")}:/d/identity:rw',
                         '--workdir', '/d/identity')
    for key, value in common_env(dom).items():
        argv += ['--env', f'{key}={value}']
    argv += [image, *command]
    if interactive:
        return subprocess.run(argv)
    return subprocess.run(argv, input=stdin, capture_output=True, text=True)
