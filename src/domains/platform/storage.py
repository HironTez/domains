"""Storage backends: data directories, snapshots and rollbacks.

Btrfs (the default where it is available) makes every scope, project, cache and volume tool a
subvolume, so a session start can snapshot them in an instant. Plain directories work everywhere
but have no snapshots: rollbacks then aren't available, which `domain status` says.

Other copy-on-write filesystems (ZFS datasets, APFS clones) fit the same four methods.
"""
import os
import subprocess

from .. import config
from ..util import log, run


def _engine():
    from .engine import engine
    return engine()


class Plain:
    name = 'plain'
    snapshots = False

    def subvolume(self, path):
        path.mkdir(parents=True, exist_ok=True)

    def is_subvolume(self, path):
        return False

    def snapshot(self, source, target):
        """Read-only snapshot of `source` at `target`; False if this backend can't."""
        return False

    def restore(self, source, target):
        run(['cp', '-a', '--reflink=auto', str(source), str(target)])

    def remove_tree(self, path):
        """Delete a data tree, including files owned by sub-UIDs (nested containers)."""
        if not path.exists() and not path.is_symlink():
            return
        # Inside the engine's user namespace the user can also delete files owned by sub-UIDs.
        _engine().unshare('rm', '-rf', str(path))


class Btrfs(Plain):
    name = 'btrfs'
    snapshots = True

    def subvolume(self, path):
        if path.exists():
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        result = run(['btrfs', 'subvolume', 'create', str(path)], check=False, capture_output=True, text=True)
        if result.returncode:   # e.g. another filesystem mounted below the root: a directory then
            path.mkdir()

    def is_subvolume(self, path):
        try:
            return path.stat().st_ino == 256
        except FileNotFoundError:
            return False

    def snapshot(self, source, target):
        # Plain directories are skipped with a warning: a copy (even with reflinks) duplicates
        # all their metadata, once per snapshot; with a big tool in every session snapshot that
        # fills a filesystem's metadata within days.
        if not self.is_subvolume(source):
            log(f'warning: {source} is not a Btrfs subvolume, so it is left out of this snapshot; '
                f'convert it (see `domain status`)')
            return False
        target.parent.mkdir(parents=True, exist_ok=True)
        run(['btrfs', 'subvolume', 'snapshot', '-r', str(source), str(target)], capture_output=True)
        return True

    def restore(self, source, target):
        if self.is_subvolume(source):
            run(['btrfs', 'subvolume', 'snapshot', str(source), str(target)], capture_output=True)
        else:
            super().restore(source, target)

    def remove_tree(self, path):
        if not path.exists() and not path.is_symlink():
            return
        for found in [path, *path.rglob('*')] if path.is_dir() else [path]:
            try:   # read-only snapshots must be made writable before anything in them goes
                if found.is_dir() and not found.is_symlink() and found.stat().st_ino == 256:
                    run(['btrfs', 'property', 'set', str(found), 'ro', 'false'], check=False, capture_output=True)
            except OSError:
                pass
        super().remove_tree(path)


def _is_btrfs(path):
    probe = path
    while not probe.exists():
        probe = probe.parent
    try:
        out = subprocess.run(['stat', '-f', '-c', '%T', str(probe)], capture_output=True, text=True).stdout
    except OSError:
        return False
    return out.strip() == 'btrfs' and bool(_which('btrfs'))


def _which(name):
    return any(os.access(os.path.join(d, name), os.X_OK) for d in os.environ.get('PATH', '').split(':') if d)


_backend = None


def storage():
    global _backend
    if _backend is None:
        conf = config.get()
        kind = conf.storage
        if kind == 'auto':
            kind = 'btrfs' if _is_btrfs(conf.root) else 'plain'
        _backend = Btrfs() if kind == 'btrfs' else Plain()
    return _backend


def reset():
    global _backend
    _backend = None
