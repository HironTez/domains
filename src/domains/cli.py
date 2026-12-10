"""The commands: domain, project, scope, tool."""
import argparse
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from . import (__version__, context, devices, forge, install, reconcile, services, sessions,
               snapshots, status, tools)
from .model import Domain
from .platform import engine, storage
from .util import Fail, log, name_ok, read_decl, run, split_target

CLIS = ('domain', 'project', 'scope', 'tool')


# --------------------------------------------------------------------------
# helpers

def require_idle(dom, targets):
    busy = [s for s in dom.live_sessions(check=True)
            if s.target in targets or set(s.writes) & set(targets) or s.kind in ('domain', 'admin')]
    if busy:
        raise Fail('sessions are active: ' + ', '.join(
            f'{s.name} ({s.target}' + (f', writing {", ".join(s.writes)}' if s.writes else '') + ')' for s in busy))


def confirm(args, message):
    if args.yes:
        return
    if not sys.stdin.isatty():
        raise Fail(message + ' (pass --yes to confirm non-interactively)')
    if input(message + ' Type "yes": ').strip() != 'yes':
        raise Fail('aborted')


# --------------------------------------------------------------------------
# domain

def cmd_apply(args):
    reconcile.apply_and_record(Domain(args.domain))


def cmd_status(args):
    return status.show(Domain(args.domain), args.drift_lines)


def cmd_enter(args):
    domain, child = split_target(args.target)
    dom = Domain(domain)
    if args.prog == 'project':
        if not child:
            raise Fail('usage: project enter DOMAIN/PROJECT')
        return sessions.enter(dom, 'project', child, args.command, args.rw, args.port)
    if child:
        raise Fail('use `project enter DOMAIN/PROJECT` for project sessions')
    return sessions.enter(dom, 'admin' if args.admin else 'domain', None, args.command, ports=args.port)


def cmd_account(args):
    dom = Domain(args.domain)
    declared = dom.config.get('accounts', [])
    if args.action == 'list':
        result = context.identity_container(dom, 'gh', 'auth', 'status')
        have = forge.logged_in(result.stdout + result.stderr)
        for account in sorted(set(have) | set(declared)):
            state = 'ok' if account in have else 'MISSING (domain account add)'
            if account not in declared:
                state += ', not listed in domain.toml accounts'
            print(f'{account:<32} {state}')
        return 0
    if not args.login:
        raise Fail(f'usage: domain account {args.action} DOMAIN LOGIN[@HOST]')
    login, host = forge.parse_account(args.login)
    account = forge.account_name(login, host)
    if args.action == 'add':
        token = None
        gh = shutil.which('gh')
        if gh and not args.interactive:
            # The token goes from this machine's gh straight into the domain's gh configuration.
            env = {k: v for k, v in os.environ.items() if k not in ('GH_TOKEN', 'GITHUB_TOKEN')}
            if args.source:
                env['GH_CONFIG_DIR'] = str(Path(args.source).expanduser())
            result = run([gh, 'auth', 'token', '--hostname', host, '--user', login], check=False,
                         capture_output=True, text=True, timeout=30, env=env)
            token = result.stdout.strip() if result.returncode == 0 else None
        if token:
            result = context.identity_container(dom, 'gh', 'auth', 'login', '--with-token', '--hostname', host,
                                                '--git-protocol', 'https', stdin=token)
            if result.returncode:
                raise Fail(f'gh auth login failed: {result.stderr.strip()[-500:]}')
        else:
            log(f'logging in to {host} as {login} inside the domain (this machine\'s gh has no token for it)')
            result = context.identity_container(dom, 'gh', 'auth', 'login', '--hostname', host,
                                                '--git-protocol', 'https', interactive=True)
            if result.returncode:
                raise Fail('gh auth login failed')
    else:
        result = context.identity_container(dom, 'gh', 'auth', 'logout', '--hostname', host, '--user', login)
        if result.returncode:
            raise Fail(f'gh auth logout failed: {result.stderr.strip()[-500:]}')
    wanted = sorted(set(declared) | {account}) if args.action == 'add' else [a for a in declared if a != account]
    if wanted != declared:
        path = dom.decl / 'domain.toml'
        text = re.sub(r'(?m)^accounts\s*=.*\n?', '', read_decl(path))
        path.write_text(text.rstrip('\n') + '\naccounts = [' + ', '.join(f'"{a}"' for a in wanted) + ']\n', encoding='utf-8')
        reconcile.commit_decl(dom, f'account {args.action} {account}')
    log(f'{dom.name}: account {account} {"added" if args.action == "add" else "removed"}')
    return 0


def cmd_cache_prune(args):
    dom = Domain(args.domain)
    if not dom.path('caches').is_dir():
        return
    for path in sorted(dom.path('caches').iterdir()):
        if path.name in dom.caches and dom.cache_users(path.name):
            continue
        if [s for s in dom.live_sessions(check=True) if s.kind in ('domain', 'admin')]:
            raise Fail('a domain or admin session has every cache mounted; end it first')
        storage().remove_tree(path)
        log(f'removed unused cache {path.name}')


def cmd_snapshot(args):
    ident = snapshots.take(Domain(args.domain), args.reason)
    if not ident:
        raise Fail(f'storage {storage().name} takes no snapshots')
    print(ident)


def cmd_snapshots(args):
    dom = Domain(args.domain)
    for ident in snapshots.listing(dom):
        parts = [f'{k}:{",".join(sorted(p.name for p in dom.path("snapshots", ident, k).iterdir()))}'
                 for k in ('scopes', 'projects', 'tools') if dom.path('snapshots', ident, k).is_dir()]
        print(ident, ' '.join(parts))


def cmd_rollback(args):
    domain, child = split_target(args.target, need_child=args.prog != 'domain')
    dom = Domain(domain)
    if args.prog == 'domain':
        if child:
            raise Fail('use `project rollback` or `scope rollback` for single objects')
        require_idle(dom, {f'{domain}/{p}' for p in dom.projects})
        confirm(args, f'Roll back every scope, project and volume tool in {domain} to {args.to}?')
        for kind in ('scopes', 'projects', 'tools'):
            directory = dom.path('snapshots', args.to, kind)
            for item in sorted(directory.iterdir()) if directory.is_dir() else []:
                snapshots.restore(dom, kind, item.name, args.to)
                log(f'rolled back {kind[:-1]} {item.name}')
        return
    kind = 'projects' if args.prog == 'project' else 'scopes'
    if kind == 'projects':
        require_idle(dom, {f'{domain}/{child}'})
    else:
        require_idle(dom, {f'{domain}/{p}' for p, m in dom.projects.items()
                           if m['scope'] in dom.scopes and child in dom.chain(m['scope'])})
    snapshots.restore(dom, kind, child, args.to)
    if kind == 'scopes':
        def record(state):
            if child in state:
                state[child]['manifest'] = reconcile.manifest(dom.path('scopes', child))
        dom.update_state('tools', record)
    log(f'rolled back {kind[:-1]} {child} to {args.to}')


def cmd_reap(args):
    reconcile.reap()


def cmd_watch(args):
    reconcile.watch(args.settle, args.interval)


def cmd_service(args):
    return services.cmd(args)


def cmd_device(args):
    domain, name = split_target(args.target, need_child=True)
    dom = Domain(domain)
    found = devices.allocations(dom)
    if name not in found:
        raise Fail(f'{domain} has no device {name} ([devices.{name}] in decl/domain.toml)')
    host, alloc = found[name]
    if args.action == 'info':
        host.require()
        for line in host.devices.info(host, dom, alloc):
            print(line)
        return 0
    if args.action not in getattr(host.devices, 'admin_actions', ()):
        known = ', '.join(('info', *getattr(host.devices, 'admin_actions', ())))
        raise Fail(f'device {name}: unknown action {args.action!r} (here: {known}; sessions use `device`)')
    host.require()
    getattr(host.devices, args.action)(host, dom, *args.rest)
    return 0


def cmd_install(args):
    install.install(units=not args.no_units)


def cmd_uninstall(args):
    install.uninstall()


def cmd_init(args):
    install.init(args.domain, args.image, args.ports, args.shared)


def cmd_doctor(args):
    return 1 if install.doctor() else 0


def cmd_migrate(args):
    install.migrate(args.domain, args.phone_host, args.dry_run)


def cmd_relock(args):
    install.relock(args.domain, args.yes)


def cmd_host(args):
    if args.action == 'list':
        install.host_list()
    elif args.action == 'add':
        if not args.name or not args.rest:
            raise Fail('usage: domain host add NAME KIND [KEY=VALUE]...')
        install.host_add(args.name, args.rest[0], args.rest[1:])
    elif args.action == 'setup':
        if not args.name:
            raise Fail('usage: domain host setup NAME')
        install.host_setup(args.name, args.rest)
    elif args.action == 'shell':
        if not args.name or len(args.rest) != 1:
            raise Fail('usage: domain host shell NAME DOMAIN')
        install.host_shell(args.name, args.rest[0])


# --------------------------------------------------------------------------
# scope, project, tool

def cmd_scope_rm(args):
    domain, scope = split_target(args.target, need_child=True)
    dom = Domain(domain)
    if scope not in dom.scopes:
        raise Fail(f'unknown scope {scope}')
    doomed = dom.descendants(scope)
    bound = [p for p, meta in dom.projects.items() if meta['scope'] in doomed]
    if bound and not args.detach:
        raise Fail(f'projects are bound to {", ".join(doomed)}: {", ".join(bound)}\n'
                   'rebind them, or pass --detach to keep them unbound (their data is kept)')
    require_idle(dom, {f'{domain}/{p}' for p in bound})
    confirm(args, f'Delete scopes {", ".join(doomed)} (images, tools, declarations)?')
    before = tools.connections(dom, bound)
    for s in sorted(doomed, key=lambda s: -len(dom.chain(s))):
        engine()('rmi', '-f', dom.image(s), check=False)
        storage().remove_tree(dom.path('scopes', s))
        shutil.rmtree(dom.decl / 'scopes' / s)
        dom.update_state('tools', lambda state, s=s: state.pop(s, None))
        log(f'removed scope {s}')
    reconcile.commit_decl(dom, f'scope rm {scope}' + (f' (detached: {", ".join(bound)})' if bound else ''))
    if bound:
        log(f'detached projects (data kept, now unbound): {", ".join(bound)}')
    tools.release(domain, before)


def cmd_project_rm(args):
    domain, project = split_target(args.target, need_child=True)
    dom = Domain(domain)
    if project not in dom.projects and not dom.path('projects', project).exists():
        raise Fail(f'unknown project {project}')
    require_idle(dom, {f'{domain}/{project}'})
    confirm(args, f'Delete project {domain}/{project} and ALL its files?')
    before = tools.connections(dom, [project])
    storage().remove_tree(dom.path('projects', project))
    if (dom.decl / 'projects' / project).exists():
        shutil.rmtree(dom.decl / 'projects' / project)
    reconcile.commit_decl(dom, f'project rm {project}')
    tools.release(domain, before)       # tools archived, caches deleted once unused
    if storage().snapshots:
        log(f'removed project {project}; its snapshots expire after {snapshots.SNAPSHOT_RETENTION_DAYS:g} days')
    else:
        log(f'removed project {project}')


def cmd_project_rebind(args):
    domain, project = split_target(args.target, need_child=True)
    dom = Domain(domain)
    name_ok('scope', args.scope)
    if project not in dom.projects:
        raise Fail(f'unknown project {project}')
    if args.scope not in dom.scopes:
        raise Fail(f'unknown scope {args.scope}')
    path = dom.decl / 'projects' / project / 'project.toml'
    text, count = re.subn(r'(?m)^scope\s*=\s*"[^"]*"', f'scope = "{args.scope}"', read_decl(path))
    if count != 1:
        raise Fail(f'could not find a single scope = "..." line in {path}')
    before = tools.connections(dom, [project])
    path.write_text(text, encoding='utf-8')
    reconcile.commit_decl(dom, f'project rebind {project} {args.scope}')
    tools.release(domain, before)
    log(f'{project} is now bound to {args.scope}')


def cmd_project_import(args):
    domain, project = split_target(args.target, need_child=True)
    dom = Domain(domain)
    if project not in dom.projects:
        raise Fail(f'declare project {project} first (decl/projects/{project}/project.toml)')
    source = Path(args.source).expanduser().resolve()
    if not source.exists():
        raise Fail(f'{source} does not exist')
    data = dom.path('projects', project)
    storage().subvolume(data)
    name = args.name or source.name
    if '/' in name or name in ('', '.', '..'):
        raise Fail(f'bad name {name!r}')
    destination = data / name
    if destination.exists():
        raise Fail(f'{destination} already exists')
    run(['cp', '-a', '--reflink=auto', str(source), str(destination)])
    log(f'copied {source} -> {destination} (the original stays)')


def cmd_tool(args):
    domain, tool = split_target(args.target, need_child=True)
    dom = Domain(domain)
    if args.action == 'purge':
        folder = dom.path('archive', 'tools')
        found = list(folder.glob(f'{tool}.*.tar.zst')) if folder.is_dir() else []
        if not found:
            raise Fail(f'no archive for tool {tool}')
        for path in found:
            path.unlink()
            log(f'deleted archive {path.name}')
        return 0
    if tool not in dom.tools:
        raise Fail(f'unknown tool {tool} (declare decl/tools/{tool}.toml)')
    if args.action == 'archive':
        users = dom.tool_users(tool)
        if users and not args.force:
            raise Fail(f'tool {tool} is used by {", ".join(users)} (pass --force to archive anyway)')
        if tools.in_use(dom, tool):
            raise Fail('the tool is mounted in a live session')
        tools.archive(dom, tool)
    elif args.action == 'restore':
        tools.ensure(dom, tool)
    elif args.action == 'enter':
        return sessions.enter_tool(dom, tool, args.command)
    return 0


# --------------------------------------------------------------------------
# parsers

def secret_flags(p):
    group = p.add_mutually_exclusive_group()
    group.add_argument('--generate', action='store_true', help='secret: a random value (never shown)')
    group.add_argument('--unset', action='store_true', help='secret: remove it')


def port_option(p):
    p.add_argument('--port', action='append', default=[], metavar='PORT',
                   help='publish HOST_PORT[:CONTAINER_PORT] on 127.0.0.1 while the session runs (repeatable)')


def parser_for(prog):
    parser = argparse.ArgumentParser(prog=prog)
    parser.add_argument('--version', action='version', version=f'domains {__version__}')
    sub = parser.add_subparsers(dest='cmd', required=True, metavar='COMMAND')

    def add(name, func, help=None, **defaults):
        p = sub.add_parser(name, help=help)
        p.set_defaults(func=func, **defaults)
        return p

    if prog == 'domain':
        add('install', cmd_install, 'commands, reconciler and timers on this machine').add_argument(
            '--no-units', action='store_true', help='only the commands')
        add('uninstall', cmd_uninstall, 'remove what install added (domains stay)')
        p = add('init', cmd_init, 'create a domain')
        p.add_argument('domain'); p.add_argument('--image'); p.add_argument('--ports', metavar='LOW-HIGH')
        p.add_argument('--shared', action='store_true', help='infrastructure for other domains')
        add('doctor', cmd_doctor, 'check this machine, hosts and domains')
        p = add('migrate', cmd_migrate, 'an older domain layout to the current schema')
        p.add_argument('domain'); p.add_argument('--phone-host', default='phone')
        p.add_argument('--dry-run', action='store_true')
        p = add('relock', cmd_relock, 'adopt changed ports or host allocations')
        p.add_argument('domain'); p.add_argument('--yes', action='store_true')
        p = add('host', cmd_host, 'hosts: list | add NAME KIND [KEY=VALUE]... | setup NAME | shell NAME DOMAIN')
        p.add_argument('action', choices=('list', 'add', 'setup', 'shell'))
        p.add_argument('name', nargs='?'); p.add_argument('rest', nargs='*')
        add('apply', cmd_apply, 'apply the declarations now').add_argument('domain')
        p = add('status', cmd_status)
        p.add_argument('domain'); p.add_argument('--drift-lines', type=int, default=5)
        p = add('enter', cmd_enter, 'domain session (--admin: admin session)', rw=[])
        p.add_argument('target'); p.add_argument('--admin', action='store_true'); port_option(p)
        p = add('account', cmd_account, 'forge accounts of a domain: add | rm | list')
        p.add_argument('action', choices=('add', 'rm', 'list')); p.add_argument('domain')
        p.add_argument('login', nargs='?', metavar='LOGIN[@HOST]')
        p.add_argument('--from', dest='source', metavar='GH_CONFIG_DIR',
                       help='add: take the token from this gh configuration')
        p.add_argument('--interactive', action='store_true', help='add: log in inside the domain')
        p = add('cache', cmd_cache_prune, 'prune: remove caches no project uses')
        p.add_argument('action', choices=('prune',)); p.add_argument('domain')
        p = add('snapshot', cmd_snapshot)
        p.add_argument('domain'); p.add_argument('--reason', default='manual')
        add('snapshots', cmd_snapshots).add_argument('domain')
        p = add('rollback', cmd_rollback)
        p.add_argument('target'); p.add_argument('--to', required=True); p.add_argument('--yes', action='store_true')
        add('reap', cmd_reap, 'remove orphaned sessions; prune snapshots, archives and /d/tmp')
        p = add('service', cmd_service, 'services: ' + '|'.join(services.ACTIONS))
        p.add_argument('action', choices=services.ACTIONS)
        p.add_argument('target', nargs='?', help='DOMAIN/SERVICE (list, backup, backups: DOMAIN)')
        p.add_argument('arg', nargs='?', help='secret: NAME; seed: VOLUME; expose: PORT:LAN_PORT')
        p.add_argument('rest', nargs='*', help='seed: DIRECTORY')
        p.add_argument('-n', '--lines', type=int, default=100)
        p.add_argument('--wait', type=int, default=60, help='start/restart: seconds to wait until it answers (0: don\'t)')
        p.add_argument('--host', help='rm/purge: a service that only exists on this host')
        p.add_argument('--yes', action='store_true'); p.add_argument('--off', action='store_true')
        secret_flags(p)
        p = add('device', cmd_device, 'devices of a domain: info | plugin actions (e.g. adopt)')
        p.add_argument('action'); p.add_argument('target', help='DOMAIN/DEVICE'); p.add_argument('rest', nargs='*')
        p = add('watch', cmd_watch, 'the reconciler loop (a service-manager unit)')
        p.add_argument('--interval', type=float, default=2); p.add_argument('--settle', type=float, default=3)
    elif prog == 'tool':
        add('enter', cmd_tool, 'session in which only this volume tool is writable', action='enter').add_argument('target')
        for action in ('archive', 'restore', 'purge'):
            p = add(action, cmd_tool, action=action)
            p.add_argument('target'); p.add_argument('--force', action='store_true')
    elif prog == 'scope':
        p = add('rm', cmd_scope_rm)
        p.add_argument('target'); p.add_argument('--detach', action='store_true'); p.add_argument('--yes', action='store_true')
        p = add('rollback', cmd_rollback)
        p.add_argument('target'); p.add_argument('--to', required=True)
    else:
        p = add('enter', cmd_enter, 'project session', admin=False)
        p.add_argument('target')
        p.add_argument('--rw', action='append', default=[], metavar='PROJECT',
                       help='also mount this project of the same domain read-write (repeatable)')
        port_option(p)
        p = add('rm', cmd_project_rm)
        p.add_argument('target'); p.add_argument('--yes', action='store_true')
        p = add('rollback', cmd_rollback)
        p.add_argument('target'); p.add_argument('--to', required=True)
        p = add('rebind', cmd_project_rebind)
        p.add_argument('target'); p.add_argument('scope')
        p = add('import', cmd_project_import, 'copy a directory into a project (reflink)')
        p.add_argument('target'); p.add_argument('source'); p.add_argument('--name')
    return parser


def main(prog, argv):
    if prog not in CLIS:
        prog = 'domain'
    command = []
    if '--' in argv:  # everything after -- is the command to run in the session
        split = argv.index('--')
        argv, command = argv[:split], argv[split + 1:]
    args = parser_for(prog).parse_args(argv)
    args.prog = prog
    args.command = command
    try:
        return args.func(args) or 0
    except Fail as exc:
        log(f'{prog}: {exc}')
        return 1
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or '')
        detail = detail.decode(errors='replace') if isinstance(detail, bytes) else detail
        log(f'{prog}: {shlex.join(map(str, exc.cmd))} failed (exit {exc.returncode})'
            + (f':\n{detail.strip()[-2000:]}' if detail.strip() else ''))
        return 1
    except KeyboardInterrupt:
        return 130



def _entry(prog):
    return lambda: sys.exit(main(prog, sys.argv[1:]))


# console scripts of an installed package (pyproject.toml)
entry_domain, entry_project, entry_scope, entry_tool = (_entry(p) for p in CLIS)
