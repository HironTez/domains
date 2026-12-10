"""Reconciling: make a domain's data, images, tools and services match its declarations.

`domain apply DOMAIN` runs it once; the reconciler (`domain watch`, a service-manager unit that
`domain install` sets up) applies a domain a few seconds after its declarations stop changing,
re-creates host links every 30 s and serves the device brokers. `domain reap` (a timer) removes
session containers whose launcher is gone and prunes snapshots, archives and /d/tmp.
"""
import os
import re
import stat
import subprocess
import threading
import time

from . import config, context, devices, forge, services, snapshots, tools
from .model import Domain, all_domains
from .platform import engine, storage
from .util import (ASIDE_ADVICE, NO_SYS_ADMIN, Fail, file_lock, label_args, log, proc_start, remove,
                   build_copy, decl_bytes, decl_files, read_decl, run, sha, escape_name)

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
    lines = read_decl(directory / 'Containerfile').splitlines()
    if not any(line.strip().upper().startswith('FROM ') for line in lines):
        raise Fail(f'scope {scope}: its Containerfile needs a `FROM parent` line (replaced by the '
                   'parent scope\'s image, or the domain image for a root scope)')
    with build_copy(dom, directory) as ctx:
        result = engine()('build', '--pull=never' if parent else '--pull=missing', '--from', base,
                          '--label', f'domain.hash={wanted}', '--label', f'domain.domain={dom.name}',
                          '--label', f'domain.scope={scope}', '-t', dom.image(scope),
                          '-f', str(ctx / 'Containerfile'), str(ctx), check=False)
    if result.returncode:
        raise Fail(f'build of scope {scope} failed:\n{result.stdout[-3000:]}{result.stderr[-2000:]}')
    built.add(scope)
    return True


def run_tools(dom, scope):
    """Run a scope's tools.sh (installs into /d/scopes/<scope>) when it or its helper files
    changed. The scope's tools directory is snapshotted first."""
    directory = dom.decl / 'scopes' / scope
    script = directory / 'tools.sh'
    if not os.path.lexists(script):
        return
    # tools.sh plus the helper files it installs (everything but the image's inputs): a fixed
    # helper must re-run tools.sh, or the old copy stays installed in the scope. Read as a build
    # context is (decl_files): no link followed.
    wanted = sha(decl_bytes(script), *(rel.encode('utf-8', 'surrogateescape') + b'\0' + data for rel, data in
                                       decl_files(directory, ('tools.sh', 'Containerfile', 'scope.toml'))))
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
    argv = ['run', '--rm', '--init', '--pull=never', '--security-opt', 'label=disable', *NO_SYS_ADMIN,
            *label_args(dom.name), *context.volume_args(mounts)]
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
        args = ['run', '--rm', '--pull=never', '--security-opt', 'label=disable', *NO_SYS_ADMIN,
                *label_args(dom.name), '-v', f'{dom.path("identity")}:/d/identity:rw', '-v', f'{data}:/d/projects/{project}:rw',
                '--workdir', f'/d/projects/{project}']
        for key, value in env.items():
            args += ['--env', f'{key}={value}']
        result = engine()(*args, dom.image(meta['scope']), *argv, check=False)
        if result.returncode:
            raise Fail(f'clone of {repo["url"]} failed:\n{result.stderr[-2000:]}')


# --------------------------------------------------------------------------
# Declarations: a git history, optionally pushed to a backup remote

def _git(dom):
    """git for the declarations: the git directory in data/state, the work tree decl/. No hooks
    and no fsmonitor, whatever a configuration says."""
    git = config.get().git
    if not git:
        return None
    return [git, '--git-dir', str(dom.decl_git), '--work-tree', str(dom.decl),
            '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false',
            '-c', 'maintenance.auto=false', '-c', 'gc.auto=0',
            '-c', 'user.name=domain-reconciler', '-c', 'user.email=domain-reconciler@localhost',
            '-c', 'commit.gpgsign=false']


def ensure_decl_git(dom):
    """The declarations' history in data/state/decl.git, made empty if missing. An older decl/.git
    is never read (context.ensure_decl_dotgit sets it aside). Refuse (context.ensure_decl_dotgit)
    while containers of an older version run: no git runs then. Fail if it can't be made (tried
    again at the next commit). All under the lock: a second reconciler never sees it half made.
    The caller points decl/.git at it (context.ensure_decl_dotgit)."""
    try:
        context.ensure_decl_dotgit(dom)     # first: an older decl/.git is set aside
    except context.Refuse:
        # The history is out of sessions' reach either way, but not out of the reach of an older
        # version's containers.
        try:
            wait = dom.uncovered_containers(check=True)
        except Fail:
            wait = True
        if wait:
            raise
    with file_lock(context.decl_git_lock(dom)):
        if context.has_history(dom):
            return
        if os.path.lexists(dom.decl_git):
            raise Fail(f'{dom.name}: {dom.decl_git} exists but has no HEAD: move it away by hand (the '
                       f'declarations are not recorded until then). {ASIDE_ADVICE}')
        fresh = context.decl_git_fresh(dom)
        try:
            fresh.parent.mkdir(parents=True, exist_ok=True)
            _init_history(config.get().git, fresh, {**os.environ, **GIT_ENV})
            fresh.rename(dom.decl_git)
        except (OSError, subprocess.CalledProcessError) as exc:
            remove(fresh, strict=False)
            raise Fail(f'{dom.name}: cannot create the declarations\' history ({_said(exc)}); '
                       'tried again at the next commit') from None
        except BaseException:
            remove(fresh, strict=False)
            raise
    gitdir = dom.decl_git
    log(f'{dom.name}: the declarations\' history starts in {gitdir}, with no backup remote. To push it to '
        f'branch decl-{dom.name} of a repository: git --git-dir {gitdir} remote add origin <url> (and, to '
        f'push as one GitHub account of gh: git --git-dir {gitdir} config github.account <login>)')


def _said(exc):
    """What a failure said, briefly: git's own words if it was git."""
    if isinstance(exc, subprocess.CalledProcessError):
        said = ((exc.stderr or b'') + (exc.stdout or b'')) if isinstance(exc.stderr, bytes) else b''
        return escape_name(said.decode(errors='replace').strip()[-300:]) or f'git exited with {exc.returncode}'
    return exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)


def _init_history(git, path, env):
    """An empty history at PATH; what an interrupted start left there is removed first."""
    remove(path)
    for argv in ([git, 'init', '-q', '--bare', '-b', 'main', str(path)],
                 [git, '--git-dir', str(path), 'config', 'core.bare', 'false']):
        run(argv, capture_output=True, env=env, cwd=path.parent)
    (path / 'info').mkdir(exist_ok=True)
    (path / 'info' / 'exclude').write_text(f'/{context.OLD_DOTGIT}*\n', encoding='utf-8')   # git status by hand


# Sessions write the work tree, including .gitattributes: without the user's global and the
# system configuration, no filter driver or attributes file they define can be selected. In the
# C locale: what git says is read. Replace refs never change what history git sees.
GIT_ENV = {'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_ATTR_NOSYSTEM': '1',
           'GIT_NO_REPLACE_OBJECTS': '1', 'LC_ALL': 'C', 'LANGUAGE': ''}
GITHUB_LOGIN = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})')


def commit_decl(dom, message):
    git = _git(dom)
    if not git:
        return
    try:
        ensure_decl_git(dom)
    except context.Refuse as exc:   # no git runs until it is safe: recorded at a later change
        log(f'{dom.name}: not recorded in the declarations\' history now (at the next change): {exc}')
        return
    env = {**os.environ, **GIT_ENV}
    nested = nested_repos(dom.decl)
    if nested:
        log(f'{dom.name}: not recorded in the declarations\' history (git repositories inside '
            f'decl/): {", ".join(map(escape_name, nested))}; sessions can write them: do not run git in them')
    # In decl/ whatever the caller's directory (which may be one this removes).
    run([*git, 'add', '-A', '--', ':(top)', f':(top,exclude,glob){context.OLD_DOTGIT}*/**',
         *(f':(top,exclude,literal){n}' for n in nested)],
        capture_output=True, env=env, cwd=dom.decl)
    # Drop gitlinks (recorded by git run by hand) and what was recorded under a directory that has
    # since become a repository: the history shows it gone, not frozen.
    # Paths as bytes (any file name), relative to decl/.
    entries = run([*git, 'ls-files', '-s', '-z', '--full-name', '--', ':(top)'], capture_output=True,
                  env=env, cwd=dom.decl).stdout
    under = [os.fsencode(n) for n in nested]
    drop = [path for mode, _, path in (e.partition(b'\t') for e in entries.split(b'\0') if e)
            if mode.startswith(b'160000 ') or any(path == n or path.startswith(n + b'/') for n in under)]
    if drop:
        run([*git, 'update-index', '-z', '--force-remove', '--stdin'], input=b'\0'.join(drop) + b'\0',
            capture_output=True, env=env, cwd=dom.decl)
    if run([*git, 'diff', '--cached', '--quiet', '--no-ext-diff', '--no-textconv'], check=False, env=env,
           cwd=dom.decl).returncode:
        run([*git, 'commit', '-q', '--no-verify', '-m', message], capture_output=True, env=env, cwd=dom.decl)
        _keep_packed(dom, git, env)
    # git status by hand in decl/ compares against this commit.
    try:
        context.ensure_decl_dotgit(dom, index=True)     # never into a decl/.git sessions may have made
    except Fail as exc:
        log(f'{dom.name}: decl/.git/index not refreshed (at the next start then): {exc}')
        try:
            context.decl_git_index_stale(dom).touch()
        except OSError:
            pass
    backup_push(dom, git)   # with the user's configuration: its credential helper (no filters run)


# Loose objects the history may gather before they are packed (git's own gc is off for it).
LOOSE_LIMIT = 2000


def _keep_packed(dom, git, env):
    """Pack the history's loose objects past LOOSE_LIMIT (repack -d also removes the packed loose
    ones). Failures are said, not raised: the commit is made."""
    counted = run([*git, 'count-objects'], check=False, capture_output=True, env=env, cwd=dom.decl)
    loose = counted.stdout.split()[:1] if counted.returncode == 0 else []
    if not (loose and loose[0].isdigit()):
        log(f'{dom.name}: the declarations\' history\'s objects could not be counted (so not packed): '
            f'{(counted.stderr or b"").decode(errors="replace").strip()[-300:]}')
    elif int(loose[0]) > LOOSE_LIMIT:
        packed = run([*git, 'repack', '-d', '-q'], check=False, capture_output=True, env=env, cwd=dom.decl)
        if packed.returncode:
            log(f'{dom.name}: the declarations\' history could not be packed: '
                f'{(packed.stderr or b"").decode(errors="replace").strip()[-300:]}')


def nested_repos(top):
    """Directories under TOP (decl/) that git takes for repositories of their own. Sessions can
    write parts of decl/: for such a directory `git add` runs `git status` in it, with that
    repository's configuration (filters, fsmonitor), so it would run commands a session planted.
    They are never recorded. The test is wider than git's (a .git directory with HEAD, a file
    starting `gitdir:`, a link); any other .git entry git ignores, and records the rest."""
    found = []
    for root, dirs, _ in os.walk(top):
        rel = os.path.relpath(root, top)
        if rel == '.':
            dirs[:] = [x for x in dirs if x != '.git' and not x.startswith(context.OLD_DOTGIT)]
        elif _repo_marker(os.path.join(root, '.git')):
            found.append(rel)
            dirs[:] = []
    return sorted(found)


def _repo_marker(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0))
    except FileNotFoundError:
        return False
    except OSError:     # a link (ELOOP), which git follows; or unreadable, where `git add` aborts
        return True
    try:
        mode = os.fstat(fd).st_mode
        if stat.S_ISDIR(mode):
            return os.path.lexists(os.path.join(path, 'HEAD'))
        return stat.S_ISREG(mode) and os.read(fd, 7) == b'gitdir:'
    finally:
        os.close(fd)


def backup_push(dom, git):
    """Best effort: push the declarations to branch decl-<domain> of remote `origin`, if set. With
    github.account set (a login of gh, set by hand), only that account's token (`gh auth token
    --user`) is used, never another credential helper."""
    if run([*git, 'remote', 'get-url', 'origin'], check=False, capture_output=True, cwd=dom.decl).returncode:
        return
    account = run([*git, 'config', '--local', '--get', 'github.account'], check=False, capture_output=True,
                  text=True, cwd=dom.decl).stdout.strip()
    if GITHUB_LOGIN.fullmatch(account):
        helper = ('!f() { test "$1" = get || exit 0; echo username=%s; '
                  'printf "password=%%s\\n" "$(gh auth token --user %s)"; }; f' % (account, account))
        git = [*git, '-c', 'credential.https://github.com.helper=',
               '-c', f'credential.https://github.com.helper={helper}',
               '-c', f'credential.https://github.com.username={account}', '-c', 'credential.useHttpPath=true']
    result = run([*git, 'push', '-q', '--no-verify', 'origin', f'HEAD:refs/heads/decl-{dom.name}'],
                 check=False, capture_output=True, text=True, timeout=120, cwd=dom.decl)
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
        except Exception as exc:    # noqa: BLE001 - its sessions write its declarations: never stop the others
            log(f'reap: {domain}: {exc}')


def fingerprint(directory):
    entries = []
    for path in sorted(directory.rglob('*')):
        rel = path.relative_to(directory).parts
        if '.git' in rel or rel[0].startswith(context.OLD_DOTGIT):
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
            try:
                current = fingerprint(root / domain / 'decl')
            except Exception as exc:    # noqa: BLE001 - its sessions write its declarations: never stop the others
                if pending.get(domain, (None,))[0] != 'unreadable':
                    log(f'{domain}: its declarations can\'t be listed: {exc}')
                pending[domain] = ('unreadable', time.monotonic())
                continue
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
