"""Snapshots of a domain's data, taken when sessions start; rollbacks; /d/tmp cleanup.

data/snapshots/<stamp>-<reason>/{scopes,projects,tools}/<name>: read-only snapshots (Btrfs) of
what a session could change. Plain storage takes none (`domain status` says so).
"""
import os
import time

from .platform import engine, storage
from .util import Fail, label_args, log

SNAPSHOT_RETENTION_DAYS = float(os.environ.get('DOMAIN_SNAPSHOT_DAYS', 2))
# /d/tmp: one folder per domain, writable in all of its sessions, for handing files from one
# session to another. Top-level entries go once nothing in them changed for this long.
SHARED_TMP_DAYS = float(os.environ.get('DOMAIN_SHARED_TMP_DAYS', 7))
STAMP = '%Y%m%dT%H%M%S'


def take(dom, reason, scopes=None, projects=True, tools=None):
    """Snapshot scopes, projects and volume tools; returns the snapshot's name, or None."""
    if not storage().snapshots:
        return None
    stamp, n = time.strftime(STAMP), 1
    while True:     # unique: two sessions of one target can start within the same second
        ident = f'{stamp}-{reason}' + (f'-{n}' if n > 1 else '')
        base = dom.path('snapshots', ident)
        try:
            base.mkdir(parents=True)
            break
        except FileExistsError:
            n += 1
    if tools is None:
        tools = [p.name for p in dom.path('tools').iterdir()] if dom.path('tools').is_dir() else []
    for t in tools:
        if dom.path('tools', t).is_dir():
            storage().snapshot(dom.path('tools', t), base / 'tools' / t)
    for s in (scopes if scopes is not None else dom.scopes):
        if dom.path('scopes', s).is_dir():
            storage().snapshot(dom.path('scopes', s), base / 'scopes' / s)
    if projects:
        for p in (projects if isinstance(projects, list) else dom.projects):
            if dom.path('projects', p).is_dir():
                storage().snapshot(dom.path('projects', p), base / 'projects' / p)
    return ident


def listing(dom):
    root = dom.path('snapshots')
    return sorted(p.name for p in root.iterdir()) if root.is_dir() else []


def prune(dom, days=SNAPSHOT_RETENTION_DAYS):
    cutoff = time.time() - days * 86400
    for ident in listing(dom):
        try:
            stamp = time.mktime(time.strptime(ident[:15], STAMP))
        except ValueError:
            continue
        if stamp < cutoff:
            log(f'{dom.name}: pruning snapshot {ident}')
            storage().remove_tree(dom.path('snapshots', ident))


def restore(dom, kind, name, ident):
    """Put a snapshot of scopes/<name> or projects/<name> back; the current state is kept as a
    snapshot `<now>-before-rollback`."""
    source = dom.path('snapshots', ident, kind, name)
    if not source.exists():
        raise Fail(f'snapshot {ident} has no {kind[:-1]} {name}')
    live = dom.path(kind, name)
    if live.exists():
        keep = dom.path('snapshots', time.strftime(STAMP) + '-before-rollback', kind, name)
        keep.parent.mkdir(parents=True, exist_ok=True)
        live.rename(keep)
        log(f'previous state kept as snapshot {keep.parent.parent.name}')
    storage().restore(source, live)


def prune_shared_tmp(dom, days=SHARED_TMP_DAYS):
    """Delete top-level entries of the domain's /d/tmp in which nothing changed for `days`.

    Sessions write this folder, so it is cleaned in a throwaway container that mounts only it:
    on this machine, a symlink swapped in during the walk could point the deletion anywhere in
    the user's files. At most once an hour, and only when the folder isn't empty."""
    root = dom.path('tmp')
    try:
        if not any(root.iterdir()):
            return
    except FileNotFoundError:
        return
    stamp = dom.path('state', 'tmp-prune')
    if stamp.exists() and time.time() - stamp.stat().st_mtime < 3600:
        return
    try:
        image = dom.image(dom.root_scope())
    except Fail:
        image = None
    if not image or not engine().image_exists(image):
        log(f'{dom.name}: /d/tmp not pruned: no root scope image')
        return
    minutes = int(days * 1440)
    script = ('for e in /t/* /t/.[!.]* /t/..?*; do [ -e "$e" ] || [ -L "$e" ] || continue; '
              f'[ -n "$(find "$e" -mmin -{minutes} -print -quit 2>/dev/null)" ] && continue; '
              'echo "$e"; rm -rf -- "$e"; done')
    result = engine()('run', '--rm', '--pull=never', '--network=none', '--read-only', *label_args(dom.name),
                      '--cap-drop=all', '--cap-add=DAC_OVERRIDE,FOWNER',
                      '--security-opt', 'label=disable', '--security-opt', 'no-new-privileges',
                      '-v', f'{root}:/t', image, 'sh', '-c', script, check=False)
    for line in result.stdout.splitlines():
        log(f'{dom.name}: /d/tmp: deleted {line.removeprefix("/t/")} (unchanged for {days:g} days)')
    if result.returncode:
        log(f'{dom.name}: /d/tmp prune failed: {result.stderr.strip()[-500:]}')
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.touch()
