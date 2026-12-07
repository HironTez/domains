"""Reconciling: make a domain's data, images, tools and services match its declarations.

`domain apply DOMAIN` runs it once; the reconciler (`domain watch`, a service-manager unit that
`domain install` sets up) applies a domain a few seconds after its declarations stop changing,
re-creates host links every 30 s and serves the device brokers. `domain reap` (a timer) removes
session containers whose launcher is gone and prunes snapshots, archives and /d/tmp.
"""
import os
import threading
import time

from . import config, context, devices, forge, services, snapshots, tools
from .model import Domain, all_domains
from .platform import engine, storage
from .util import Fail, log, proc_start, run, sha

ARCHIVE_RETENTION_DAYS = float(os.environ.get('DOMAIN_ARCHIVE_DAYS', 90))
DATA_DIRS = ('scopes', 'projects', 'snapshots', 'state', 'caches', 'tools', 'archive', 'tmp')


# --------------------------------------------------------------------------
# Scopes: images and tools.sh

def manifest(directory):
    """{relative path: size and mtime (files) or target (links)} of a scope's tools directory."""
    entries = {}
    for path in sorted(directory.rglob('*')) if directory.is_dir() else []:
        rel = path.relative_to(directory).as_posix()
        if rel == '.containers' or rel.startswith('.containers/'):
            continue
        try:
            info = path.lstat()
        except OSError:
            continue
        if path.is_symlink():
            entries[rel] = 'l:' + os.readlink(path)
        elif path.is_file():
            entries[rel] = f'f:{info.st_size}:{info.st_mtime_ns}'
    return entries


def drift(dom, scope):
    """(added, changed, removed) files of a scope's tools since tools.sh ran, or None."""
    recorded = dom.state('tools').get(scope, {}).get('manifest')
    if recorded is None:
        return None
    current = manifest(dom.path('scopes', scope))
    added = [p for p in current if p not in recorded]
    changed = [p for p in current if p in recorded and current[p] != recorded[p]]
    removed = [p for p in recorded if p not in current]
    return added, changed, removed


def image_state(dom, scope):
    label = engine().image_label(dom.image(scope), 'domain.hash')
    return 'current' if label == dom.scope_hash(scope) else ('outdated' if label else 'not built')


def build_scope(dom, scope, built):
    parent = dom.scopes[scope].get('parent')
    base = dom.image(parent) if parent else dom.config.get('image')
    if not base:
        raise Fail('domain.toml needs image = "..." (the root scopes\' base image)')
    wanted = dom.scope_hash(scope)
    if engine().image_label(dom.image(scope), 'domain.hash') == wanted:
        return False
    log(f'{dom.name}: building scope {scope} from {base}')
    directory = dom.decl / 'scopes' / scope
    lines = (directory / 'Containerfile').read_text().splitlines()
    if not any(line.strip().upper().startswith('FROM ') for line in lines):
        raise Fail(f'scope {scope}: its Containerfile needs a `FROM parent` line (replaced by the '
                   'parent scope\'s image, or the domain image for a root scope)')
    result = engine()('build', '--pull=never' if parent else '--pull=missing', '--from', base,
                      '--label', f'domain.hash={wanted}', '--label', f'domain.domain={dom.name}',
                      '--label', f'domain.scope={scope}', '-t', dom.image(scope),
                      '-f', str(directory / 'Containerfile'), str(directory), check=False)
    if result.returncode:
        raise Fail(f'build of scope {scope} failed:\n{result.stdout[-3000:]}{result.stderr[-2000:]}')
    built.add(scope)
    return True


def run_tools(dom, scope):
    """Run a scope's tools.sh (installs into /d/scopes/<scope>) when it or its helper files
    changed. The scope's tools directory is snapshotted first."""
    directory = dom.decl / 'scopes' / scope
    script = directory / 'tools.sh'
    if not script.is_file():
        return
    # tools.sh plus the helper files it installs (everything but the image's inputs): a fixed
    # helper must re-run tools.sh, or the old copy stays installed in the scope.
    helpers = sorted(p for p in directory.rglob('*')
                     if p.is_file() and p.name not in ('tools.sh', 'Containerfile', 'scope.toml'))
    wanted = sha(script.read_bytes(), *(p.relative_to(directory).as_posix().encode() + b'\0' + p.read_bytes()
                                         for p in helpers))
    if dom.state('tools').get(scope, {}).get('hash') == wanted:
        return
    snap = snapshots.take(dom, f'tools-{scope}', scopes=[scope], projects=False, tools=[])
    log(f'{dom.name}: running tools.sh for scope {scope}' + (f' (snapshot {snap})' if snap else ''))
    chain = dom.chain(scope)
    mounts = [(directory, f'/d/decl/scopes/{scope}', False)]
    mounts += [(dom.path('scopes', s), f'/d/scopes/{s}', s == scope) for s in chain]
    env = context.common_env(dom, scope)
    env.update({'TOOLS': f'/d/scopes/{scope}', 'HOME': '/tmp',
                'NPM_CONFIG_PREFIX': f'/d/scopes/{scope}', 'PATH': context.scope_path(chain)})
    argv = ['run', '--rm', '--init', '--pull=never', '--security-opt', 'label=disable',
            *context.volume_args(mounts)]
    for key, value in env.items():
        argv += ['--env', f'{key}={value}']
    argv += [dom.image(scope), 'bash', '-euo', 'pipefail', f'/d/decl/scopes/{scope}/tools.sh']
    result = engine()(*argv, check=False)
    if result.returncode:
        raise Fail(f'tools.sh of scope {scope} failed:\n{result.stdout[-3000:]}{result.stderr[-3000:]}')

    def record(state):
        state[scope] = {'hash': wanted, 'manifest': manifest(dom.path('scopes', scope)), 'applied': time.time()}
    dom.update_state('tools', record)


# --------------------------------------------------------------------------
# Projects

def ensure_project(dom, project):
    """The project's data directory, and its declared repositories cloned (once)."""
    meta = dom.projects[project]
    data = dom.path('projects', project)
    storage().subvolume(data)
    if meta['scope'] not in dom.scopes:
        return
    for repo in meta.get('repos', []):
        if not isinstance(repo, dict):
            raise Fail(f'project {project}: each [[repos]] entry is a table')
        path = forge.repo_path(project, repo)
        if (data / path).exists():
            continue
        argv = forge.clone_command(project, repo)
        log(f'{dom.name}: cloning {repo["url"]} into project {project}'
            + (f' as {repo["account"]}' if repo.get('account') else ''))
        context.ensure_identity(dom)
        env = context.common_env(dom, meta['scope'])
        args = ['run', '--rm', '--pull=never', '--security-opt', 'label=disable',
                '-v', f'{dom.path("identity")}:/d/identity:rw', '-v', f'{data}:/d/projects/{project}:rw',
                '--workdir', f'/d/projects/{project}']
        for key, value in env.items():
            args += ['--env', f'{key}={value}']
        result = engine()(*args, dom.image(meta['scope']), *argv, check=False)
        if result.returncode:
            raise Fail(f'clone of {repo["url"]} failed:\n{result.stderr[-2000:]}')


# --------------------------------------------------------------------------
# Declarations: a git history, optionally pushed to a backup remote

def _git(dom):
    git = config.get().git
    if not git:
        return None
    return [git, '-C', str(dom.decl), '-c', 'user.name=domain-reconciler',
            '-c', 'user.email=domain-reconciler@localhost', '-c', 'commit.gpgsign=false']


def commit_decl(dom, message):
    git = _git(dom)
    if not git:
        return
    if not (dom.decl / '.git').exists():
        run([*git, 'init', '-q', '-b', 'main'], capture_output=True)
    run([*git, 'add', '-A'], capture_output=True)
    if run([*git, 'diff', '--cached', '--quiet'], check=False).returncode:
        run([*git, 'commit', '-q', '-m', message], capture_output=True)
    backup_push(dom, git)


def backup_push(dom, git):
    """Best effort: push the declarations to branch decl-<domain> of remote `origin`, if set."""
    if run([*git, 'remote', 'get-url', 'origin'], check=False, capture_output=True).returncode:
        return
    result = run([*git, 'push', '-q', 'origin', f'HEAD:refs/heads/decl-{dom.name}'],
                 check=False, capture_output=True, text=True, timeout=120)
    if result.returncode:
        log(f'{dom.name}: backup push failed (retried on the next change): {result.stderr.strip()[-300:]}')


# --------------------------------------------------------------------------
# apply

def apply(dom):
    """Returns the scopes built. Problems of single services don't fail the apply (they are
    recorded and shown by `domain status`); problems of the declarations do."""
    if dom.problems:
        raise Fail('declaration problems:\n  ' + '\n  '.join(dom.problems))
    dom.lock()                       # validates and locks new ports and allocations
    for sub in DATA_DIRS:
        dom.path(sub).mkdir(parents=True, exist_ok=True)
    context.ensure_identity(dom)
    for scope in dom.order():        # pin declaration hashes now (see Domain.scope_hash)
        dom.scope_hash(scope)
    built = set()
    for scope in dom.order():
        storage().subvolume(dom.path('scopes', scope))
        build_scope(dom, scope, built)
        run_tools(dom, scope)
    for project in dom.projects:
        ensure_project(dom, project)
    for cache in dom.caches:
        if dom.cache_users(cache):
            storage().subvolume(dom.path('caches', cache))
    for tool in dom.tools:
        if dom.tool_users(tool):
            tools.ensure(dom, tool)
    tools.archive_unused(dom)
    problems = services.apply(dom)
    dom.save_state('service-problems', problems)
    commit_decl(dom, 'apply')
    return built


def record_apply(dom, error=None):
    dom.save_state('apply', {'time': time.time(), 'ok': error is None, 'error': error})


def apply_and_record(dom):
    try:
        built = apply(dom)
    except Fail as exc:
        record_apply(dom, str(exc))
        raise
    record_apply(dom)
    log(f'{dom.name}: applied' + (f' (built: {", ".join(sorted(built))})' if built else ''))
    return built


# --------------------------------------------------------------------------
# reap and watch

def reap():
    """Remove session containers whose launcher is gone; prune what ages out."""
    for name, labels in engine().containers('domain.session=1', all=True):
        pid, _, start = labels.get('domain.launcher', '').partition(':')
        if pid.isdigit() and proc_start(pid) != start:
            log(f'reap: launcher {pid} of {name} is gone; removing the session container')
            engine().remove(name)
    for domain in all_domains():
        try:
            dom = Domain(domain)
            tools.archive_unused(dom)
            cutoff = time.time() - ARCHIVE_RETENTION_DAYS * 86400
            folder = dom.path('archive', 'tools')
            for archive in folder.glob('*.tar.zst') if folder.is_dir() else []:
                if archive.stat().st_mtime < cutoff:
                    archive.unlink()
                    log(f'reap: {domain}: deleted archive {archive.name} (older than {ARCHIVE_RETENTION_DAYS:g} days)')
            snapshots.prune(dom)
            snapshots.prune_shared_tmp(dom)
        except Fail as exc:
            log(f'reap: {domain}: {exc}')


def fingerprint(directory):
    entries = []
    for path in sorted(directory.rglob('*')):
        if '.git' in path.relative_to(directory).parts:
            continue
        try:
            info = path.lstat()
        except OSError:
            continue
        entries.append(f'{path}:{info.st_size}:{info.st_mtime_ns}')
    return sha(*entries)


def watch(settle=3.0, interval=2.0):
    """The reconciler loop: apply a domain once its declarations stop changing for `settle`
    seconds; host links every 30 s; device brokers in a thread."""
    log('domain reconciler started')
    broker = devices.Broker()
    threading.Thread(target=broker.serve, daemon=True).start()
    applied, pending = {}, {}
    next_keepalive = 0.0
    root = config.get().root
    while True:
        if time.monotonic() >= next_keepalive:
            next_keepalive = time.monotonic() + 30
            services.keepalive()
        for domain in all_domains():
            current = fingerprint(root / domain / 'decl')
            if applied.get(domain) == current:
                continue
            seen, since = pending.get(domain, (None, 0))
            if seen != current:
                pending[domain] = (current, time.monotonic())
                continue
            if time.monotonic() - since < settle:
                continue
            try:
                apply_and_record(Domain(domain))
            except Exception as exc:  # noqa: BLE001 - keep the reconciler alive on any bad declaration
                log(f'{domain}: apply failed: {exc}')
                try:
                    record_apply(Domain(domain), str(exc))
                except Exception:  # noqa: BLE001
                    pass
            # Record the fingerprint from before the apply: changes made while it ran (an edit,
            # or the apply's own git commit, which fingerprint() ignores) are picked up next round.
            applied[domain] = current
            pending.pop(domain, None)
        time.sleep(interval)
