"""OCI createContainer hook, run as `python3 -I mount_check.py LOG` (platform/engine.py).

crun runs it after making the container's mounts, before pivot_root: before anything of the
image runs. Podman follows a symbolic link in the source of a bind mount, and sessions write
directories that are mount sources of other containers (an admin session can rename
/d/projects/<p> and put a link to the user's home in its place; the next session of <p> would get
the home read-write). Every bind mount whose source is under the domains root (the annotation
domain.root, which engine.Podman.argv adds) must therefore be what that source names, reached
without following a link below the root: the same file or directory as what is mounted at its
destination, reached without following a link in the image. Otherwise the container does not
start. What is checked comes from config.json, as Podman wrote it (sources as given, links
unresolved). crun does not show what a hook says: the reason also goes to the log LOG. It
imports nothing of this package: it runs on its own, for crun.
"""
import json
import os
import stat
import sys
import time

FLAGS = os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC


def walk(top, parts, what):
    """(st_dev, st_ino) of TOP/PARTS, never following a symbolic link on the way."""
    fd = os.open(top, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in parts:
            if part in ('', '.'):
                continue
            if part == '..':
                raise SystemExit(f'domain mount-check: {what}: ".." in the path')
            try:
                nxt = os.open(part, FLAGS, dir_fd=fd)
            except OSError as exc:
                raise SystemExit(f'domain mount-check: {what}: {exc.strerror}') from None
            os.close(fd)
            fd = nxt
            if stat.S_ISLNK(os.fstat(fd).st_mode):
                raise SystemExit(f'domain mount-check: {what}: {part!r} is a symbolic link')
        st = os.fstat(fd)
        return st.st_dev, st.st_ino
    finally:
        os.close(fd)


def main():
    state = json.load(sys.stdin)
    root = (state.get('annotations') or {}).get('domain.root', '')
    if not root.startswith('/'):
        raise SystemExit('domain mount-check: no domain.root annotation')
    root = os.path.normpath(root)
    bundle = state['bundle']
    with open(os.path.join(bundle, 'config.json'), encoding='utf-8') as f:
        config = json.load(f)
    rootfs = os.path.join(bundle, config['root']['path'])
    for mount in config.get('mounts') or []:
        options = mount.get('options') or []
        if mount.get('type') != 'bind' and 'bind' not in options and 'rbind' not in options:
            continue
        source = os.path.normpath(mount.get('source') or '')
        if not source.startswith('/') or os.path.commonpath([root, source]) != root:
            continue        # this tool's or the system's files: no session writes them
        dest = mount['destination']
        want = walk(root, os.path.relpath(source, root).split('/'), source)
        got = walk(rootfs, dest.split('/'), f'{dest} in the container')
        if want != got:
            raise SystemExit(f'domain mount-check: {dest}: what is mounted is not {source} '
                             '(was it replaced by a symbolic link?)')
    return 0


def said(why):
    if len(sys.argv) > 1:
        try:
            fd = os.open(sys.argv[1], os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                if os.fstat(fd).st_size > 1 << 20:
                    os.ftruncate(fd, 0)
                os.write(fd, f'{time.strftime("%Y-%m-%d %H:%M:%S")} {why}\n'.encode('utf-8', 'backslashreplace'))
            finally:
                os.close(fd)
        except OSError:
            pass
    print(why, file=sys.stderr)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except SystemExit as exc:
        if exc.code not in (None, 0):
            said(exc.code if isinstance(exc.code, str) else f'domain mount-check: exit {exc.code}')
            sys.exit(1)
        raise
    except Exception as exc:        # noqa: any error refuses the start
        said(f'domain mount-check: {type(exc).__name__}: {exc}')
        sys.exit(1)
