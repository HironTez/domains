"""Setting up this machine and domains: install, init, doctor, migrate, hosts.

    domain install          commands in bin_dir, the reconciler and the timers, shell completion
    domain uninstall        removes what install added (domains and their data stay)
    domain init DOMAIN      a new domain: decl/ with a base scope, a free port range
    domain doctor           checks this machine, the configuration, every domain and host
    domain migrate DOMAIN   an older layout ([phone] in domain.toml) to schema 1
    domain relock DOMAIN    adopt changed ports or allocations (see locks.py)
    domain host ...         list | add NAME KIND [KEY=VALUE]... | setup NAME | shell NAME DOMAIN
"""
import os
import re
import shutil
import sys
import tomllib
from pathlib import Path

from . import config, hosts as hostmod, locks
from .model import SCHEMA, Domain, all_domains, state_of
from .platform import Unit, engine, manager, storage
from .platform.engine import MIN_PODMAN
from .util import DOMAIN, Fail, escape_name, log, login_name, name_ok, read_decl, read_toml, write_atomic

CLIS = ('domain', 'project', 'scope', 'tool')
UNITS = {
    'domain-reconciler': dict(description='domains: apply declarations, host links, device brokers',
                              args=['watch']),
    'domain-reap': dict(description='domains: remove orphaned sessions, prune snapshots and archives',
                        args=['reap'], timer='every 10min', timer_boot='2min', oneshot=True),
    'domain-backup': dict(description='domains: run declared service backups',
                          args=['service', 'backup'], timer='*-*-* 03:30:00', oneshot=True),
}
DEFAULT_IMAGE = 'registry.fedoraproject.org/fedora:44'
RANGE_SIZE = 1000
RANGE_SEARCH = (20000, 39999)


# --------------------------------------------------------------------------
# install / uninstall

def wrapper(cli):
    argv, env = config.self_command(cli)
    exports = ''.join(f'{k}={shlex_quote(v)} ' for k, v in env.items())
    return f'#!/bin/sh\n# installed by `domain install`\nexec env {exports}' \
           + ' '.join(shlex_quote(a) for a in argv) + ' "$@"\n'


def shlex_quote(text):
    import shlex
    return shlex.quote(str(text))


def completion_dir():
    data = Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local' / 'share')
    return data / 'bash-completion' / 'completions'


def install(units=True):
    conf = config.get()
    conf.bin_dir.mkdir(parents=True, exist_ok=True)
    for cli in CLIS:
        path = conf.bin_dir / cli
        if path.exists() and not path.read_text(encoding='utf-8', errors='replace').startswith('#!/bin/sh\n# installed by `domain install`'):
            raise Fail(f'{path} exists and was not installed by domains; move it away first')
        write_atomic(path, wrapper(cli), mode=0o755)
    log(f'commands: {", ".join(CLIS)} in {conf.bin_dir}')
    if str(conf.bin_dir) not in os.environ.get('PATH', '').split(':'):
        log(f'note: {conf.bin_dir} is not on PATH')
    completion = config.ASSETS / 'completion.bash'
    if completion.is_file():
        target = completion_dir()
        target.mkdir(parents=True, exist_ok=True)
        for cli in CLIS:
            write_atomic(target / cli, completion.read_text(encoding='utf-8'))
    if not conf.path.is_file():
        write_atomic(conf.path, DEFAULT_CONFIG.format(root=conf.root))
        log(f'configuration: {conf.path} (defaults)')
    conf.root.mkdir(parents=True, exist_ok=True)
    if not units:
        return
    argv, env = config.self_command('domain')
    changed = False
    for name, spec in UNITS.items():
        unit = Unit(name=name, description=spec['description'], command=[*argv, *spec['args']], env=env,
                    restart='no' if spec.get('oneshot') else 'always', oneshot=spec.get('oneshot', False),
                    timer=spec.get('timer'), timer_boot=spec.get('timer_boot'))
        changed |= manager().install(unit)
    manager().reload()
    for name, spec in UNITS.items():
        if spec.get('timer'):
            manager().enable(name, timer=True)
        else:
            manager().enable(name)
            if changed or not manager().is_active(name):
                manager().restart(name)
    log(f'units: {", ".join(UNITS)} ({"updated" if changed else "unchanged"})')
    if not manager().lingering():
        log('note: lingering is off, so services stop when you log out. Turn it on with '
            f'`loginctl enable-linger {login_name()}`')


def uninstall():
    conf = config.get()
    for name in UNITS:
        manager().uninstall(name)
    manager().reload()
    for cli in CLIS:
        path = conf.bin_dir / cli
        if path.is_file() and path.read_text(encoding='utf-8', errors='replace').startswith('#!/bin/sh\n# installed by `domain install`'):
            path.unlink()
        (completion_dir() / cli).unlink(missing_ok=True)
    log('removed the commands and units; domains, their data and their service units stay '
        f'(in {conf.root}; services: `domain service rm`)')


DEFAULT_CONFIG = """\
# domains: configuration of this machine (all keys optional). See docs/configuration.md.
root = "{root}"
# storage = "auto"          # auto | btrfs | plain (snapshots need btrfs)
# engine = "/usr/bin/podman"
# bin_dir = "~/.local/bin"
# plugins = ["android"]
"""


# --------------------------------------------------------------------------
# init

def free_range(size=RANGE_SIZE):
    """The first free block of `size` ports in RANGE_SEARCH that no domain declares or locked."""
    taken = []
    for name in all_domains():
        declared = None
        try:
            declared = Domain(name).config.get('ports')
        except Exception:       # noqa: its sessions write its declarations; its lock still counts
            pass
        for ports in (state_of(name, 'lock').get('ports'), declared):
            if isinstance(ports, list) and len(ports) == 2:
                taken.append(tuple(ports))
    low = RANGE_SEARCH[0]
    while low + size - 1 <= RANGE_SEARCH[1]:
        high = low + size - 1
        if all(high < a or low > b for a, b in taken):
            return [low, high]
        low += size
    raise Fail('no free port range left; pass --ports LOW-HIGH')


DOMAIN_TOML = """\
schema = {schema}
# Root scopes are built FROM this image (pin it: name@sha256:...).
image = "{image}"
# Ports this domain's services and sessions publish, on this machine and on its hosts.
ports = [{low}, {high}]
# Coding agents whose configuration sessions keep (default: all known).
# agents = ["claude-code", "codex", "pi"]
"""
BASE_CONTAINERFILE = """\
# The base scope: tools every session of the domain has. `FROM parent` is replaced by the
# image in domain.toml (a root scope) or by the parent scope's image.
FROM parent
RUN dnf -y install git gh bash-completion less procps-ng iproute nftables podman fuse-overlayfs \\
 && dnf clean all
"""


def init(name, image=None, ports=None, shared=False):
    name_ok('domain', name)
    root = config.get().root / name
    if (root / 'decl' / 'domain.toml').exists():
        raise Fail(f'{root}/decl/domain.toml exists')
    if ports:
        m = re.fullmatch(r'(\d+)-(\d+)', ports)
        if not m:
            raise Fail('--ports LOW-HIGH')
        ports = [int(m[1]), int(m[2])]
    else:
        ports = free_range()
    decl = root / 'decl'
    (decl / 'scopes' / 'base').mkdir(parents=True)
    for sub in ('projects', 'services', 'caches', 'tools'):
        (decl / sub).mkdir()
    text = DOMAIN_TOML.format(schema=SCHEMA, image=image or DEFAULT_IMAGE, low=ports[0], high=ports[1])
    if shared:
        text += 'shared = true     # infrastructure for other domains (services list `consumers`)\n'
    (decl / 'domain.toml').write_text(text, encoding='utf-8')
    (decl / 'scopes' / 'base' / 'Containerfile').write_text(BASE_CONTAINERFILE, encoding='utf-8')
    (decl / 'scopes' / 'base' / 'scope.toml').write_text('# The root scope (no parent).\n', encoding='utf-8')
    for sub in ('data',):
        storage().subvolume(root / sub)
    log(f'{name}: created {decl} (ports {ports[0]}-{ports[1]})')
    if not image:
        log(f'note: pin the image in domain.toml (image = "{DEFAULT_IMAGE}@sha256:...")')
    log(f'next: declare projects in decl/projects/, then `domain apply {name}`')


# --------------------------------------------------------------------------
# doctor

def doctor():
    """Print checks; returns the number of failures."""
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(errors='backslashreplace')      # names in decl/ may not be UTF-8
    failures = 0

    def check(ok, what, hint=''):
        nonlocal failures
        # Stored errors and declarations' names may be a session's: one line each.
        print(f'  {"ok  " if ok else "FAIL"} {escape_name(what)}'
              + (f'\n         {escape_name(hint)}' if hint and not ok else ''))
        failures += not ok

    def note(what):
        print(f'  note {escape_name(what)}')

    conf = config.get()
    print('machine:')
    check(sys.version_info >= (3, 11), f'python {sys.version.split()[0]}', 'needs 3.11 or newer')
    version = engine().version()
    check(version is not None and version >= MIN_PODMAN, f'podman {".".join(map(str, version or ())) or "missing"}',
          f'needs Podman {".".join(map(str, MIN_PODMAN))} or newer ({conf.engine})')
    if version:
        rootless = engine()('info', '--format', '{{.Host.Security.Rootless}}', check=False).stdout.strip()
        check(rootless == 'true', 'podman runs rootless', 'run domains as a normal user')
        pasta = engine()('info', '--format', '{{.Host.Pasta.Executable}}', check=False).stdout.strip()
        check(bool(pasta), 'pasta (session networking)', 'install passt')
    user = login_name()
    for path in ('/etc/subuid', '/etc/subgid') if os.getuid() else ():
        try:
            ok = any(line.split(':')[0] == user for line in Path(path).read_text(encoding='utf-8').splitlines())
        except OSError:
            ok = False
        check(ok, f'{path} has {user}', f'usermod --add-subuids 100000-165535 --add-subgids 100000-165535 {user}')
    for tool in ('zstd', 'tar'):
        check(shutil.which(tool) is not None, tool)
    check(bool(conf.git) and shutil.which(conf.git) is not None,
          f'git {conf.git or "missing"}', 'install git (declarations are kept as a git history)')
    check(Path('/dev/fuse').exists(), '/dev/fuse (nested containers)', 'load the fuse module')
    backend = storage()
    if backend.snapshots:
        check(True, f'storage {backend.name}: snapshots on')
    else:
        note(f'storage {backend.name}: no snapshots (sessions start without them; put {conf.root} on Btrfs)')
    print('configuration:')
    check(True, f'{conf.path}' + ('' if conf.path.is_file() else ' (not present: defaults)'))
    check(conf.root.is_dir(), f'root {conf.root}', 'run `domain install`')
    check((conf.manual / 'manual.md').is_file(), f'manual {conf.manual}', 'set manual = "..." in the configuration')
    for cli in CLIS:
        check((conf.bin_dir / cli).is_file(), f'{conf.bin_dir}/{cli}', 'run `domain install`')
    why = manager().available()
    check(why is None, f'service manager {manager().name}', why)
    for name in UNITS if why is None else ():
        timer = bool(UNITS[name].get('timer'))
        state = manager().state(name, timer=timer)
        label = f'{name}.timer' if timer else name
        check(state is True, f'{label} {"active" if state is True else state}', 'run `domain install`')
    if why is None and not manager().lingering():
        note('lingering is off: services stop at logout (loginctl enable-linger)')
    try:
        names = hostmod.configured()
    except Fail as exc:
        check(False, 'hosts', str(exc))
        names = []
    if names:
        print('hosts:')
    for name in names:
        try:
            host = hostmod.get(name)
            check(host.connected(), f'{name} ({host.kind.name}) connected', f'check `domain host shell {name} DOMAIN`')
        except Fail as exc:
            check(False, name, str(exc))
    print('domains:')
    for name in all_domains():
        try:
            dom = Domain(name)
        except Exception as exc:    # noqa: BLE001 - its sessions write its declarations: never stop the others
            check(False, name, str(exc))
            continue
        check(not dom.problems, name, '; '.join(dom.problems))
        try:
            drift = locks.drift(dom)
            if drift:
                note(f'{name}: declared {", ".join(drift)} differ from the lock (domain relock {name} --yes)')
        except Exception as exc:    # noqa: BLE001 - its sessions write its declarations: never stop the others
            check(False, f'{name} lock', str(exc))
        last = dom.state('apply')
        if last and not last.get('ok'):
            check(False, f'{name}: last apply', (last.get('error') or '')[:300])
        for service, why in dom.state('service-problems').items():
            check(False, f'{name}: service {service}', why[:300])
    if not all_domains():
        note('no domains yet (domain init NAME)')
    return failures


# --------------------------------------------------------------------------
# migrate: the older layout ([phone] in domain.toml, decl/phone/) to schema 1

def _toml_value(value):
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return '"' + value.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n') + '"'
    if isinstance(value, list):
        return '[' + ', '.join(_toml_value(v) for v in value) + ']'
    if isinstance(value, dict):
        return '{ ' + ', '.join(f'{_toml_key(k)} = {_toml_value(v)}' for k, v in value.items()) + ' }'
    raise Fail(f'cannot write {value!r} as TOML')


def _toml_key(key):
    return key if re.fullmatch(r'[A-Za-z0-9_-]+', key) else _toml_value(key)


def dump_toml(data, header=''):
    """A small TOML writer for declarations: top-level keys, then tables."""
    lines = [header.rstrip('\n')] if header else []
    tables = {k: v for k, v in data.items() if isinstance(v, dict) and v and all(not isinstance(x, dict) for x in v.values())}
    for key, value in data.items():
        if key not in tables:
            lines.append(f'{_toml_key(key)} = {_toml_value(value)}')
    for key, table in tables.items():
        lines += ['', f'[{_toml_key(key)}]']
        lines += [f'{_toml_key(k)} = {_toml_value(v)}' for k, v in table.items()]
    return '\n'.join(lines) + '\n'


def _old_service_hashes(state_dir):
    """Services the older version recorded as NAME: HASH (now NAME: {hash, image})."""
    import json
    try:
        recorded = json.loads((state_dir / 'services.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    return [k for k, v in recorded.items() if isinstance(v, str)] if isinstance(recorded, dict) else []


def migrate(name, phone_host='phone', dry_run=False):
    """Rewrite an older domain to schema 1. Prints what changes; with dry_run nothing is written.

    - domain.toml: [phone] uid/memory/size_gb -> [hosts.PHONE]; android_user -> [devices.PHONE];
      ports -> ports; schema = 1
    - decl/phone/*.toml -> decl/services/*.toml with host = PHONE, volumes {PATH = NAME} ->
      {NAME = PATH}; Containerfiles move along
    - services here: host_ports -> reach; `phone = true` (phone services reach it) becomes reach on
      every phone service; phone_link -> printed (it belongs in hosts/PHONE.toml [[links]])
    - data/state/phone-lock.json -> lock.json; services.json {NAME: HASH} -> {NAME: {hash: HASH}};
      phone-backups.json -> backups.json; phone-apps.json -> device-PHONE-apps.json
    Images, units and containers keep their old names until the next apply, which builds or pulls
    the new ones and starts the services under new unit names; `domain migrate` stops the old units.
    """
    name_ok('domain', name)
    if not DOMAIN.fullmatch(name):
        raise Fail(f'{name}: domain names have no dots now; rename the directory first')
    root = config.get().root / name
    decl, data = root / 'decl', root / 'data'
    conf_path = decl / 'domain.toml'
    text = read_decl(conf_path)
    conf = read_toml(conf_path)
    if conf.get('schema') == SCHEMA and 'phone' not in conf:
        log(f'{name}: already schema {SCHEMA}')
        return
    changes, writes, notes = [], {}, []
    header = '\n'.join(_leading_comments(text))
    new = {'schema': SCHEMA, **{k: v for k, v in conf.items() if k not in ('phone', 'schema')}}
    phone = conf.get('phone') or {}
    if phone:
        if 'ports' in phone:
            new['ports'] = phone['ports']
        host_alloc = {k: phone[k] for k in ('uid', 'memory', 'size_gb') if k in phone}
        if host_alloc:
            new.setdefault('hosts', {})[phone_host] = host_alloc
        if phone.get('android_user') is not None:
            new.setdefault('devices', {})[phone_host] = {'android_user': phone['android_user']}
        changes.append(f'domain.toml: [phone] -> ports, [hosts.{phone_host}]'
                       + (f', [devices.{phone_host}]' if 'devices' in new else ''))
    out = dump_toml({k: v for k, v in new.items() if k not in ('hosts', 'devices')}, header)
    for section in ('hosts', 'devices'):
        for host, alloc in new.get(section, {}).items():
            out += f'\n[{section}.{host}]\n' + ''.join(f'{k} = {_toml_value(v)}\n' for k, v in alloc.items())
    writes[conf_path] = out

    uplinks = []
    for path in sorted((decl / 'services').glob('*.toml')):
        meta = read_toml(path)
        before = dict(meta)
        if 'host_ports' in meta:
            meta['reach'] = meta.pop('host_ports')
        if meta.pop('phone', False):
            uplinks += [int(str(p).split(':')[0]) for p in meta.get('ports', [])]
        link = meta.pop('phone_link', None)
        if link:
            notes.append(f'services/{path.stem}: phone_link moves to {config.get().hosts_dir}/{phone_host}.toml:\n'
                         f'    [[links]]\n    service = "{name}/{path.stem}"\n'
                         + ''.join(f'    {k} = {_toml_value(v)}\n' for k, v in link.items()))
        if meta != before:
            writes[path] = _rewrite_service(path, meta)
            changes.append(f'services/{path.name}: host_ports -> reach, phone/phone_link removed')
    phone_dir = decl / 'phone'
    for path in sorted(phone_dir.glob('*.toml')) if phone_dir.is_dir() else []:
        meta = read_toml(path)
        meta = {'host': phone_host, **meta}
        if 'volumes' in meta:
            meta['volumes'] = {vol: cpath for cpath, vol in meta['volumes'].items()}
        if uplinks:
            meta['reach'] = sorted(set(meta.get('reach', [])) | set(uplinks))
        target = decl / 'services' / path.name
        if target.exists():
            raise Fail(f'{target} exists: a service of this machine has the same name as phone service {path.stem}')
        writes[target] = _rewrite_service(path, meta)
        changes.append(f'phone/{path.name} -> services/{path.name} (host = "{phone_host}")')
    for path in sorted(phone_dir.iterdir()) if phone_dir.is_dir() else []:
        if path.suffix != '.toml':
            changes.append(f'phone/{path.name} -> services/{path.name}')
    old_lock = data / 'state' / 'phone-lock.json'
    if old_lock.is_file():
        changes.append('state/phone-lock.json -> state/lock.json (ports, the host allocation, the device)')
    state_dir = data / 'state'
    old_services = _old_service_hashes(state_dir)
    if old_services:
        changes.append(f'state/services.json: {", ".join(sorted(old_services))} in the new form')
    renamed = {old: state_dir / new for old, new in (('phone-backups.json', 'backups.json'),
                                                       ('phone-apps.json', f'device-{phone_host}-apps.json'))
               if (state_dir / old).is_file() and not (state_dir / new).exists()}
    for old, new in renamed.items():
        changes.append(f'state/{old} -> state/{new.name}')
    for line in changes:
        print(f'  {line}')
    for line in notes:
        print(f'  note: {line}')
    if dry_run:
        print('  (dry run: nothing written)')
        return
    for path, content in writes.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')
    if phone_dir.is_dir():
        for path in sorted(phone_dir.iterdir()):
            if path.suffix != '.toml':
                shutil.move(str(path), decl / 'services' / path.name)
            else:
                path.unlink()
        phone_dir.rmdir()
    if old_lock.is_file():
        import json
        old = json.loads(old_lock.read_text(encoding='utf-8'))
        lock = {'ports': old.get('ports')}
        if old.get('uid') is not None:
            lock['hosts'] = {phone_host: {'uid': old['uid'], 'memory': old.get('memory') or '4g',
                                          'size_gb': int(old.get('size_gb') or 32)}}
        if old.get('android_user') is not None:
            lock['devices'] = {phone_host: {'android_user': old['android_user']}}
        Domain(name).save_state('lock', {k: v for k, v in lock.items() if v is not None})
        old_lock.rename(old_lock.with_suffix('.json.migrated'))
    if old_services:
        Domain(name).update_state('services', lambda st: st.update(
            {k: {'hash': v} for k, v in st.items() if isinstance(v, str)}))
    for old, new in renamed.items():
        (state_dir / old).rename(new)
    old_units = manager().units(f'domain-svc-{name}-')
    for unit in old_units:
        manager().uninstall(unit)
    if old_units:
        manager().reload()
        log(f'stopped old units: {", ".join(old_units)} (the next apply starts them under new names)')
    old_images = engine()('images', '--format', '{{.Repository}}:{{.Tag}}', check=False).stdout.split()
    for ref in old_images:
        m = re.fullmatch(rf'localhost/domain-{re.escape(name)}-(tool-)?([a-z0-9][a-z0-9._-]*):latest', ref)
        if m:
            dom = Domain(name)
            new_ref = dom.tool_image(m[2]) if m[1] else dom.image(m[2])
            engine()('tag', ref, new_ref, check=False)
            engine()('rmi', ref, check=False)
    log(f'{name}: migrated to schema {SCHEMA}; check the result, then `domain apply {name}`')


def _leading_comments(text):
    comments = []
    for line in text.splitlines():
        if not (line.startswith('#') or not line.strip()):
            break
        comments.append(line)
    return comments


def _rewrite_service(source, meta):
    """A service file with the original leading comments and the new keys (the old file stays in
    the declarations' git history)."""
    return dump_toml(meta, '\n'.join(_leading_comments(read_decl(source))))


# --------------------------------------------------------------------------
# relock

def relock(name, yes=False):
    dom = Domain(name)
    if not yes:
        drift = locks.drift(dom)
        raise Fail(f'relock adopts the declared values for good ({", ".join(drift) or "nothing differs"}); add --yes')
    old, new = locks.relock(dom)
    for key in locks.KEYS:
        if old.get(key) != new.get(key):
            print(f'  {key}: {old.get(key)} -> {new.get(key)}')
    log(f'{name}: relocked; apply to use the new values (domain apply {name})')


# --------------------------------------------------------------------------
# hosts

HOST_KEY = re.compile(r'[a-z_]+')


def host_list():
    for name in hostmod.configured():
        try:
            host = hostmod.get(name)
            state = 'connected' if host.connected() else 'not connected'
            print(f'  {name:<16} {host.kind.name:<10} {state}')
        except Fail as exc:
            print(f'  {name:<16} ?          {exc}')
        users = []
        for domain in all_domains():
            try:
                lock = state_of(domain, 'lock')
            except Fail:
                continue
            if name in lock.get('hosts', {}) or name in lock.get('devices', {}):
                users.append(domain)
        if users:
            print(f'  {"":<16} used by {", ".join(users)}')
    if not hostmod.configured():
        print(f'no hosts (domain host add NAME KIND KEY=VALUE...; files in {config.get().hosts_dir})')


def host_add(name, kind, pairs):
    name_ok('host', name)
    if name == config.LOCAL:
        raise Fail(f'"{config.LOCAL}" is this machine')
    hostmod.load_plugins()
    if kind not in hostmod.KINDS:
        raise Fail(f'unknown kind {kind!r} (known: {", ".join(sorted(hostmod.KINDS))}; plugins are '
                   f'enabled with plugins = [...] in {config.get().path})')
    conf = {'kind': kind}
    for pair in pairs:
        key, sep, value = pair.partition('=')
        if not sep or not HOST_KEY.fullmatch(key):
            raise Fail(f'{pair!r}: use KEY=VALUE')
        conf[key] = int(value) if value.isdigit() else value
    conf = hostmod.KINDS[kind].validate_config(name, conf)
    path = config.get().hosts_dir / f'{name}.toml'
    if path.exists():
        raise Fail(f'{path} exists')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dump_toml(conf, f'# host {name}: see docs/hosts.md'), encoding='utf-8')
    hostmod.reset()
    log(f'host {name}: {path}; domains use it with [hosts.{name}] in decl/domain.toml')


def host_setup(name, args):
    host = hostmod.get(name)
    host.kind.setup(host, args)


def host_shell(name, domain):
    host = hostmod.get(name)
    dom = Domain(domain)
    host.require()
    host.kind.shell(host, dom, host.alloc(dom))

