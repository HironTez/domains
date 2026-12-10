"""`domain status DOMAIN`: what is declared, what exists, what differs."""
import builtins
import sys
import time

from . import devices, forge, hosts as hostmod, locks, reconcile, services, snapshots, tools
from .platform import storage
from .util import Fail, escape_name, escape_text


def _when(stamp):
    return time.strftime('%Y-%m-%d %H:%M', time.localtime(stamp))


def show(dom, drift_lines=5):
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(errors='backslashreplace')      # names in decl/ may not be UTF-8

    def print(*text, **kw):     # names sessions chose (paths, caches, archives) without terminal escapes
        builtins.print(*(escape_text(t) for t in text), **kw)
    print(f'domain {dom.name}' + (' (shared)' if dom.config.get('shared') else ''))
    last = dom.state('apply')
    if last:
        print(f'  last apply: {_when(last["time"])} ' + ('ok' if last['ok'] else 'FAILED'))
        if not last['ok']:
            print('    ' + escape_text(last['error'] or '').replace('\n', '\n    ')[:3000])
    for problem in dom.problems:
        print(f'  PROBLEM: {escape_name(problem)}')
    try:
        lock = dom.lock()
        ports = lock.get('ports')
        print('  ports: ' + (f'{ports[0]}-{ports[1]}' if ports else 'none (ports = [LOW, HIGH] in domain.toml)'))
        for key in locks.drift(dom):
            print(f'  NOTE: declared {key} differs from the locked value, which stays in force '
                  f'(domain relock {dom.name} --yes)')
    except Fail as exc:
        lock = {}
        print(f'  PROBLEM: {exc}')
    if not storage().snapshots:
        print(f'  note: storage {storage().name}: sessions start without snapshots')
    else:
        for kind in ('scopes', 'projects'):
            for path in sorted(dom.path(kind).iterdir()) if dom.path(kind).is_dir() else []:
                if not storage().is_subvolume(path):
                    print(f'  PROBLEM: {path} is not a Btrfs subvolume, so snapshots skip it')
    for project, meta in dom.projects.items():
        for repo in meta.get('repos', []):
            try:
                forge.repo_path(project, repo)
            except Fail as exc:
                print(f'  PROBLEM: {exc}')

    print('scopes:')
    for scope in dom.order():
        parent = dom.scopes[scope].get('parent') or dom.config.get('image', '?').split('@')[0]
        line = f'  {scope:<16} parent={parent:<14} image={reconcile.image_state(dom, scope)}'
        found = reconcile.drift(dom, scope)
        if found and any(found):
            added, changed, removed = found
            line += f'  DRIFT +{len(added)} ~{len(changed)} -{len(removed)}'
            for path in (added + changed)[:drift_lines]:
                line += f'\n      undeclared: {path}'
        print(line)

    print('projects:')
    live = dom.live_sessions()
    for project, meta in dom.projects.items():
        bound = meta['scope'] if meta['scope'] in dom.scopes else f'UNBOUND ({meta["scope"]} missing)'
        data = 'ok' if dom.path('projects', project).is_dir() else 'missing'
        count = sum(1 for s in live if f'{dom.name}/{project}' in (s.target, *s.writes))
        print(f'  {project:<22} scope={bound:<10} data={data}' + (f'  sessions={count}' if count else ''))
    for kind, declared in (('scopes', dom.scopes), ('projects', dom.projects)):
        directory = dom.path(kind)
        for path in sorted(directory.iterdir()) if directory.is_dir() else []:
            if path.name not in declared:
                print(f'  UNDECLARED {kind[:-1]} data: {escape_name(path)} (remove with `{kind[:-1]} rm`)')

    names = set(dom.caches) | ({p.name for p in dom.path('caches').iterdir()} if dom.path('caches').is_dir() else set())
    if names:
        print('caches:')
        for cache in sorted(names):
            users = dom.cache_users(cache) if cache in dom.caches else []
            note = '' if cache in dom.caches else '  UNDECLARED'
            if dom.path('caches', cache).exists() and not users:
                note += '  UNUSED (domain cache prune)'
            print(f'  {escape_name(cache):<16} users={",".join(users) or "-"}{note}')

    live_units = tools.live_units(dom)
    folder = dom.path('archive', 'tools')
    archived = sorted(p.name for p in folder.glob('*.tar.zst')) if folder.is_dir() else []
    if dom.tools or live_units or archived:
        print('tools:')
        state = dom.state('tool-units')
        for tool in sorted(set(dom.tools) | set(live_units)):
            kind = dom.tools.get(tool, {}).get('kind') or live_units.get(tool)
            users = dom.tool_users(tool) if tool in dom.tools else []
            where = 'live' if tool in live_units else (
                'archived' if tools.archive_path(dom, tool, kind).is_file() else 'not created')
            note = '' if tool in dom.tools else '  UNDECLARED'
            since = state.get(tool, {}).get('unused_since')
            if where == 'live' and not users:
                note += '  UNUSED' + (f' since {_when(since)}' if since else '') \
                    + f' (archived after {tools.TOOL_GRACE / 3600:g} h)'
            print(f'  {tool:<16} {kind:<6} {where:<11} users={",".join(users) or "-"}{note}')
        if archived:
            print('  archives: ' + ', '.join(archived))

    if dom.services:
        print('services:')
        services._print_list(dom)
        for name, why in dom.state('service-problems').items():
            if name.startswith('host '):
                print(f'  PROBLEM: {name}: {why}')
    host_state = dom.state('hosts')
    for name in lock.get('hosts', {}):
        entry = host_state.get(name)
        try:
            kind = hostmod.get(name).kind.name
        except Fail as exc:
            kind = f'? ({exc})'
        line = f'  host {name} ({kind}): '
        line += (f'last apply {_when(entry["time"])} ' + ('ok' if entry['ok'] else f'FAILED: {escape_text(entry["error"])}')) \
            if entry else 'not applied yet'
        print(line)
    for name, (host, alloc) in devices.allocations(dom).items():
        print(f'  device {name}:')
        try:
            for line in host.devices.info(host, dom, alloc):
                print(f'    {line}')
        except Fail as exc:
            print(f'    {exc}')
    shared = services.consumer_services(dom)
    if shared:
        print('  shared services reached: ' + ', '.join(f'{d}/{n}:{p}' for d, n, p in shared))

    if live:
        print('live sessions:')
        for s in live:
            print(f'  {s.name}  {s.kind}  {s.target}' + (f'  rw={",".join(s.writes)}' if s.writes else '')
                  + (f'  ports={",".join(f"{h}:{c}" for h, c in s.ports)}' if s.ports else ''))
    snaps = snapshots.listing(dom)
    print(f'snapshots: {len(snaps)}' + (f' (latest {snaps[-1]})' if snaps else '')
          + ('' if storage().snapshots else ' (storage without snapshots)'))
    return 0

