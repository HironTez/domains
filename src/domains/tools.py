"""Tools: units of software a domain shares between projects (decl/tools/<name>.toml).

    image = "docker.io/library/node:22@sha256:..."   # a pulled image, mounted at /d/tools/<name>
    subpath = "usr/local"                            #   (optional: only this part of it)
    # or tools/<name>/Containerfile                  # an image built here
    # or volume = true                               # a writable volume, filled in `tool enter`
    path = ["bin"]                                   # added to PATH (relative to /d/tools/<name>)
    env = { NODE_OPTIONS = "--max-old-space-size=4096" }

Projects (and scopes) connect tools with tools = [...]. A tool is live while some project uses
it; once none has for DOMAIN_TOOL_GRACE seconds it is archived (zstd, data/archive/tools/) and
restored when a project connects it again.
"""
import os
import subprocess
import time

from .model import Domain
from .platform import engine, storage
from .util import Fail, build_copy, declared_env, file_lock, log

TOOL_GRACE = float(os.environ.get('DOMAIN_TOOL_GRACE', 3600))


def tool_lock(dom, tool):
    """Serialize making one tool live or archiving it across commands (sessions that start at
    once and need the same tool)."""
    return file_lock(dom.path('state', f'tool-{tool}.lock'),
                     waiting=f'{dom.name}: waiting for another command preparing tool {tool}')


def live(dom, tool, kind=None):
    kind = kind or dom.tools[tool]['kind']
    if kind == 'volume':
        return dom.path('tools', tool).is_dir()
    return engine().image_exists(dom.tool_image(tool))


def archive_path(dom, tool, kind):
    return dom.path('archive', 'tools', f'{tool}.{"volume" if kind == "volume" else "image"}.tar.zst')


def ensure(dom, tool):
    """Make a connected tool live: restore its archive, or pull, build or create it."""
    with tool_lock(dom, tool):
        _ensure(dom, tool)


def _ensure(dom, tool):
    meta = dom.tools[tool]
    kind = meta['kind']
    entry = dom.state('tool-units').get(tool, {})
    wanted = dom.tool_hash(tool)
    archive = archive_path(dom, tool, kind)
    if kind == 'volume':
        if not live(dom, tool, kind):
            if archive.is_file():
                restore(dom, tool, kind)
            else:
                storage().subvolume(dom.path('tools', tool))
                log(f'{dom.name}: created empty volume tool {tool} (fill it with `tool enter {dom.name}/{tool}`)')
    elif not (live(dom, tool, kind) and entry.get('hash') == wanted):
        if archive.is_file() and entry.get('hash') == wanted:
            restore(dom, tool, kind)
        else:
            image = dom.tool_image(tool)
            if kind == 'image':
                log(f'{dom.name}: pulling tool {tool} ({meta["image"]})')
                # Tag by image ID: untagging <ref@digest> later would strip every name.
                ident = engine()('pull', '-q', meta['image']).stdout.split()[-1]
                engine()('tag', ident, image)
            else:
                log(f'{dom.name}: building tool {tool}')
                with build_copy(dom, dom.decl / 'tools' / tool) as ctx:
                    result = engine()('build', '--label', f'domain.tool={tool}', '-t', image,
                                      '-f', str(ctx / 'Containerfile'), str(ctx), check=False)
                if result.returncode:
                    raise Fail(f'build of tool {tool} failed:\n{result.stdout[-3000:]}{result.stderr[-2000:]}')
            archive.unlink(missing_ok=True)

    def record(state):
        state[tool] = dict(state.get(tool, {}), hash=wanted)
        state[tool].pop('unused_since', None)
    dom.update_state('tool-units', record)


def archive(dom, tool, kind=None):
    kind = kind or dom.tools[tool]['kind']
    with tool_lock(dom, tool):
        if live(dom, tool, kind):      # else another command archived it meanwhile
            _archive(dom, tool, kind)


def _archive(dom, tool, kind):
    target = archive_path(dom, tool, kind)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix('.partial')
    if kind == 'volume':
        source = dom.path('tools', tool)
        producer = engine().argv('unshare', 'tar', '--numeric-owner', '-C', str(source.parent), '-cf', '-', tool)
    else:
        producer = engine().argv('save', dom.tool_image(tool))
    with open(partial, 'wb') as out:
        save = subprocess.Popen(producer, stdout=subprocess.PIPE)
        compress = subprocess.run(['zstd', '-q', '-T0', '-6', '-c'], stdin=save.stdout, stdout=out)
        save.stdout.close()
        if save.wait() or compress.returncode:
            partial.unlink(missing_ok=True)
            raise Fail(f'archiving tool {tool} failed')
    partial.rename(target)
    if kind == 'volume':
        storage().remove_tree(dom.path('tools', tool))
    else:
        engine()('rmi', dom.tool_image(tool), check=False)

    def record(state):
        state.setdefault(tool, {}).pop('unused_since', None)
        state[tool]['archived'] = time.time()
    dom.update_state('tool-units', record)
    log(f'{dom.name}: archived tool {tool} -> {target.name} ({target.stat().st_size / 2**20:.0f} MiB)')


def restore(dom, tool, kind):
    source = archive_path(dom, tool, kind)
    log(f'{dom.name}: restoring tool {tool} from {source.name}')
    unpack = subprocess.Popen(['zstd', '-q', '-d', '-c', str(source)], stdout=subprocess.PIPE)
    if kind == 'volume':
        target = dom.path('tools', tool)
        storage().subvolume(target)
        consumer = engine().argv('unshare', 'tar', '--numeric-owner', '-C', str(target.parent), '-xf', '-')
    else:
        consumer = engine().argv('load', '-q')
    result = subprocess.run(consumer, stdin=unpack.stdout, capture_output=True, text=True)
    unpack.stdout.close()
    if unpack.wait() or result.returncode:
        raise Fail(f'restoring tool {tool} failed: {result.stderr[-500:]}')
    source.unlink()


def container_args(dom, tools):
    """(mount arguments, environment, PATH entries) of live tools in a container."""
    args, env, path = [], {}, []
    for tool in tools:
        meta = dom.tools[tool]
        target = f'/d/tools/{tool}'
        if meta['kind'] == 'volume':
            args += ['-v', f'{dom.path("tools", tool)}:{target}:rw']
        else:
            args += engine().image_mount(dom.tool_image(tool), target, meta.get('subpath'))
        env.update(declared_env(meta.get('env'), f'tool {tool}'))
        path += [f'{target}/{p}'.rstrip('/') for p in meta.get('path', [])]
    return args, env, path


def live_units(dom):
    """Tools that exist live, declared or not: name -> kind."""
    found = {}
    if dom.path('tools').is_dir():
        found.update({p.name: 'volume' for p in dom.path('tools').iterdir() if not p.name.startswith('.')})
    prefix = dom.tool_image('')[:-len(':latest')]
    for ref in engine()('images', '--format', '{{.Repository}}', check=False).stdout.split():
        if ref.startswith(prefix):
            name = ref[len(prefix):]
            found[name] = dom.tools.get(name, {}).get('kind', 'image')
    return found


def in_use(dom, tool):
    users = {f'{dom.name}/{p}' for p in dom.tool_users(tool)} if tool in dom.tools else set()
    return [s for s in dom.live_sessions(check=True) if s.target in users or s.kind in ('domain', 'admin', 'tool')]


def archive_unused(dom, grace=TOOL_GRACE):
    """Archive live tools no project uses once they've been unused for `grace` seconds. Not while
    the declarations have problems: a tool left out because its file did not load is not unused."""
    if dom.problems:
        return
    now = time.time()
    for tool, kind in live_units(dom).items():
        used = bool(tool in dom.tools and dom.tool_users(tool))

        def mark(state):
            if used:
                state.get(tool, {}).pop('unused_since', None)
            else:
                state.setdefault(tool, {}).setdefault('unused_since', now)
        since = dom.update_state('tool-units', mark).get(tool, {}).get('unused_since')
        if used or now - since < grace:
            continue
        with tool_lock(dom, tool):
            try:
                busy = in_use(dom, tool)
            except Fail as exc:     # the engine can't tell: maybe in use
                log(f'{dom.name}: tool {tool} is unused, but running sessions can\'t be listed ({exc}); '
                    'archiving later')
                continue
            if busy:
                log(f'{dom.name}: tool {tool} is unused but mounted in a live session; archiving later')
                continue
            archive(dom, tool, kind)


def connections(dom, projects):
    tools, caches = [], []
    for p in projects:
        if p in dom.projects:
            tools += dom.project_tools(p)
            caches += dom.project_caches(p)
    return list(dict.fromkeys(tools)), list(dict.fromkeys(caches))


def release(dom_name, before):
    """After a project or scope change: archive tools and delete caches that lost their last user."""
    dom = Domain(dom_name)
    tools, caches = before
    known = live_units(dom)
    for tool in tools:
        users = dom.tool_users(tool) if tool in dom.tools else []
        kind = dom.tools.get(tool, {}).get('kind') or known.get(tool)
        if users:
            log(f'tool {tool} kept: still used by {", ".join(users)}')
        elif kind and live(dom, tool, kind):
            archive(dom, tool, kind)
    for cache in caches:
        users = dom.cache_users(cache) if cache in dom.caches else []
        if users:
            log(f'cache {cache} kept: still used by {", ".join(users)}')
        elif dom.path('caches', cache).exists():
            storage().remove_tree(dom.path('caches', cache))
            log(f'cache {cache} removed: no project uses it any more')

