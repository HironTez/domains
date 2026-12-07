"""Small helpers shared by every module: errors, logging, subprocesses, locks, names, ports."""
import contextlib
import hashlib
import json
import os
import re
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
SECRET_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')     # an environment variable
PORT_SPEC = re.compile(r'(\d{1,5}):(\d{1,5})')          # "HOST:CONTAINER"


class Fail(Exception):
    """An error for the user: printed as `prog: message`, exit code 1."""


def log(message):
    print(message, file=sys.stderr, flush=True)


def run(argv, check=True, **kwargs):
    return subprocess.run(argv, check=check, **kwargs)


def sha(*parts):
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part if isinstance(part, bytes) else str(part).encode())
        digest.update(b'\0')
    return digest.hexdigest()[:20]


def tree_bytes(directory, skip=()):
    """Every file under `directory` (path + content) as one byte string, for content hashes."""
    if not directory.is_dir():
        return b''
    return b''.join(p.relative_to(directory).as_posix().encode() + b'\0' + p.read_bytes()
                    for p in sorted(directory.rglob('*')) if p.is_file() and p.name not in skip)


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
    with open(path, 'a') as stream:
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
        with os.fdopen(fd, 'w') as stream:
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
        stat = Path(f'/proc/{pid}/stat').read_text()
        return stat[stat.rindex(')') + 2:].split()[19]
    except (OSError, ValueError, IndexError):
        return None


def stamp():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def env_file_names(path):
    """Variable names set in an env file (values are not returned)."""
    if not path.is_file():
        return []
    return [line.partition('=')[0] for line in path.read_text().splitlines()
            if '=' in line and not line.lstrip().startswith('#')]


def update_env_file(path, key, value):
    """Set KEY (value) or remove it (None) in an env file; atomic, mode 0600, under a lock."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with file_lock(path.parent / '.secrets.lock'):
        lines = path.read_text().splitlines() if path.is_file() else []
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
