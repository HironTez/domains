"""Services: long-running containers of a domain, on this machine or on one of its hosts.

    # decl/services/<name>.toml
    host = "local"                  # default; or a host of the domain ([hosts.<name>] in domain.toml)

    # What runs, exactly one of:
    project = "app"                 # this machine only: in the project's context (its scope image,
    command = ["npm", "start"]      #   mounts and tools), like a project session; `workdir` is
    workdir = "server"              #   relative to the project's home
    image = "docker.io/library/postgres:17@sha256:<digest>"     # a pinned image
    containerfile = "db.Containerfile"  # next to the .toml; build context: decl/services/<name>/
    [build]                         # an image built from a commit of a project's repository
    project = "app"                 #   (git archive of `ref`, so uncommitted changes never ship)
    repo = "app"                    #   the repository's directory in the project
    ref = "main"                    #   default HEAD
    containerfile = "api.Containerfile"     # in decl/services/, default <name>.Containerfile

    ports = [28742, "28743:80"]     # HOST or "HOST:CONTAINER"; HOST in the domain's port range
    reach = [28750]                 # ports of this machine's loopback the service reaches on its
                                    #   own localhost (other services of the domain, shared ones)
    env = { LOG_LEVEL = "info" }
    secrets = ["API_KEY"]           # names only: values are set with `domain service secret`
    volumes = { data = "/var/lib/postgresql/data" }     # NAME = container path
    memory = "512m"
    user = "999:999"
    podman_args = ["--health-cmd=pg_isready"]           # allowlisted options (ARGS)
    backup = { command = ["pg_dumpall", "-U", "postgres"], keep = 28, suffix = "sql",
               verify = "PostgreSQL database cluster dump complete" }
    consumers = ["dev"]             # shared domains only: domains whose sessions reach it

Wherever a service runs, its ports end up on this machine's 127.0.0.1: services here publish
there, services on another host publish on that host's loopback and the host's link forwards
them (hosts/). So a domain's sessions reach every service of the domain on localhost:PORT.

This machine runs services as service-manager units (`domain service run` execs Podman); other
hosts run them through their `dsvc` agent, which gets a JSON spec (remote_spec). Declared
secrets that aren't set get a random value when the service first starts.
"""
import hashlib
import io
import json
import os
import re
import secrets as tokens
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

from . import config
from . import hosts as hostmod
from .model import Domain, all_domains, state_of
from .platform import Unit, engine, manager, storage
from .util import (NO_SYS_ADMIN, ENV_NAME, label_args, NAME, RESERVED_ENV, SECRET_NAME, Fail, env_file_names, file_lock, log, parse_ports,
                   decl_bytes, decl_files, escape_name, run, sha, split_target, string_list, tree_sha,
                   update_env_file)

KEYS = {'host', 'project', 'image', 'containerfile', 'build', 'command', 'workdir', 'ports', 'reach',
        'env', 'secrets', 'volumes', 'memory', 'user', 'podman_args', 'backup', 'consumers'}
SOURCES = ('project', 'image', 'containerfile', 'build')
PINNED = re.compile(r'[a-z0-9./:_-]+@sha256:[0-9a-f]{64}')
FILE = re.compile(r'[A-Za-z0-9._-]+')
REF = re.compile(r'[A-Za-z0-9._/@{}^~-]+')
VOLUME = re.compile(r'[a-z0-9][a-z0-9_-]{0,62}')
VOLUME_PATH = re.compile(r'/[A-Za-z0-9._/-]*')
MEMORY = re.compile(r'[0-9]+[kmgKMG]?')
USER = re.compile(r'[0-9]{1,10}(:[0-9]{1,10})?')
# Options a declaration may add to `podman run` (the agents on other hosts check the same list).
ARGS = re.compile(r'--(health-cmd|health-interval|health-retries|health-timeout|health-start-period|'
                  r'workdir|entrypoint|stop-timeout|shm-size|read-only|init|tmpfs)(=[^\n]*)?')
ACTIONS = ('list', 'status', 'logs', 'start', 'restart', 'stop', 'rm', 'purge', 'secrets', 'secret',
           'seed', 'backup', 'backups', 'expose', 'run')
STOP_NOTE = ('note: a stopped service starts again with the next apply of the declarations; '
             'to stop it for good, remove its declaration')


def unit_name(domain, service):
    return f'domain-svc-{domain}.{service}'


def container_name(domain, service):
    return f'domain-svc-{domain}.{service}'


def label(s):
    return f'{s["domain"]}/{s["name"]}' + ('' if s['host'] == config.LOCAL else f' (on {s["host"]})')


# --------------------------------------------------------------------------
# Ports of other domains, shared services

def _foreign_ranges(dom):
    """{domain: [low, high]}: the locked port ranges of every other domain."""
    found = {}
    for other in all_domains():
        if other == dom.name:
            continue
        try:
            ports = state_of(other, 'lock').get('ports')
        except Fail as exc:
            log(str(exc))
            continue
        if ports:
            found[other] = ports
    return found


def consumer_services(dom):
    """[(shared domain, service, port)]: ports of shared-domain services that list `dom` in
    `consumers`. They are on this machine's loopback wherever the service runs."""
    found = set()
    for other in all_domains():
        if other == dom.name:
            continue
        try:
            shared = Domain(other)
            if not shared.config.get('shared'):
                continue
            low, high = state_of(other, 'lock').get('ports') or (1, 0)
        except Exception as exc:    # noqa: another domain's declarations (its sessions write them)
            log(f'{other}: {exc}')
            continue
        for name, meta in shared.services.items():
            consumers = meta.get('consumers', [])
            if not isinstance(consumers, list):
                log(f'{other}/{escape_name(name)}: consumers must be a list of domains')
                continue
            if dom.name not in consumers:
                continue
            try:
                found |= {(other, name, h) for h, _ in parse_ports(f'{other}/{name}', meta.get('ports', []), low, high)}
            except Fail as exc:
                log(str(exc))
    return sorted(found)


def consumer_ports(dom):
    return sorted({port for _, _, port in consumer_services(dom)})


# --------------------------------------------------------------------------
# Declarations

def spec(dom, name):
    """The validated declaration of a service (raises Fail)."""
    meta = dom.services.get(name)
    if meta is None:
        raise Fail(f'{dom.name}/{name}: no such service (decl/services/{name}.toml)')
    what = f'service {dom.name}/{name}'
    host = meta.get('host', config.LOCAL)
    if not isinstance(host, str) or not NAME.fullmatch(host):
        raise Fail(f'{what}: bad host {host!r}')
    kind = None
    if host != config.LOCAL:
        if host not in dom.config.get('hosts', {}):
            raise Fail(f'{what}: {host} is not a host of {dom.name} (declare [hosts.{host}] in decl/domain.toml)')
        kind = hostmod.get(host).kind
    options = dict(kind.service_options) if kind else {}
    unknown = set(meta) - KEYS - set(options)
    if unknown:
        raise Fail(f'{what}: unknown keys {", ".join(sorted(unknown))}')
    sources = [k for k in SOURCES if k in meta]
    if len(sources) != 1:
        raise Fail(f'{what}: needs exactly one of project = "...", image = "...", containerfile = "..." or [build]')
    source = sources[0]
    command = string_list(f'{what}: command', meta.get('command', []))
    s = {'domain': dom.name, 'name': name, 'host': host, 'source': source, 'project': None, 'image': None,
         'containerfile': None, 'build': None, 'command': command, 'workdir': ''}

    if source == 'project':
        if kind:
            raise Fail(f'{what}: project services run on this machine, in the working tree; on host '
                       f'{host}, build an image from a commit instead ([build])')
        project = meta['project']
        if project not in dom.projects:
            raise Fail(f'{what}: {project!r} is not a project of {dom.name}')
        if dom.projects[project].get('scope') not in dom.scopes:
            raise Fail(f'{what}: project {project} has no valid scope')
        if not command:
            raise Fail(f'{what}: a project service needs command = [...]')
        workdir = str(meta.get('workdir', ''))
        if workdir.startswith('/') or '..' in workdir.split('/'):
            raise Fail(f'{what}: workdir must be relative to the project home')
        s.update(project=project, workdir=workdir)
    elif 'workdir' in meta:
        raise Fail(f'{what}: workdir is for project services (images: podman_args = ["--workdir=..."])')
    if source == 'image':
        if not isinstance(meta['image'], str) or not PINNED.fullmatch(meta['image']):
            raise Fail(f'{what}: image must be pinned: "name[:tag]@sha256:<digest>"')
        s['image'] = meta['image']
    elif source == 'containerfile':
        cf = meta['containerfile']
        if not isinstance(cf, str) or not FILE.fullmatch(cf) or not (dom.decl / 'services' / cf).is_file():
            raise Fail(f'{what}: containerfile must name a file next to {name}.toml')
        s['containerfile'] = cf
    elif source == 'build':
        s['build'] = _build_decl(dom, name, what, meta['build'])

    entries = meta.get('ports', [])
    if not isinstance(entries, list):
        raise Fail(f'{what}: ports must be a list')
    low, high = dom.port_range() if entries or kind else (1, 0)
    s['publish'] = parse_ports(what, entries, low, high)
    s['ports'] = [h for h, _ in s['publish']]
    reach = meta.get('reach', [])
    if not isinstance(reach, list) or not all(isinstance(p, int) and not isinstance(p, bool)
                                              and 1 <= p <= 65535 for p in reach):
        raise Fail(f'{what}: reach must be a list of port numbers')
    s['reach'] = sorted(set(reach))
    foreign = _foreign_ranges(dom) if reach else {}
    granted = None
    for port in s['reach']:
        owner = next((d for d, (lo, hi) in foreign.items() if lo <= port <= hi), None)
        if owner:
            granted = set(consumer_ports(dom)) if granted is None else granted
            if port not in granted:
                raise Fail(f'{what}: port {port} belongs to domain {owner} (it can list '
                           f'{dom.name} in the consumers of that service)')

    env = meta.get('env', {})
    if not isinstance(env, dict):
        raise Fail(f'{what}: env must be a table')
    s['env'] = {}
    for key, value in env.items():
        value = str(value).lower() if isinstance(value, bool) else str(value)
        if not ENV_NAME.fullmatch(key) or '\n' in value or '\0' in value:
            raise Fail(f'{what}: bad env entry {key!r}')
        if RESERVED_ENV.fullmatch(key):    # set by the launcher (session-init trusts them)
            log(f'{what}: env {key} ignored (DOMAIN and DOMAIN_* are set by the launcher)')
            continue
        s['env'][key] = value
    s['secrets'] = string_list(f'{what}: secrets', meta.get('secrets', []))
    for key in s['secrets']:
        if not SECRET_NAME.fullmatch(key):
            raise Fail(f'{what}: bad secret name {key!r} (a variable name, not DOMAIN or DOMAIN_*)')
    both = set(s['secrets']) & set(s['env'])
    if both:
        raise Fail(f'{what}: {", ".join(sorted(both))} both in env and secrets')
    volumes = meta.get('volumes', {})
    if not isinstance(volumes, dict) or not all(
            VOLUME.fullmatch(str(k)) and isinstance(v, str) and VOLUME_PATH.fullmatch(v)
            and '..' not in v.split('/') for k, v in volumes.items()):
        raise Fail(f'{what}: volumes map names (a-z, 0-9, _, -) to absolute container paths')
    if volumes and source == 'project':
        raise Fail(f'{what}: a project service has the project home; volumes are for images')
    if len(set(volumes.values())) != len(volumes):
        raise Fail(f'{what}: two volumes on one container path')
    s['volumes'] = dict(volumes)
    memory = meta.get('memory')
    if memory is not None and not MEMORY.fullmatch(str(memory)):
        raise Fail(f'{what}: memory must look like 512m')
    s['memory'] = str(memory) if memory is not None else None
    user = meta.get('user')
    if user is not None and not USER.fullmatch(str(user)):
        raise Fail(f'{what}: user must be "UID" or "UID:GID"')
    s['user'] = str(user) if user is not None else None
    s['args'] = string_list(f'{what}: podman_args', meta.get('podman_args', []))
    for arg in s['args']:
        if not ARGS.fullmatch(arg):
            raise Fail(f'{what}: podman_args {arg!r} not allowed (allowed: --health-*, --workdir, '
                       '--entrypoint, --stop-timeout, --shm-size, --read-only, --init, --tmpfs; as --option=value)')
    s['backup'] = _backup_decl(what, meta.get('backup'))
    s['consumers'] = string_list(f'{what}: consumers', meta.get('consumers', []))
    if s['consumers']:
        if not dom.config.get('shared'):
            raise Fail(f'{what}: consumers is only for services of a shared domain (shared = true)')
        unknown = [c for c in s['consumers'] if c == dom.name or c not in all_domains()]
        if unknown:
            raise Fail(f'{what}: unknown consumer domains {", ".join(unknown)}')
    s['options'] = {}
    for key, kind_type in options.items():
        if key in meta:
            if not isinstance(meta[key], kind_type):
                raise Fail(f'{what}: {key} must be a {kind_type.__name__}')
            s['options'][key] = meta[key]
    if kind:
        kind.validate_service(dom, name, remote_spec(s, ''))
    return s


def _build_decl(dom, name, what, build):
    if not isinstance(build, dict) or set(build) - {'project', 'repo', 'ref', 'containerfile'}:
        raise Fail(f'{what}: [build] takes project, repo, ref and containerfile')
    project, repo = build.get('project'), build.get('repo')
    if project not in dom.projects:
        raise Fail(f'{what}: build.project {project!r} is not a project of {dom.name}')
    if not isinstance(repo, str) or not FILE.fullmatch(repo) or repo in ('.', '..'):
        raise Fail(f'{what}: build.repo must name a directory in the project')
    ref = str(build.get('ref', 'HEAD'))
    if not REF.fullmatch(ref) or ref.startswith('-'):
        raise Fail(f'{what}: bad build.ref {ref!r}')
    cf = str(build.get('containerfile', f'{name}.Containerfile'))
    if not FILE.fullmatch(cf) or not (dom.decl / 'services' / cf).is_file():
        raise Fail(f'{what}: Containerfile {cf} missing in decl/services/')
    return {'project': project, 'repo': repo, 'ref': ref, 'containerfile': cf}


def _backup_decl(what, backup):
    if backup is None:
        return None
    if not isinstance(backup, dict) or set(backup) - {'command', 'keep', 'suffix', 'verify'}:
        raise Fail(f'{what}: backup takes command, keep, suffix and verify')
    command = string_list(f'{what}: backup.command', backup.get('command'), allow_empty=False) \
        if isinstance(backup.get('command'), list) else None
    if not command:
        raise Fail(f'{what}: backup.command must be a non-empty list of strings')
    keep = backup.get('keep', 28)
    if not isinstance(keep, int) or isinstance(keep, bool) or keep < 1:
        raise Fail(f'{what}: backup.keep must be a positive number')
    suffix = str(backup.get('suffix', 'dump'))
    if not FILE.fullmatch(suffix):
        raise Fail(f'{what}: bad backup.suffix')
    return {'command': command, 'keep': keep, 'suffix': suffix, 'verify': str(backup.get('verify', ''))}


def specs(dom, quiet=False):
    """(valid, problems): name -> spec of every valid service, name -> why for the others. A host
    port claimed by two services makes both invalid (they meet on this machine's loopback)."""
    valid, problems = {}, {}
    for name in dom.services:
        try:
            valid[name] = spec(dom, name)
        except Fail as exc:
            problems[name] = str(exc)
    owners = {}
    for name, s in valid.items():
        for port in s['ports']:
            owners.setdefault(port, []).append(name)
    for port, names in owners.items():
        if len(names) > 1:
            for name in names:
                problems[name] = f'service {dom.name}/{name}: port {port} is also used by {", ".join(n for n in names if n != name)}'
    for name in problems:
        valid.pop(name, None)
    if not quiet:
        for why in problems.values():
            log(why)
    return valid, problems


def remote_spec(s, image):
    """The JSON spec a host's agent gets (remote/dsvc.py)."""
    out = {'image': image, 'memory': s['memory'] or '512m',
           'ports': [{'host': h, 'container': c} for h, c in s['publish']],
           'reach': s['reach'], 'env': s['env'], 'secrets': s['secrets'],
           'volumes': {path: vol for vol, path in s['volumes'].items()},
           'command': s['command'], 'args': s['args'], **s['options']}
    if s['user'] is not None:
        out['user'] = s['user']
    if s['backup']:
        out['backup'] = s['backup']
    return out


def session_reach(dom, project=None):
    """Ports a session reaches on its localhost: every service of the domain (wherever it runs),
    shared services that list the domain as a consumer, and for a project session what that
    project's own services reach (developing the service needs the same reach)."""
    ports = set(consumer_ports(dom))
    valid, _ = specs(dom, quiet=True)
    for s in valid.values():
        ports |= set(s['ports'])
        if project and project in (s['project'], (s['build'] or {}).get('project')):
            ports |= set(s['reach'])
    return sorted(ports)


# --------------------------------------------------------------------------
# Images: pinned, built from decl/services/, built from a commit

def project_git(dom, project, repo, *args, text=True):
    """git in a project's repository, run in a throwaway container: never on this machine.

    Sessions write the repository, including .git/config, whose core.fsmonitor (git status) and
    filter drivers (git archive) are commands git runs; here the project is read-only, with no
    network and no capability."""
    scope = dom.projects[project]['scope']
    argv = engine().argv('run', '--rm', '-i', '--pull=never', '--network=none', '--read-only', '--cap-drop=all',
                         *label_args(dom.name),
                         '--security-opt', 'label=disable', '--security-opt', 'no-new-privileges',
                         '-v', f'{dom.path("projects", project)}:/d/projects/{project}:ro',
                         '--env', 'HOME=/tmp', '--env', 'GIT_NO_LAZY_FETCH=1',
                         dom.image(scope), 'git', '-c', 'safe.directory=*', '--no-optional-locks',
                         '-C', f'/d/projects/{project}/{repo}', *args)
    result = run(argv, check=False, capture_output=True, text=text)
    if result.returncode:
        err = result.stderr if text else result.stderr.decode(errors='replace')
        raise Fail(f'git {args[0]} in {project}/{repo} failed:\n{err[-2000:]}')
    return result.stdout


def resolve_build(dom, s):
    """[build] -> {rev, tag}: the commit `ref` names now; tag = commit + Containerfile hash."""
    b = s['build']
    rev = project_git(dom, b['project'], b['repo'], 'rev-parse', '--verify', f'{b["ref"]}^{{commit}}').strip()
    if not re.fullmatch(r'[0-9a-f]{40,64}', rev):
        raise Fail(f'{label(s)}: cannot resolve {b["ref"]!r} in {b["project"]}/{b["repo"]}')
    cf_hash = hashlib.sha256(decl_bytes(dom.decl / 'services' / b['containerfile'])).hexdigest()
    return {'rev': rev, 'tag': rev[:12] + cf_hash[:8]}


def _tar(files):
    """A tar of {arcname: bytes}."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w') as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), 0o644, 0
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _containerfile_context(dom, s):
    """decl/services/<name>/ (its regular files: decl_files, no link followed) plus the
    Containerfile, as a tar."""
    files = dict(decl_files(dom.decl / 'services' / s['name']))
    files['Containerfile'] = decl_bytes(dom.decl / 'services' / s['containerfile'])
    return _tar(files)


def _containerfile_tag(dom, s):
    return tree_sha(decl_bytes(dom.decl / 'services' / s['containerfile']), dom.decl / 'services' / s['name'])


def _build_context(dom, s, rev):
    b = s['build']
    archive = project_git(dom, b['project'], b['repo'], 'archive', '--format=tar', rev, text=False)
    buffer = io.BytesIO(archive)
    with tarfile.open(fileobj=buffer, mode='a') as tar:
        data = decl_bytes(dom.decl / 'services' / b['containerfile'])
        info = tarfile.TarInfo('Containerfile')
        info.size, info.mode = len(data), 0o644
        tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _image_plan(dom, s):
    """(tag, make_context) of a built image, or (None, None) for a pinned one."""
    if s['source'] == 'containerfile':
        return _containerfile_tag(dom, s), lambda: _containerfile_context(dom, s)
    if s['source'] == 'build':
        info = resolve_build(dom, s)
        return info['tag'], lambda: _build_context(dom, s, info['rev'])
    return None, None


def local_image(dom, s):
    """Make the image of a service on this machine exist (pull or build); returns its reference."""
    if s['source'] == 'project':
        return dom.image(dom.projects[s['project']]['scope'])
    if s['image']:
        if not engine().image_exists(s['image']):
            log(f'{label(s)}: pulling {s["image"]}')
            engine()('pull', '-q', s['image'])
        return s['image']
    tag, make = _image_plan(dom, s)
    repo = dom.service_image(s['name'])
    ref = f'{repo}:{tag}'
    if not engine().image_exists(ref):
        log(f'{label(s)}: building {ref}')
        with tempfile.TemporaryDirectory(prefix='domains-build-') as tmp:
            with tarfile.open(fileobj=io.BytesIO(make())) as tar:
                tar.extractall(tmp, filter='data')
            result = engine()('build', '--layers', '--label', f'domain.service={s["domain"]}/{s["name"]}',
                              '-t', ref, '-f', f'{tmp}/Containerfile', tmp, check=False)
            if result.returncode:
                raise Fail(f'{label(s)}: build failed:\n{(result.stdout + result.stderr)[-3000:]}')
        tags = engine()('images', '--filter', f'reference={repo}', '--format', '{{.Tag}}', check=False).stdout.split()
        for old in [t for t in tags if t != tag][1:]:       # keep the new image and one before it
            engine()('rmi', f'{repo}:{old}', check=False)
    return ref


def remote_image(dom, host, s):
    """Make the image of a service exist on its host (built there from a context sent from here,
    for that host's architecture); returns its reference there."""
    if s['image']:
        return s['image']
    tag, make = _image_plan(dom, s)
    ref = f'localhost/{host.kind.image_prefix}{s["name"]}:{tag}'
    if host.dsvc(dom, 'image-exists', s['name'], tag, check=False).returncode:
        log(f'{label(s)}: building {ref} on {host.name}')
        out = host.dsvc(dom, 'build', s['name'], tag, input=make(), timeout=3600).stdout.strip()
        if out:
            log(out.splitlines()[-1])
    return ref


# --------------------------------------------------------------------------
# This machine: a unit per service that runs `domain service run`

def local_unit(dom, s):
    argv, env = config.self_command()
    name = container_name(dom.name, s['name'])
    return Unit(unit_name(dom.name, s['name']),
                f'domains: service {dom.name}/{s["name"]} (decl/services/{s["name"]}.toml)',
                [*argv, 'service', 'run', f'{dom.name}/{s["name"]}'],
                stop_command=engine().argv('stop', '-t', '30', '--ignore', name), stop_timeout=60, env=env)


def secrets_file(dom, name):
    return dom.path('services', f'{name}.env')


def _fill_secrets(dom, s):
    """Declared secrets that aren't set get a random value (as on other hosts)."""
    path = secrets_file(dom, s['name'])
    for key in s['secrets']:
        if key not in env_file_names(path):
            update_env_file(path, key, tokens.token_hex(32))
            log(f'{label(s)}: secret {key} was not set; generated a random value')


def _expose(dom, s):
    """{host port: LAN port} of `domain service expose` (admin, this machine only)."""
    return {int(p): int(lan) for p, lan in dom.state('service-expose').get(s['name'], {}).items()
            if int(p) in s['ports']}


def local_argv(dom, name):
    """The `podman run` of a service on this machine (exec'd by its unit)."""
    from . import context
    s = spec(dom, name)
    if s['host'] != config.LOCAL:
        raise Fail(f'{label(s)} runs on host {s["host"]}, not here')
    inside = {c for _, c in s['publish']}
    # events to a file: with the journald backend every container event lands in the unit's log;
    # log driver none: conmon keeps no copy, the attached output reaches the unit's journal once.
    argv = engine().argv('--events-backend', 'file', 'run', '--rm', '--init', '--replace',
                         '--log-driver', 'none', '--name', container_name(dom.name, name), '--pull=never',
                         '--security-opt', 'label=disable', *NO_SYS_ADMIN,
                         *label_args(dom.name, {'domain.service': f'{dom.name}/{name}'}),
                         '--hosts-file', str(context.HOSTS_FILE),
                         *engine().network(set(s['reach']) - inside))
    lan = _expose(dom, s)
    for host_port, cont in s['publish']:
        if lan.get(host_port) != host_port:   # same number on the LAN: 0.0.0.0 covers loopback too
            argv += ['-p', f'127.0.0.1:{host_port}:{cont}']
    lan_inside = dict(s['publish'])
    for port, lan_port in lan.items():
        argv += ['-p', f'0.0.0.0:{lan_port}:{lan_inside[port]}']
    if s['memory']:
        argv += ['--memory', s['memory']]
    if s['user']:
        argv += ['--user', s['user']]
    argv += s['args']
    if secrets_file(dom, name).is_file():
        argv += ['--env-file', str(secrets_file(dom, name))]
    if s['project']:
        args, env, image = context.project_container(dom, s['project'], 'service', service=name)
        env.update(s['env'])
        argv += [*args, '--workdir', f'/d/projects/{s["project"]}/{s["workdir"]}'.rstrip('/')]
        argv += [f'--env={k}={v}' for k, v in env.items()]
        return argv + [image, context.INIT, *s['command']]
    for vol, path in s['volumes'].items():
        directory = dom.path('services', name, vol)
        directory.mkdir(parents=True, exist_ok=True)
        argv += ['-v', f'{directory}:{path}:U']      # :U: owned by the image's user inside
    env = {'TZ': context.host_timezone(), **s['env']}
    argv += [f'--env={k}={v}' for k, v in env.items()]
    image = dom.state('services').get(name, {}).get('image') or local_image(dom, s)
    return argv + [image, *s['command']]


def ensure_local(dom, s, force=False):
    """Install the unit, make the image, (re)start the service if anything about it changed
    (or `force`)."""
    unit = local_unit(dom, s)
    if manager().install(unit):
        manager().reload()
    image = local_image(dom, s)
    _fill_secrets(dom, s)
    want = sha(json.dumps(s, sort_keys=True), engine().image_id(image), json.dumps(_expose(dom, s), sort_keys=True))
    active = manager().is_active(unit.name)
    before = dom.state('services').get(s['name'], {})

    def record(state):
        state[s['name']] = {'hash': want, 'image': image}
    dom.update_state('services', record)      # before the start: `service run` reads the image
    if force or before.get('hash') != want or not active:
        manager().enable(unit.name)
        manager().restart(unit.name)
        log(f'{label(s)}: {"restarted" if active else "started"}')


def remove_local(dom, name):
    unit = unit_name(dom.name, name)
    manager().uninstall(unit)
    manager().reload()
    engine().remove(container_name(dom.name, name))

    def drop(state):
        state.pop(name, None)
    dom.update_state('services', drop)


# --------------------------------------------------------------------------
# Other hosts

def host_lock(dom, host_name):
    """Serialize changes to a domain's services on one host (applies, restarts, secrets): two
    builds of one service would share its build directory there."""
    return file_lock(dom.path('state', f'services-{host_name}.lock'),
                     waiting=f'{dom.name}: waiting for another change to the services on {host_name}')


def push(dom, host, s):
    """Make the host's spec of a service match the declaration (building its image if needed)."""
    image = remote_image(dom, host, s)
    host.dsvc(dom, 'put', s['name'], input=json.dumps(remote_spec(s, image), sort_keys=True))


def host_links(dom, valid):
    """{host: (forward, reverse)}: the ports to forward from each host of the domain to this
    machine (its services' ports) and back (what they reach that isn't on that host)."""
    found = {}
    for name in dom.lock().get('hosts', {}):
        mine = [s for s in valid.values() if s['host'] == name]
        forward = sorted({p for s in mine for p in s['ports']})
        reverse = sorted({p for s in mine for p in s['reach']} - set(forward))
        found[name] = (forward, reverse)
    return found


def link(dom, valid=None, only=None):
    """Make the port links of a domain's hosts match its services (connected hosts only)."""
    if valid is None:
        valid, _ = specs(dom, quiet=True)
    for name, (forward, reverse) in host_links(dom, valid).items():
        if only and name != only:
            continue
        try:
            host = hostmod.get(name)
            if host.connected():
                host.kind.link(host, dom, host.alloc(dom), forward, reverse)
        except Fail as exc:
            log(f'{dom.name}: links to {name}: {exc}')


def apply_host(dom, host, mine):
    """Push the declared services of a domain to one host; start changed or stopped ones. Never
    deletes: services no longer declared there stay until `domain service rm`."""
    def record(ok, error=None):
        def change(state):
            state[host.name] = {'time': time.time(), 'ok': ok, 'error': error}
        dom.update_state('hosts', change)
    if not host.connected():
        record(False, 'not connected')
        log(f'{dom.name}: host {host.name} not connected; its services were not applied')
        return
    errors = []
    with host_lock(dom, host.name):
        out = host.kind.prepare(host, dom, host.alloc(dom))
        if out:
            log(f'{dom.name}: {host.name}: {out}')
        for s in mine.values():
            try:
                push(dom, host, s)
                out = host.dsvc(dom, 'ensure', s['name']).stdout.strip()
                if out:
                    log(f'{label(s)}: {out.splitlines()[-1]}')
            except Fail as exc:
                errors.append(str(exc))
                log(str(exc))
    record(not errors, '; '.join(errors)[-500:] or None)


def remote_states(dom, host):
    """{name: {state, since, ports, ...}} of the domain's services on a host."""
    return {e['name']: e for e in host.kind.parse_list(host.dsvc(dom, 'list').stdout)}


# --------------------------------------------------------------------------
# Applying a domain's declarations; the reconciler's keepalive

def apply(dom):
    """Make every service of the domain match its declaration. Returns the problems."""
    valid, problems = specs(dom)
    state = dom.state('services')
    for name in state:                     # units of services no longer declared on this machine
        s = valid.get(name)
        if name in problems and dom.services.get(name, {}).get('host', config.LOCAL) == config.LOCAL:
            continue                       # declared here but invalid: keep the running one
        if s is None or s['host'] != config.LOCAL:
            log(f'{dom.name}/{name}: no longer declared on this machine; stopping its unit (its data stays)')
            remove_local(dom, name)
    by_host = {}
    for s in valid.values():
        by_host.setdefault(s['host'], {})[s['name']] = s
    for s in by_host.pop(config.LOCAL, {}).values():
        try:
            ensure_local(dom, s)
        except Fail as exc:
            problems[s['name']] = str(exc)
            log(str(exc))
    for name, mine in by_host.items():
        try:
            apply_host(dom, hostmod.get(name), mine)
        except Fail as exc:
            log(f'{dom.name}: host {name}: {exc}')
            problems[f'host {name}'] = str(exc)
    link(dom, valid)
    return problems


def keepalive():
    """Every 30 s (reconciler): re-create links a reconnect or a reboot lost."""
    domains = []
    for domain in all_domains():
        try:
            dom = Domain(domain)
            domains.append(dom)
            if dom.state('lock').get('hosts'):
                link(dom)
        except Exception as exc:  # noqa: BLE001 - never stop the reconciler over one domain
            log(f'{domain}: keepalive: {exc}')
    for name in hostmod.configured():
        try:
            host = hostmod.get(name)
            if host.connected():
                host.kind.keepalive(host, domains)
        except Exception as exc:  # noqa: BLE001
            log(f'host {name}: keepalive: {exc}')


# --------------------------------------------------------------------------
# State, readiness

def alive(dom, s):
    """True if the service runs, else a short description of its state."""
    if s['host'] == config.LOCAL:
        return manager().state(unit_name(dom.name, s['name']))
    host = hostmod.get(s['host'])
    if not host.connected():
        return f'{host.name} not connected'
    entry = remote_states(dom, host).get(s['name'])
    if entry is None:
        return f'not on {host.name}'
    return True if entry['state'] == 'running' else entry['state']


def port_ready(port, patience=1.5):
    """Does a server answer on 127.0.0.1:PORT? Forwarders (adb forward, ssh -L, pasta) accept a
    connection even when nothing listens behind them, then close it at once; a server keeps it
    open (or sends a banner)."""
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=2) as conn:
            conn.settimeout(patience)
            try:
                return conn.recv(1) != b''
            except socket.timeout:
                return True
    except OSError:
        return False


def wait_ready(what, ports, check, wait, hint):
    """Wait until check() is True and every port answers, twice in a row (a crash-looping
    container is briefly running); print the outcome. Returns whether it became ready."""
    deadline = time.monotonic() + wait
    streak = 0
    while True:
        state = check()
        pending = [p for p in ports if not port_ready(p)] if state is True else list(ports)
        streak = streak + 1 if state is True and not pending else 0
        if streak == 2:
            where = f', answering on {", ".join(f"127.0.0.1:{p}" for p in ports)}' if ports else ''
            print(f'{what}: running{where}')
            return True
        if time.monotonic() >= deadline:
            why = state if state is not True else 'nothing answers on port ' + ', '.join(map(str, pending))
            print(f'{what}: NOT ready after {wait} s ({why}); see `{hint}`')
            return False
        time.sleep(2)


# --------------------------------------------------------------------------
# Secrets (values never in declarations, never printed)

def read_hidden(prompt):
    import termios
    old = termios.tcgetattr(0)
    quiet = termios.tcgetattr(0)
    quiet[3] &= ~termios.ECHO
    try:
        termios.tcsetattr(0, termios.TCSAFLUSH, quiet)
        print(prompt, end='', file=sys.stderr, flush=True)
        return sys.stdin.readline()
    finally:
        termios.tcsetattr(0, termios.TCSAFLUSH, old)
        print(file=sys.stderr)


def secret_value(generate, name):
    """Random (--generate), typed without echo, or one line on stdin (a pipe or a file)."""
    if generate:
        return tokens.token_hex(32)
    value = read_hidden(f'value for {name} (not shown; Enter to finish): ') if os.isatty(0) else sys.stdin.read()
    value = value.strip()
    if not value or '\n' in value or '\0' in value:
        raise Fail('the value must be one non-empty line')
    return value


def secret_names(dom, s):
    if s['host'] == config.LOCAL:
        return env_file_names(secrets_file(dom, s['name']))
    return hostmod.get(s['host']).dsvc(dom, 'secret-names', s['name']).stdout.split()


def store_secret(dom, s, key, value):
    if s['host'] == config.LOCAL:
        update_env_file(secrets_file(dom, s['name']), key, value)
        return
    host = hostmod.get(s['host'])
    with host_lock(dom, host.name):
        if value is None:
            host.dsvc(dom, 'secret-unset', s['name'], key)
        else:
            host.dsvc(dom, 'secret-set', s['name'], key, input=value)


def print_secrets(dom, s):
    present = secret_names(dom, s)
    print(f'{label(s)}: secrets (values are never shown)')
    width = max(map(len, [*s['secrets'], *present]), default=0)
    for key in s['secrets']:
        print(f'  {key:<{width}}  {"set" if key in present else "not set (a random value is generated at its next start)"}')
    for key in sorted(set(present) - set(s['secrets'])):
        print(f'  {key:<{width}}  set, but not declared (still passed to the service; remove with --unset)')
    if not s['secrets'] and not present:
        print('  none (declare the names: secrets = ["NAME", ...])')


def secret_command(dom, s, key, generate=False, unset=False):
    # --unset takes any stored name: one stored before DOMAIN* names were refused must go too.
    if not key or not (SECRET_NAME.fullmatch(key) or (unset and key in secret_names(dom, s))):
        raise Fail('usage: domain service secret DOMAIN/SERVICE NAME [--generate | --unset]')
    if generate and unset:
        raise Fail('--generate or --unset, not both')
    if unset:
        if key not in secret_names(dom, s):
            raise Fail(f'{label(s)}: {key} is not set')
        store_secret(dom, s, key, None)
        print(f'{label(s)}: {key} removed')
        if key in s['secrets']:
            print('  (declared: a new random value is generated when it starts; set one to replace it)')
    else:
        if key not in s['secrets']:
            raise Fail(f'{label(s)}: {key} is not declared; add it to secrets = [...] in the declaration first')
        value = secret_value(generate, key)
        store_secret(dom, s, key, value)
        print(f'{label(s)}: {key} {"generated" if generate else f"set ({len(value)} characters)"}')
    print(f'  applies when the service restarts: domain service restart {s["domain"]}/{s["name"]}')


# --------------------------------------------------------------------------
# Backups: the declared command's output, compressed, in data/backups/<service>/

def backup(dom, s):
    conf = s['backup']
    directory = dom.path('backups', s['name'])
    directory.mkdir(parents=True, exist_ok=True)
    for d in (dom.path('backups'), directory):
        os.chmod(d, 0o700)
    target = directory / f'{s["name"]}-{time.strftime("%Y%m%d-%H%M%S")}.{conf["suffix"]}.zst'
    partial = target.with_name(target.name + '.partial')
    if s['host'] == config.LOCAL:
        source = subprocess.Popen(engine().argv('exec', container_name(dom.name, s['name']), *conf['command']),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    else:
        host = hostmod.get(s['host'])
        host.require()
        source = host.stream(dom, 'backup', s['name'])
    with open(partial, 'wb') as out:
        os.chmod(partial, 0o600)
        packer = subprocess.Popen(['zstd', '-q', '-T0', '-10', '-c'], stdin=source.stdout, stdout=out)
        source.stdout.close()
        error = source.stderr.read().decode(errors='replace') if source.stderr else ''
        rc, zrc = source.wait(), packer.wait()
    problem = None
    if rc or zrc:
        problem = f'backup command failed (rc={rc}, zstd={zrc}): {error.strip()[-500:]}'
    elif conf['verify']:
        unpack = subprocess.Popen(['zstd', '-dc', str(partial)], stdout=subprocess.PIPE)
        tail = b''
        for chunk in iter(lambda: unpack.stdout.read(1 << 20), b''):
            tail = (tail + chunk)[-4096:]
        unpack.wait()
        if conf['verify'] not in tail.decode(errors='replace'):
            problem = f'backup is incomplete: "{conf["verify"]}" not at its end'
    if problem:
        partial.unlink(missing_ok=True)
        raise Fail(f'{label(s)}: {problem}')
    partial.rename(target)
    for old in sorted(directory.glob(f'{s["name"]}-*.zst'))[:-conf['keep']]:
        old.unlink()
    size = target.stat().st_size

    def record(state):
        state[s['name']] = {'time': time.time(), 'file': target.name, 'bytes': size}
    dom.update_state('backups', record)
    return target, size


def backup_all(only_domain=None, only_service=None):
    """Every declared backup (the backup timer). Returns the number of failures."""
    failures = 0
    for domain in all_domains():
        if only_domain and domain != only_domain:
            continue
        try:
            dom = Domain(domain)
            valid, _ = specs(dom, quiet=True)
        except Exception as exc:    # noqa: BLE001 - its sessions write its declarations: never stop the others
            log(f'{domain}: {exc}')
            failures += 1
            continue
        for name, s in valid.items():
            if not s['backup'] or (only_service and name != only_service):
                continue
            try:
                target, size = backup(dom, s)
                log(f'{label(s)}: backup {target.name} ({size / 1e6:.1f} MB)')
            except (Fail, OSError) as exc:
                failures += 1
                log(f'backup failed: {exc}')
    return failures


def tar_directory(source):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w') as tar:
        for path in sorted(Path(source).iterdir()):
            tar.add(path, arcname=path.name)
    return buffer.getvalue()


# --------------------------------------------------------------------------
# `domain service ...`

USAGE = """\
domain service list DOMAIN
domain service status|logs DOMAIN/SERVICE [-n LINES]
domain service start|restart DOMAIN/SERVICE [--wait SECONDS]   apply the declaration now, (re)start
domain service stop DOMAIN/SERVICE
domain service rm DOMAIN/SERVICE [--host HOST]      remove it (its data stays)
domain service purge DOMAIN/SERVICE --yes [--host HOST]   remove it with its data and secrets
domain service secrets DOMAIN/SERVICE
domain service secret DOMAIN/SERVICE NAME [--generate | --unset]
domain service seed DOMAIN/SERVICE VOLUME DIRECTORY  copy a directory into a volume
domain service backup [DOMAIN[/SERVICE]]             run declared backups now
domain service backups DOMAIN[/SERVICE]
domain service expose DOMAIN/SERVICE PORT:LAN_PORT [--off]   admin: publish on the LAN (this machine)
"""


def _print_list(dom):
    valid, problems = specs(dom, quiet=True)
    rows = []
    remote = {}
    for name in sorted(dom.services):
        if name in problems:
            rows.append((name, '', 'INVALID', problems[name]))
            continue
        s = valid[name]
        if s['host'] == config.LOCAL:
            state = manager().state(unit_name(dom.name, name))
        else:
            if s['host'] not in remote:
                try:
                    host = hostmod.get(s['host'])
                    remote[s['host']] = remote_states(dom, host) if host.connected() else None
                except Fail as exc:
                    remote[s['host']] = None
                    log(f'{s["host"]}: {exc}')
            entries = remote[s['host']]
            state = 'unknown (not connected)' if entries is None else entries.get(name, {}).get('state', 'not deployed')
            state = True if state == 'running' else state
        rows.append((name, s['host'], 'running' if state is True else state,
                     ','.join(map(str, s['ports'])) or '-'))
    for host_name, entries in remote.items():
        for extra in sorted(set(entries or {}) - {n for n, s in valid.items() if s['host'] == host_name}):
            rows.append((extra, host_name, entries[extra]['state'],
                         f'not declared there (domain service rm {dom.name}/{extra} --host {host_name})'))
    if not rows:
        print(f'{dom.name}: no services declared (decl/services/)')
    for name, host, state, ports in rows:
        print(f'  {name:<20} {host:<10} {state:<14} {ports}')


def _target_spec(dom, name, host_override=None):
    """The spec of a declared service, or a stub for one that only exists on a host."""
    if name in dom.services and host_override is None:
        return spec(dom, name)
    host = host_override or dom.services.get(name, {}).get('host', config.LOCAL)
    return {'domain': dom.name, 'name': name, 'host': host, 'secrets': [], 'ports': [], 'stub': True}


def start(dom, s, wait):
    """Apply one service's declaration now and (re)start it; with --wait, wait until it answers."""
    if s['host'] == config.LOCAL:
        ensure_local(dom, s, force=True)
    else:
        host = hostmod.get(s['host'])
        host.require()
        with host_lock(dom, host.name):
            host.kind.prepare(host, dom, host.alloc(dom))
            if s['source'] == 'build':
                info = resolve_build(dom, s)
                print(f'{label(s)}: {s["build"]["ref"]} = {info["rev"][:12]} of '
                      f'{s["build"]["project"]}/{s["build"]["repo"]}')
                if project_git(dom, s['build']['project'], s['build']['repo'], 'status', '--porcelain').strip():
                    print('  note: uncommitted changes in the repository are not deployed (only the commit is)')
            push(dom, host, s)
            print(host.dsvc(dom, 'start', s['name']).stdout, end='')
        link(dom, only=host.name)
    if not wait:
        return 0
    ready = wait_ready(label(s), s['ports'], lambda: alive(dom, s), wait,
                       f'domain service logs {dom.name}/{s["name"]}')
    return 0 if ready else 1


def cmd(args):
    action = args.action
    if action == 'backup' and not args.target:
        return 1 if backup_all() else 0
    if not args.target:
        raise Fail(f'usage:\n{USAGE}')
    dom_name, name = split_target(args.target, need_child=action not in ('list', 'backup', 'backups'))
    dom = Domain(dom_name)
    if action == 'list':
        _print_list(dom)
        return 0
    if action == 'run':                      # foreground, for the unit
        argv = local_argv(dom, name)
        os.execv(argv[0], argv)
    if action == 'backup':
        if backup_all(dom.name, name):
            raise Fail('some backups failed (see above)')
        return 0
    if action == 'backups':
        root = dom.path('backups')
        for path in sorted(root.glob(f'{name or "*"}/*.zst')):
            stat = path.stat()
            print(f'{path.relative_to(root)}  {stat.st_size / 1e6:8.1f} MB  '
                  f'{time.strftime("%Y-%m-%d %H:%M", time.localtime(stat.st_mtime))}')
        return 0
    s = _target_spec(dom, name, getattr(args, 'host', None))
    host = None if s['host'] == config.LOCAL else hostmod.get(s['host'])
    stub = s.get('stub', False)
    if action in ('start', 'restart'):
        if stub:
            raise Fail(f'{dom.name}/{name} is not declared (decl/services/{name}.toml)')
        return start(dom, s, args.wait)
    if action == 'stop':
        if host:
            host.require()
            with host_lock(dom, host.name):
                print(host.dsvc(dom, 'stop', name).stdout, end='')
        else:
            manager().stop(unit_name(dom.name, name))
        print(STOP_NOTE)
    elif action in ('rm', 'purge'):
        if action == 'purge' and not args.yes:
            raise Fail(f'purge deletes the data volumes and secrets of {dom.name}/{name}'
                       f'{" on " + host.name if host else ""}; add --yes')
        if host:
            host.require()
            with host_lock(dom, host.name):
                print(host.dsvc(dom, action, name).stdout, end='')
            link(dom, only=host.name)
        else:
            remove_local(dom, name)
            if action == 'purge':
                storage().remove_tree(dom.path('services', name))
                secrets_file(dom, name).unlink(missing_ok=True)
        print(f'{dom.name}/{name}: {"purged" if action == "purge" else "removed (its data stays)"}')
        if name in dom.services and s['host'] == (host.name if host else config.LOCAL):
            print('  note: it is still declared, so the next apply starts it again; remove '
                  f'decl/services/{name}.toml to keep it removed')
    elif action == 'status':
        if stub:
            raise Fail(f'{dom.name}/{name} is not declared')
        state = alive(dom, s)
        print(f'{label(s)}: {"running" if state is True else state}; ports '
              f'{", ".join(map(str, s["ports"])) or "none"}')
        if host:
            reason = host.kind.link_state(host, dom, host.alloc(dom))
            if reason is not True:
                print(f'  links to {host.name}: {reason}')
        else:
            manager().status(unit_name(dom.name, name))
    elif action == 'logs':
        if host:
            host.require()
            result = host.dsvc(dom, 'logs', name, str(args.lines), check=False)
            print(result.stdout + result.stderr, end='')
        else:
            manager().logs(unit_name(dom.name, name), args.lines)
    elif action == 'secrets':
        if stub:
            raise Fail(f'{dom.name}/{name} is not declared')
        if host:
            host.require()
        print_secrets(dom, s)
    elif action == 'secret':
        if stub:
            raise Fail(f'{dom.name}/{name} is not declared')
        if host:
            host.require()
        secret_command(dom, s, args.arg, args.generate, args.unset)
    elif action == 'seed':
        rest = list(getattr(args, 'rest', []) or [])
        if not args.arg or len(rest) != 1:
            raise Fail('usage: domain service seed DOMAIN/SERVICE VOLUME DIRECTORY')
        volume, source = args.arg, Path(rest[0]).expanduser()
        if not VOLUME.fullmatch(volume) or volume not in (s.get('volumes') or {}):
            raise Fail(f'{dom.name}/{name} declares no volume {volume!r}')
        if not source.is_dir():
            raise Fail(f'{source} is not a directory')
        if host:
            host.require()
            with host_lock(dom, host.name):
                print(host.dsvc(dom, 'seed', name, volume, input=tar_directory(source)).stdout, end='')
        else:
            target = dom.path('services', name, volume)
            target.mkdir(parents=True, exist_ok=True)
            result = run(engine().argv('unshare', 'tar', '--no-same-owner', '-x', '-C', str(target)),
                         check=False, input=tar_directory(source), capture_output=True)
            if result.returncode:
                raise Fail(f'seed failed: {result.stderr.decode(errors="replace")[-500:]}')
            print(f'seeded {name}/{volume} (restart the service to fix ownership: domain service restart {dom.name}/{name})')
    elif action == 'expose':
        if stub or host:
            raise Fail('expose publishes a port of a service on this machine on its LAN addresses')
        expose = dom.state('service-expose')
        if args.off:
            expose.pop(name, None)
        else:
            port, _, lan = (args.arg or '').partition(':')
            if not port.isdigit() or not lan.isdigit() or int(port) not in s['ports'] or not 1 <= int(lan) <= 65535:
                raise Fail('usage: domain service expose DOMAIN/SERVICE PORT:LAN_PORT [--off] '
                           '(PORT is one of the service\'s ports)')
            expose.setdefault(name, {})[port] = int(lan)
        dom.save_state('service-expose', expose)
        ensure_local(dom, s)
        print(f'{dom.name}/{name}: exposed {expose.get(name, {}) or "nothing"}')
    else:
        raise Fail(f'unknown action {action!r}\n{USAGE}')
    return 0
