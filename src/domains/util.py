"""Small helpers shared by every module: errors, logging, subprocesses, locks, names, ports."""
import contextlib
import errno
import hashlib
import json
import os
import re
import secrets as _secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

NAME = re.compile(r'[a-z0-9][a-z0-9._-]{0,62}')
# Domain names have no dot: machine-wide names join a domain and a child with one
# (domain-svc-DOMAIN.SERVICE), which keeps `a` + `b-c` apart from `a-b` + `c`.
DOMAIN = re.compile(r'[a-z0-9][a-z0-9_-]{0,62}')
ENV_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
# An environment variable, not one of the launcher's (DOMAIN, DOMAIN_*: session-init trusts them).
SECRET_NAME = re.compile(r'(?!DOMAIN(?:_|$))[A-Za-z_][A-Za-z0-9_]*')
PORT_SPEC = re.compile(r'(\d{1,5}):(\d{1,5})')          # "HOST:CONTAINER"


class Fail(Exception):
    """An error for the user: printed as `prog: message`, exit code 1."""


# Control characters (but line breaks and tabs) as escapes: names a session chose are shown, and an
# escape sequence among them could rewrite what the terminal shows.
_CONTROLS = {c: f'\\x{c:02x}' for c in (*range(0x20), 0x7f, *range(0x80, 0xa0)) if c not in (0x09, 0x0a)}


# ... and in names a session chose, line breaks and tabs too: one could forge a line of the log.
_CONTROLS_NAME = {**_CONTROLS, 0x09: '\\x09', 0x0a: '\\x0a'}


def escape_name(name):
    """NAME (a file name or path a session may have chosen, or what git said about one) as it can
    be shown in one line: control characters, line breaks and tabs as \\xNN, and bytes that are not
    UTF-8 as \\udcNN, so that any stream or file can take it."""
    return _encodable(name).translate(_CONTROLS_NAME)


def escape_text(text):
    """TEXT (a message, which may span lines) with control characters as \\xNN, but line breaks
    and tabs kept, and bytes that are not UTF-8 as \\udcNN: as log() shows it."""
    return _encodable(text).translate(_CONTROLS)


def _encodable(text):
    return str(text).encode('utf-8', 'backslashreplace').decode()


def log(message):
    """Show MESSAGE on stderr. Every shown text is escaped here (escape_text()); names a session
    chose go through escape_name() where they are formatted."""
    print(escape_text(message), file=sys.stderr, flush=True)


RESERVED_ENV = re.compile(r'DOMAIN(_.*)?')


# The labels by which this tool tells its containers apart. Every container it starts sets each
# of them, empty where it does not apply: a container also carries its image's labels, which a
# scope's Containerfile (writable from sessions) could set, and the container's own win.
# DECL_COVER: started by a version that mounts the history over decl/.git (older ones let
# sessions that can write decl/ write decl/.git too).
DECL_COVER = 'domain.decl-cover'
OWN_LABELS = ('domain.session', 'domain.kind', 'domain.target', 'domain.writes', 'domain.ports',
              'domain.launcher', 'domain.service', DECL_COVER)


def label_args(domain, labels=None):
    """--label options for a container of DOMAIN: LABELS ({key: value}, keys of OWN_LABELS), the
    other keys of OWN_LABELS empty, but DECL_COVER: every container this version starts covers
    decl/.git (or has no decl/ at all); one without it was started by an older version."""
    labels = {DECL_COVER: '1', **(labels or {})}
    if not set(labels) <= set(OWN_LABELS):
        raise ValueError(f'not labels of this tool: {sorted(set(labels) - set(OWN_LABELS))}')
    out = ['--label', f'domain.domain={domain}']
    for key in OWN_LABELS:
        out += ['--label', f'{key}={labels.get(key, "")}']
    return out


# What sessions may have written: their configuration and hooks run commands for git.
ASIDE_ADVICE = 'Copy files from there if you need them; do not run git in it'
STALE = '.stale-'       # could not be moved out


def rename_stale(dir_fd, name, prefix=STALE):
    """Rename NAME in DIR_FD to <PREFIX>NAME-<hex>, a name git never reads (a rename within one
    directory needs no permission on what is renamed). Returns the new name."""
    new = f'{prefix}{os.fsdecode(os.fsencode(name)[:200])}-{_secrets.token_hex(4)}'     # within NAME_MAX
    os.rename(name, new, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    return new


COPY_ENTRY = 4096


def declared_env(env, where):
    """A declared environment (scope, cache, tool, project) as strings, without the names the
    launcher sets (DOMAIN, DOMAIN_*): session-init trusts those. Names must be plain variable
    names (`--env A=B=C` would set A)."""
    out = {}
    for key, value in (env or {}).items():
        if RESERVED_ENV.fullmatch(str(key)):
            log(f'{where}: env {key} ignored (DOMAIN and DOMAIN_* are set by the launcher)')
        elif not ENV_NAME.fullmatch(str(key)):
            log(f'{where}: env {key!r} ignored (not a variable name)')
        else:
            out[str(key)] = str(value)
    return out


def run(argv, check=True, **kwargs):
    return subprocess.run(argv, check=check, **kwargs)


def sha(*parts):
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part if isinstance(part, bytes) else str(part).encode())
        digest.update(b'\0')
    return digest.hexdigest()[:20]


# ---- what sessions write: read without following a link, bounded ---------------------------
# Sessions write decl/ and data/ of their domain. A link there could name any file of this
# machine (another domain's declarations, the user's keys), a FIFO would block the reader. Files
# there are read through open_below_root: no symbolic link anywhere below the domains root.
NOFOLLOW = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC
DECL_LIMIT = 1 << 20      # a declaration file is a few lines
TREE_LIMIT = 1 << 30      # a build context, or the files a hash covers


def open_below_root(path, flags=NOFOLLOW):
    """An fd of PATH, opened with FLAGS, never following a symbolic link below the domains root.
    OSError as os.open raises it (ELOOP: a link on the way)."""
    from . import config
    top = os.path.abspath(config.get().root)
    path = Path(os.path.abspath(path))
    try:
        parts = path.relative_to(top).parts
    except ValueError:
        return os.open(path, flags)
    fd = os.open(top, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in parts[:-1]:
            nxt = os.open(part, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = nxt
            if stat.S_ISLNK(os.fstat(fd).st_mode):
                raise OSError(errno.ELOOP, 'a symbolic link', part)
        if not parts:
            return os.open('.', flags, dir_fd=fd)
        try:
            return os.open(parts[-1], flags, dir_fd=fd)
        except NotADirectoryError:      # O_NOFOLLOW | O_DIRECTORY on a link
            if stat.S_ISLNK(os.stat(parts[-1], dir_fd=fd, follow_symlinks=False).st_mode):
                raise OSError(errno.ELOOP, 'a symbolic link', parts[-1]) from None
            raise
    finally:
        os.close(fd)


def _why(exc):
    return 'a symbolic link on the way' if exc.errno == errno.ELOOP else exc.strerror or str(exc)


def _read_fd(fd, limit, shown):
    chunks, size = [], 0
    while size <= limit:
        chunk = os.read(fd, limit + 1 - size)
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    if size > limit:
        raise Fail(f'{shown}: larger than {limit >> 20} MiB')
    return b''.join(chunks)


def decl_bytes(path):
    """PATH's bytes, if it is a regular file of at most DECL_LIMIT, read through open_below_root
    (never through a link, never blocking on a FIFO), else Fail naming it."""
    try:
        fd = open_below_root(path)
    except OSError as exc:
        raise Fail(f'{escape_name(path)}: {_why(exc)}') from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Fail(f'{escape_name(path)}: not a regular file')
        return _read_fd(fd, DECL_LIMIT, escape_name(path))
    except OSError as exc:
        raise Fail(f'{escape_name(path)}: {exc.strerror or exc}') from None
    finally:
        os.close(fd)


def decl_files(directory, skip=()):
    """(relative path, bytes) of each regular file under DIRECTORY, in the order rglob sorts,
    reached as decl_bytes reaches a file: symbolic links, FIFOs and other entries are left out,
    never followed or opened for reading. Nothing if DIRECTORY does not exist. Names in SKIP are
    left out at any level. More than TREE_LIMIT bytes in all (each entry counting at least
    COPY_ENTRY), or more than 32 levels: Fail."""
    try:
        fd = open_below_root(directory, NOFOLLOW | os.O_DIRECTORY)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise Fail(f'{escape_name(directory)}: {_why(exc)}') from None
    try:
        yield from _files_at(fd, '', directory, set(skip), [TREE_LIMIT], 0)
    finally:
        os.close(fd)


def _files_at(dir_fd, prefix, top, skip, budget, depth):
    if depth > 32:
        raise Fail(f'{escape_name(top)}/{escape_name(prefix)}: nested too deeply')
    with os.scandir(dir_fd) as entries:
        names = sorted(e.name for e in entries)
    for name in names:
        if name in skip:
            continue
        rel = prefix + name
        try:
            fd = os.open(name, NOFOLLOW, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                continue            # a symbolic link: left out
            raise Fail(f'{escape_name(top)}/{escape_name(rel)}: {exc.strerror}') from None
        try:
            st = os.fstat(fd)
            budget[0] -= max(st.st_size if stat.S_ISREG(st.st_mode) else 0, COPY_ENTRY)
            if budget[0] < 0:
                raise Fail(f'{escape_name(top)}: more than {TREE_LIMIT >> 20} MiB')
            if stat.S_ISDIR(st.st_mode):
                yield from _files_at(fd, rel + '/', top, skip, budget, depth + 1)
            elif stat.S_ISREG(st.st_mode):
                yield rel, _read_fd(fd, st.st_size, f'{escape_name(top)}/{escape_name(rel)}')
        except OSError as exc:
            raise Fail(f'{escape_name(top)}/{escape_name(rel)}: {exc.strerror}') from None
        finally:
            os.close(fd)


def tree_sha(first, directory, skip=()):
    """sha(FIRST, the files under DIRECTORY as path NUL content, concatenated): the hash the
    rglob-based one gave for the same files (nothing is rebuilt), streamed."""
    digest = hashlib.sha256()
    digest.update(first if isinstance(first, bytes) else str(first).encode())
    digest.update(b'\0')
    for rel, data in decl_files(directory, skip):
        digest.update(rel.encode('utf-8', 'surrogateescape') + b'\0' + data)
    digest.update(b'\0')
    return digest.hexdigest()[:20]


def copy_decl_tree(directory, into):
    """The regular files under DIRECTORY (decl_files) as a fresh tree at INTO: a build context no
    session can swap for another directory while the engine reads it."""
    into.mkdir(exist_ok=True)
    for rel, data in decl_files(directory):
        target = into / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def name_ok(kind, value):
    pattern = DOMAIN if kind == 'domain' else NAME
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise Fail(f'invalid {kind} name: {value!r}' + (' (a-z, 0-9, _ and -)' if kind == 'domain' else ''))
    return value


def split_target(target, need_child=False):
    """'DOMAIN' or 'DOMAIN/NAME' -> (domain, name or None)."""
    domain, _, child = (target or '').partition('/')
    name_ok('domain', domain)
    if child:
        name_ok('name', child)
    elif need_child:
        raise Fail(f'expected DOMAIN/NAME, got {target!r}')
    return domain, child or None


def parse_ports(what, entries, low, high):
    """Port entries: 28742 (same port inside) or "28742:8742" (HOST:CONTAINER, as in Docker).
    HOST must lie in the domain's range [low, high]. Returns [(host, container)]."""
    publish = []
    for entry in entries:
        m = PORT_SPEC.fullmatch(entry) if isinstance(entry, str) else None
        if isinstance(entry, int) and not isinstance(entry, bool):
            host = cont = entry
        elif m:
            host, cont = int(m[1]), int(m[2])
        else:
            raise Fail(f'{what}: port {entry!r} is not PORT or "HOST_PORT:CONTAINER_PORT"')
        if not low <= host <= high:
            raise Fail(f'{what}: port {host} outside the domain range {low}-{high}')
        if not 1 <= cont <= 65535:
            raise Fail(f'{what}: container port {cont} out of range')
        publish.append((host, cont))
    hosts = [h for h, _ in publish]
    if len(set(hosts)) != len(hosts):
        raise Fail(f'{what}: a host port is listed twice')
    return publish


def string_list(what, value, allow_empty=True):
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value) \
            or (not allow_empty and not value):
        raise Fail(f'{what} must be a {"" if allow_empty else "non-empty "}list of strings')
    return list(value)


_held_locks = {}    # (path, thread) -> [open file, depth]


@contextlib.contextmanager
def file_lock(path, waiting=None):
    """Exclusive flock on `path` across processes; re-entrant within a thread (flock itself is
    not: a second open() of the same file in one process would wait for the first).
    `waiting` is logged if another process holds the lock for more than a moment."""
    import fcntl
    key = (str(path), threading.get_ident())
    if key in _held_locks:
        _held_locks[key][1] += 1
        try:
            yield
        finally:
            _held_locks[key][1] -= 1
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'a', encoding='utf-8') as stream:
        deadline = time.monotonic() + 2
        while True:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() < deadline:
                    time.sleep(0.05)
                    continue
                if waiting:
                    log(waiting)
                fcntl.flock(stream, fcntl.LOCK_EX)
                break
        _held_locks[key] = [stream, 1]
        try:
            yield
        finally:
            del _held_locks[key]


def write_atomic(path, text, mode=0o644):
    """Replace `path` with `text` in one step (a temp file per writer, then rename)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.', suffix='.tmp')
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:   # whatever the locale: names may be anything
            stream.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_json(path, value, mode=0o644):
    write_atomic(path, json.dumps(value, indent=1, sort_keys=True), mode)


def proc_start(pid):
    """Start time of a process (to tell a live launcher from a reused PID), or None."""
    try:
        stat = Path(f'/proc/{pid}/stat').read_text(encoding='utf-8')
        return stat[stat.rindex(')') + 2:].split()[19]
    except (OSError, ValueError, IndexError):
        return None


def stamp():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def env_file_names(path):
    """Variable names set in an env file (values are not returned)."""
    if not path.is_file():
        return []
    return [line.partition('=')[0] for line in path.read_text(encoding='utf-8').splitlines()
            if '=' in line and not line.lstrip().startswith('#')]


@contextlib.contextmanager
def build_copy(dom, directory):
    """A copy of DIRECTORY's regular files (copy_decl_tree: no link a session placed is followed)
    in data/state, which no session sees: the context the engine builds from."""
    dom.path('state').mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.build-', dir=dom.path('state')) as tmp:
        ctx = Path(tmp) / 'ctx'
        copy_decl_tree(directory, ctx)
        yield ctx


def read_decl(path):
    """A declaration file's text (decl_bytes). Sessions write decl/, so a file that can't be read
    or is not UTF-8 is a Fail naming it, as one that doesn't parse: never an error that stops
    other domains."""
    try:
        return decl_bytes(path).decode('utf-8')
    except UnicodeDecodeError as exc:
        raise Fail(f'{escape_name(path)}: not UTF-8 text (byte {exc.start})') from None


def read_toml(path):
    """A declaration file parsed (read_decl): one that is not TOML this tool reads (a syntax
    error, deep nesting, an integer too large to show) is a Fail naming it."""
    import tomllib
    text = read_decl(path)
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise Fail(f'{escape_name(path)}: {exc}') from None
    except (RecursionError, ValueError, MemoryError) as exc:    # nesting, a huge integer
        raise Fail(f'{escape_name(path)}: not TOML this tool reads ({type(exc).__name__})') from None


def update_env_file(path, key, value):
    """Set KEY (value) or remove it (None) in an env file; atomic, mode 0600, under a lock."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with file_lock(path.parent / '.secrets.lock'):
        lines = path.read_text(encoding='utf-8').splitlines() if path.is_file() else []
        lines = [line for line in lines if line.partition('=')[0] != key]
        if value is not None:
            lines.append(f'{key}={value}')
        write_atomic(path, ''.join(line + '\n' for line in lines), 0o600)


def login_name():
    """The user running this process ($USER is unset in some service and container contexts)."""
    import pwd
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return os.environ.get('USER') or str(os.getuid())


# Every container the tool starts: never CAP_SYS_ADMIN, even if containers.conf adds it (with it,
# its read-only mounts could be remounted read-write; nested sessions get it one level down).
NO_SYS_ADMIN = ('--cap-drop', 'SYS_ADMIN')


# On this machine, decl/.git holds HEAD and commondir, which make it a git directory sharing the
# history's objects, refs and configuration, plus a copy of the history's index (an index is per
# work tree: without one `git status` by hand shows everything deleted). Git run by hand in decl/
# stops there; without a working pointer it would go on and take decl/ itself for a bare
# repository, whose HEAD, refs and config sessions can write. Sessions see the history (or an
# empty repository) mounted over it. The directory itself is never replaced: sessions have their
# mount on it, and a new directory there would be theirs to write, uncovered.
def _commondir(point, gitdir):
    return os.path.relpath(gitdir, point) + '\n'


DEFAULT_HEAD = 'ref: refs/heads/main\n'
HEAD_PATTERN = re.compile(r'ref: refs/heads/[A-Za-z0-9._/-]+|[0-9a-f]{40}|[0-9a-f]{64}')


def head_of(gitdir):
    """GITDIR's HEAD (with its newline) if it names a branch or a commit plainly, else DEFAULT_HEAD."""
    head = (Path(gitdir) / 'HEAD').read_bytes().decode('ascii', 'replace').strip()
    return head + '\n' if HEAD_PATTERN.fullmatch(head) and '..' not in head else DEFAULT_HEAD


def remove(path, strict=True):
    """Remove PATH (a link as a link). STRICT: errors other than its absence propagate."""
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError:
        if strict:
            raise


def decl_pointer_files(point, gitdir):
    return {'commondir': _commondir(point, gitdir).encode(), 'HEAD': head_of(gitdir).encode()}


def write_decl_pointer(point, gitdir, index=False):
    """POINT (an existing directory, never a link) becomes the pointer to GITDIR. The copy of the
    index is refreshed with INDEX (after a commit); otherwise only a missing one is copied, so
    that what was staged there by hand stays. Returns {name: what it held} for the files it
    changed."""
    fd = os.open(point, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0))
    try:
        files = decl_pointer_files(point, gitdir)
        src = Path(gitdir) / 'index'
        if src.is_file() and not src.is_symlink() and (index or _read_at(fd, 'index') is None):
            files['index'] = src.read_bytes()
        replaced = {}
        for name, data in files.items():
            was = _read_at(fd, name)
            if was != data:
                _write_at(fd, name, data)
                replaced[name] = was
    finally:
        os.close(fd)
    return replaced


def _read_at(dir_fd, name):
    """NAME's bytes if it is a regular file in DIR_FD, else None."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0), dir_fd=dir_fd)
    except OSError:
        return None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        return None
    with open(fd, 'rb') as f:
        return f.read()


def _write_at(dir_fd, name, data):
    """Replace NAME in DIR_FD with a file holding DATA, at once (whatever NAME was before)."""
    tmp = f'.{name}.{_secrets.token_hex(4)}'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0),
                 0o644, dir_fd=dir_fd)
    try:
        with open(fd, 'wb') as f:
            f.write(data)
        try:
            if stat.S_ISDIR(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode):
                stale = rename_stale(dir_fd, name)      # never walked: it may hold millions
                log(f'decl/.git/{name} was a directory; renamed to {stale}, which git never reads: '
                    f'remove it by hand. {ASIDE_ADVICE}')
        except FileNotFoundError:
            pass
        os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=dir_fd)
        except OSError:
            pass
        raise


def pointer_ok(point, gitdir):
    """POINT's own HEAD and commondir (regular files, read without following links) are the
    pointer to GITDIR: git by hand stops there. Anything else there, and git may go on to decl/."""
    try:
        fd = os.open(point, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0))
    except OSError:
        return False
    try:
        want = decl_pointer_files(point, gitdir)
        return all(_read_at(fd, name) == want[name] for name in ('HEAD', 'commondir'))
    except OSError:
        return False
    finally:
        os.close(fd)


def regular(path):
    """PATH is a regular file (a link is not followed). Other errors than its absence propagate:
    what is decided on them would be decided for good."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def head_reset_note(old):
    """What to say when the pointer's HEAD (OLD: its bytes before) was set back, or None."""
    if old and re.fullmatch(rb'(ref: refs/heads/[A-Za-z0-9._/-]+|[0-9a-f]{40}|[0-9a-f]{64})\n', old):
        was = old.decode().strip().removeprefix('ref: ')
        return (f"decl/.git/HEAD was {was}; set back to the history's "
                f'(`git branch <name> {was}` in decl/ keeps a commit made there)')
    return None


def make_empty_repository(path):
    """A git directory with no commits (HEAD, objects/, refs/), made without git."""
    for sub in ('objects', 'refs'):
        (path / sub).mkdir(parents=True, exist_ok=True)
    if not (path / 'HEAD').is_file():
        (path / 'HEAD').write_text(DEFAULT_HEAD, encoding='utf-8')
