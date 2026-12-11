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
import errno
import os
import re
import secrets
import stat
import time
from pathlib import Path

from . import agents, config, forge, tools
from .platform import storage
from .util import (ASIDE_ADVICE, NO_SYS_ADMIN, Fail, declared_env, file_lock, head_reset_note, label_args, log,
                   make_empty_repository, pointer_ok, regular, write_decl_pointer)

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


class Refuse(Fail):
    """decl/.git can't be made the pointer to the history: no container that can write decl/
    starts (others, which can't, do), and nothing more is changed there."""


def writes_decl(kind):
    """Containers of KIND get decl/ read-write. Project, tool and service containers never do
    (tool sessions have no decl/ at all); an unknown kind counts as one that does."""
    return kind not in ('project', 'tool', 'service')


def no_git(dom):
    return f'until then do not run git in {dom.decl}'


def _history_mount(dom, kind):
    """The declarations' history, read-only at /d/decl/.git (until there is one, the empty
    decl.git.none). A container that can't write decl/ starts even when decl/.git could not be
    set up (see ensure_decl_dotgit); it gets the empty decl.git.empty then if there is no history,
    and nothing mounted there unless decl/.git is a directory (a mount would follow a link)."""
    unset = False
    try:
        ensure_decl_dotgit(dom)
    except Refuse as exc:
        if writes_decl(kind):
            raise
        log(f'warning: {dom.name}: {exc}')
        unset = True
    try:
        if unset and not _real_dir(dom.decl / '.git'):
            return []
        if has_history(dom):
            target = dom.decl_git
        else:
            target = dom.path('state', 'decl.git.empty' if unset else DECL_GIT_NONE)
            make_empty_repository(target)
    except OSError as exc:
        raise Fail(f'{dom.name}: {exc}') from None
    return [(target, '/d/decl/.git', False)]


def _real_dir(path):
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def has_history(dom):
    return regular(dom.decl_git / 'HEAD')


def make_none(dom):
    """decl.git.none: the empty repository decl/.git points at (and sessions get) until the
    history exists."""
    none = dom.path('state', DECL_GIT_NONE)
    make_empty_repository(none)
    return none


# decl/.git set aside (never read, never recorded): decl/.git.old-<time>-<hex>
OLD_DOTGIT = '.git.old-'


def ensure_decl_dotgit(dom, index=False):
    """decl/.git is the pointer to the declarations' history (until there is one, to
    decl.git.none): git run by hand in decl/ stops there, and never goes on to decl/ itself, whose
    files sessions write. INDEX: refresh its copy of the index (after a commit). Returns what it
    points at; raises Refuse if that can't be done.

    decl/.git is trusted only while it is the directory recorded at the last start: no session
    could write it since (they have the history mounted on it). Otherwise (the first start, or
    moved, deleted or replaced since) whatever is there is renamed to decl/.git.old-<time>-<hex>,
    whole (a link as a link), and never read: an older layout kept the history there, where
    sessions could plant hooks and configuration. The history then starts empty
    (reconcile.ensure_decl_git); the old one is in that directory and in the backup branch."""
    point, replaced, same = dom.decl / '.git', {}, False
    # A refresh of the index copy that could not be made (commit_decl) is made at the next start.
    stale_index = decl_git_index_stale(dom)
    try:
        with file_lock(decl_git_lock(dom)):
            same = guard_dotgit(dom)
            if not same and os.path.lexists(point):
                aside = dom.decl / f'{OLD_DOTGIT}{time.strftime("%Y%m%d-%H%M%S")}-{secrets.token_hex(3)}'
                os.rename(point, aside)         # within decl/: always possible
                log(f'{dom.name}: decl/.git is not the one this tool set up at the last start (the first start '
                    f'after the update, or it was replaced); renamed to {aside}, not used. {ASIDE_ADVICE}')
            point.mkdir(exist_ok=True)
            target = dom.decl_git if has_history(dom) else make_none(dom)
            replaced = write_decl_pointer(point, target, index=index or os.path.lexists(stale_index))
            if not pointer_ok(point, target):
                raise Fail(f'{point}: the pointer to the history could not be written')
            remember_dotgit(dom)
            stale_index.unlink(missing_ok=True)
    except Refuse:
        raise
    except Exception as exc:     # noqa: whatever it was, decl/.git may not be the pointer
        why = exc.strerror if isinstance(exc, OSError) and exc.strerror else exc
        raise Refuse(f'{why}: no session until {point} is the pointer to the history; {no_git(dom)}') from None
    # A HEAD set back while the pointer kept its history: switched by hand.
    old = replaced.get('HEAD') if same and 'commondir' not in replaced else None
    note = head_reset_note(old) if old is not None else None
    if note:
        log(f'{dom.name}: {note}')
    return target


def guard_dotgit(dom):
    """Whether decl/.git is the directory recorded at the last start (else it is new, or was
    moved, deleted or replaced on this machine since: what is there may be a session's). Refuses
    while sessions that can write decl/ run and could write decl/.git: those started by an older
    version of this tool (which did not cover it) always, the others unless it is the same."""
    point, known = dom.decl / '.git', decl_git_record(dom)
    live = dom.live_sessions(check=True)
    # Any kind, sessions or not: an older version's containers had decl/.git writable (services
    # had decl/ read-write) or could make their read-only mounts writable.
    older = sorted({x.name for x in live if not x.covered} | set(dom.uncovered_containers(check=True)))
    if older:
        raise Refuse(f'sessions started by an older version of this tool run ({", ".join(older)}): they '
                     f'could write {point}. Stop them, then start a session again; {no_git(dom)}')
    writers = [x for x in live if writes_decl(x.kind)]
    try:
        was = known.read_text(encoding='utf-8').strip()
    except FileNotFoundError:
        was = None
    if was is not None and same_dotgit(was, dotgit_id(point)):
        return True
    if writers:
        names = [x.name for x in writers]
        raise Refuse(f'{point} is not the one set up at the last start, and sessions that can write decl/ '
                     f'run ({", ".join(names)}): they may have written it. Stop them, then start a '
                     f'session again; {no_git(dom)}')
    return False


DECL_GIT_NONE = 'decl.git.none'


def decl_git_lock(dom):
    """Held while the history or decl/.git is set up."""
    return dom.path('state', 'decl.git.lock')


def decl_git_fresh(dom):
    """Where a history is made, renamed decl.git when complete."""
    return dom.path('state', 'decl.git.new')


def decl_git_record(dom):
    """decl/.git's identity at the last start that set it up."""
    return dom.path('state', 'decl.git.dotgit')


def decl_git_index_stale(dom):
    """Marks a refresh of decl/.git's copy of the index that could not be made after a commit."""
    return dom.path('state', 'decl.git.index-stale')


# decl/.git's own token (random, made at its first start); git never reads it
DOTGIT_TOKEN = '.domains-id'


def dotgit_id(point, make=False):
    """decl/.git's identity: its file system's id (unlike st_dev, the same after a reboot on
    btrfs), its inode number and its token. The token tells a directory made in its place apart
    where the file system gives the same inode number again (ext4, xfs); with MAKE, one is made if
    missing. None if it is not a directory."""
    try:
        fd = os.open(point, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0))
    except (FileNotFoundError, NotADirectoryError, OSError) as exc:
        if isinstance(exc, (FileNotFoundError, NotADirectoryError)) or exc.errno == errno.ELOOP:
            return None
        raise
    try:
        st = os.fstat(fd)
        return f'{os.fstatvfs(fd).f_fsid}:{st.st_ino}:{_dotgit_token(fd, make)}'
    finally:
        os.close(fd)


def _dotgit_token(dir_fd, make):
    try:
        fd = os.open(DOTGIT_TOKEN, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0), dir_fd=dir_fd)
    except FileNotFoundError:
        if not make:
            return ''
        token = secrets.token_hex(16)
        fd = os.open(DOTGIT_TOKEN, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW |
                     getattr(os, 'O_CLOEXEC', 0), 0o644, dir_fd=dir_fd)
        with open(fd, 'w', encoding='ascii') as f:
            f.write(f'{token}\n')
        return token
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return ''
        raise
    with open(fd, 'rb') as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            return ''
        token = f.read(64).decode('ascii', 'replace').strip()
    return token if re.fullmatch(r'[0-9a-f]{32}', token) else ''


def same_dotgit(was, now):
    """Whether the recorded identity WAS is decl/.git's identity NOW. A record of an older version
    (no token) matches on file system and inode once; the next start records the token."""
    if now is None:
        return False
    if was.count(':') == 1:
        return now.rpartition(':')[0] == was
    return bool(now.rpartition(':')[2]) and was == now


def remember_dotgit(dom):
    """Record decl/.git's identity for the next start (an error propagates: unrecorded, the next
    start would not trust it)."""
    known = decl_git_record(dom)
    now = dotgit_id(dom.decl / '.git', make=True)
    if now is None:
        raise Fail(f'{dom.decl / ".git"} is not a directory')
    if known.is_file() and known.read_text(encoding='utf-8').strip() == now:
        return
    tmp = known.with_name(known.name + '.new')
    try:
        tmp.write_text(f'{now}\n', encoding='utf-8')
        tmp.replace(known)
    finally:
        tmp.unlink(missing_ok=True)


def mounts_for(dom, kind, project=None, writes=()):
    """(source, target, writable) of one session kind. `writes`: other projects a project
    session also gets read-write (--rw)."""
    d = dom.data
    m = [(dom.decl, '/d/decl', writes_decl(kind)),
         *_history_mount(dom, kind),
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
        env.update(declared_env(dom.caches[cache].get('env'), f'cache {cache}'))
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
    env.update(declared_env(dom.projects[project].get('env'), f'project {project}'))
    args = [*base_args(), *volume_args(mounts_for(dom, kind, project)), *t_args]
    return args, env, dom.image(scope)


def identity_container(dom, *command, stdin=None, interactive=False):
    """Run a command with the domain's identity (and nothing else) in its root scope's image:
    logging in to forge accounts, listing them."""
    import subprocess
    import sys

    from .platform import engine
    from .platform.engine import refusals
    ensure_identity(dom)
    image = dom.image(dom.root_scope())
    if not engine().image_exists(image):
        raise Fail(f'image {image} not built yet; run `domain apply {dom.name}`')
    tty = interactive and sys.stdin.isatty() and sys.stdout.isatty()
    argv = engine().argv('run', '--rm', '-i', *(['-t'] if tty else []), '--pull=never',
                         '--security-opt', 'label=disable', *NO_SYS_ADMIN, *label_args(dom.name),
                         '-v', f'{dom.path("identity")}:/d/identity:rw',
                         '--workdir', '/d/identity')
    for key, value in common_env(dom).items():
        argv += ['--env', f'{key}={value}']
    argv += [image, *command]
    with refusals(argv):
        if interactive:
            return subprocess.run(argv)
        return subprocess.run(argv, input=stdin, capture_output=True, text=True)
