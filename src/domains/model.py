"""Declarations of a domain (ROOT/<domain>/decl) and its state (ROOT/<domain>/data/state).

decl/ is a git repository that domain sessions can edit; everything security-relevant that a
session must not change on its own (the port range, allocations on other hosts) is locked on
this machine the first time it is used: data/state/lock.json, changed with `domain relock`.
"""
import json
import os
from collections import namedtuple

from . import config
from .util import (DECL_COVER, DOMAIN, Fail, declared_env, decl_bytes, escape_name, PORT_SPEC, file_lock, name_ok,
                   read_toml, tree_sha, write_json)

SCHEMA = 1
PORT_BOUNDS = (1024, 65535)

# One running session container (Domain.live_sessions). `writes`: other projects it mounts
# read-write (`--rw`, as DOMAIN/PROJECT); `ports`: (host, container) pairs it publishes (`--port`).
Session = namedtuple('Session', 'name kind target writes ports covered', defaults=(False,))


def all_domains():
    root = config.get().root
    return sorted(p.name for p in root.iterdir()
                  if DOMAIN.fullmatch(p.name) and os.path.lexists(p / 'decl' / 'domain.toml')) \
        if root.is_dir() else []


def state_of(name, what):
    """Domain NAME's data/state/WHAT.json, as Domain.state reads it, without loading its
    declarations (which its sessions write, and which may not load): {} if there is none."""
    path = config.get().root / name / 'data' / 'state' / f'{what}.json'
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise Fail(f'{escape_name(path)}: {exc}') from None
    if not isinstance(value, dict):
        raise Fail(f'{escape_name(path)}: not a JSON object')
    return value


def _toml(path):
    """A declaration file parsed, {} if there is none. Anything at PATH (a link, a FIFO) is read,
    and so a problem, not taken for no file."""
    return read_toml(path) if os.path.lexists(path) else {}


def _types(meta):
    """META's fields Domain relies on, of the right type (parent a string; caches and tools lists
    of strings), else Fail: a session wrote them."""
    if not isinstance(meta.get('parent', ''), str):
        raise Fail('parent must be a string')
    for key in ('caches', 'tools'):
        value = meta.get(key, [])
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise Fail(f'{key} must be a list of names')
    return meta


class Domain:
    def __init__(self, name):
        self.name = name_ok('domain', name)
        self.root = config.get().root / name
        self.decl = self.root / 'decl'
        self.data = self.root / 'data'
        if not os.path.lexists(self.decl / 'domain.toml'):
            raise Fail(f'unknown domain {name!r} (no {self.decl}/domain.toml)')
        self.config = read_toml(self.decl / 'domain.toml')
        self.problems = []
        schema = self.config.get('schema')
        if schema != SCHEMA:
            hint = ' (an older layout: run `domain migrate ' + name + '`)' if 'phone' in self.config else ''
            self.problems.append(f'domain.toml: schema = {SCHEMA} expected, found {schema!r}{hint}')
        self.scopes = self._load('scope', 'scopes', '*/', lambda p: self._scope(p))
        for scope, meta in self.scopes.items():
            parent = meta.get('parent')
            if parent is not None and parent not in self.scopes:
                self.problems.append(f'scope {scope}: unknown parent {parent!r}')
        self.projects = self._load('project', 'projects', '*/', lambda p: self._project(p))
        self.caches = self._load('cache', 'caches', '*.toml', _toml)
        self.services = self._load('service', 'services', '*.toml', _toml)
        self.tools = self._load('tool', 'tools', '*.toml', lambda p: self._tool(p))
        if (self.decl / 'phone').is_dir() and any((self.decl / 'phone').glob('*.toml')):
            self.problems.append('decl/phone/ is the older layout: run `domain migrate ' + name + '`')
        for owner, meta in [*(('scope ' + k, v) for k, v in self.scopes.items()),
                            *(('project ' + k, v) for k, v in self.projects.items())]:
            for cache in meta.get('caches', []):
                if cache not in self.caches:
                    self.problems.append(f'{owner}: unknown cache {cache!r}')
            for tool in meta.get('tools', []):
                if tool not in self.tools:
                    self.problems.append(f'{owner}: unknown tool {tool!r}')

    # ---- loading --------------------------------------------------------
    def _load(self, kind, sub, pattern, parse):
        found = {}
        for path in sorted((self.decl / sub).glob(pattern)):
            name = path.name if pattern.endswith('/') else path.stem
            try:
                name_ok(kind, name)
                found[name] = parse(path)
            except Fail as exc:
                self.problems.append(f'{kind} {escape_name(name)}: {exc}')
        return found

    @staticmethod
    def _scope(path):
        meta = _types(_toml(path / 'scope.toml'))
        if not os.path.lexists(path / 'Containerfile'):
            raise Fail('missing Containerfile')
        if not isinstance(meta.get('nested_containers', True), bool):
            raise Fail('nested_containers must be true or false')
        return meta

    @staticmethod
    def _project(path):
        meta = _types(_toml(path / 'project.toml'))
        if not isinstance(meta.get('scope'), str):
            raise Fail('project.toml needs scope = "..."')
        return meta

    def _tool(self, path):
        meta = _toml(path)
        built = os.path.lexists(self.decl / 'tools' / path.stem / 'Containerfile')
        kinds = [k for k, on in (('image', 'image' in meta), ('build', built),
                                 ('volume', meta.get('volume') is True)) if on]
        if len(kinds) != 1:
            raise Fail('needs exactly one of: image = "...", tools/<name>/Containerfile, volume = true')
        meta['kind'] = kinds[0]
        return meta

    # ---- scopes, projects, connections ----------------------------------
    def chain(self, scope):
        """[scope, parent, ..., root scope]."""
        seen = []
        while scope is not None:
            if scope not in self.scopes:
                raise Fail(f'unknown scope {scope!r} in domain {self.name}')
            if scope in seen:
                raise Fail(f'scope cycle: {" -> ".join(seen + [scope])}')
            seen.append(scope)
            scope = self.scopes[scope].get('parent')
        return seen

    def descendants(self, scope):
        return [s for s in self.scopes if scope in self.chain(s)]

    def order(self):
        return sorted(self.scopes, key=lambda s: len(self.chain(s)))

    def root_scope(self):
        """The scope of domain/admin sessions: `base` if there is one, else the first root."""
        roots = [s for s in self.scopes if self.scopes[s].get('parent') is None]
        if not roots:
            raise Fail(f'domain {self.name} has no root scope')
        return 'base' if 'base' in roots else roots[0]

    def nested(self, scope):
        """Nested containers in sessions of this scope (default on; any scope of the chain can
        turn them off: nested_containers = false)."""
        return all(self.scopes[s].get('nested_containers', True) for s in self.chain(scope))

    def _connected(self, project, key):
        """Connections of a project: its own plus those of every scope in its chain."""
        meta = self.projects[project]
        found = list(meta.get(key, []))
        if meta['scope'] in self.scopes:
            for scope in self.chain(meta['scope']):
                found += self.scopes[scope].get(key, [])
        return list(dict.fromkeys(found))

    def project_caches(self, project):
        return self._connected(project, 'caches')

    def project_tools(self, project):
        return self._connected(project, 'tools')

    def cache_users(self, cache):
        """The registry: projects connected to this cache directly or via their scope chain."""
        return [p for p in self.projects if cache in self.project_caches(p)]

    def tool_users(self, tool):
        return [p for p in self.projects if tool in self.project_tools(p)]

    def image(self, scope):
        return f'localhost/domain-scope-{self.name}.{scope}:latest'

    def tool_image(self, tool):
        return f'localhost/domain-tool-{self.name}.{tool}:latest'

    def service_image(self, service):
        """Repository of images built on this machine for a service (tagged by content)."""
        return f'localhost/domain-svc-{self.name}.{service}'

    def tool_hash(self, tool):
        return tree_sha(decl_bytes(self.decl / 'tools' / f'{tool}.toml'), self.decl / 'tools' / tool)

    def scope_hash(self, scope):
        # Memoized per Domain instance: apply() pins every hash before building, so a declaration
        # edited mid-apply can't label an image built from older files with the newer hash.
        memo = self.__dict__.setdefault('_scope_hashes', {})
        if scope not in memo:
            parent = self.scopes[scope].get('parent')
            base = self.scope_hash(parent) if parent else self.config.get('image', '')
            memo[scope] = tree_sha(base, self.decl / 'scopes' / scope, skip=('tools.sh',))
        return memo[scope]

    def env(self, scope):
        merged = {}
        for name in reversed(self.chain(scope)):
            merged.update(declared_env(self.scopes[name].get('env'), f'scope {name}'))
        return merged

    # ---- data and state -------------------------------------------------
    def path(self, *parts):
        return self.data.joinpath(*parts)

    @property
    def decl_git(self):
        """The declarations' git directory. It lives outside decl/, which sessions can write: a hook
        or core.fsmonitor in decl/.git would run on this machine when the reconciler commits.
        Sessions see it read-only at /d/decl/.git."""
        return self.path('state', 'decl.git')

    def state(self, name):
        path = self.path('state', f'{name}.json')
        return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}

    def save_state(self, name, value):
        write_json(self.path('state', f'{name}.json'), value)

    def update_state(self, name, change):
        """Read-modify-write a state file under a lock, so concurrent commands don't lose each
        other's changes. `change(state)` mutates the dict in place; returns the new state."""
        with file_lock(self.path('state', f'{name}.json.lock')):
            state = self.state(name)
            before = json.dumps(state, sort_keys=True)
            change(state)
            if json.dumps(state, sort_keys=True) != before:
                self.save_state(name, state)
            return state

    def append_log(self, name, line):
        from .util import stamp
        self.path('state').mkdir(parents=True, exist_ok=True)
        with open(self.path('state', f'{name}.log'), 'a', encoding='utf-8') as stream:
            stream.write(f'{stamp()} {line}\n')

    # ---- the lock: port range and host allocations ------------------------
    def lock(self):
        """Locked values (validated against the other domains the first time they are used)."""
        from . import locks
        return locks.lock(self)

    def port_range(self):
        """(low, high): ports this domain publishes, on this machine and on every host."""
        ports = self.lock().get('ports')
        if not ports:
            raise Fail(f'{self.name}: no port range (ports = [LOW, HIGH] in decl/domain.toml)')
        return tuple(ports)

    def has_ports(self):
        return bool(self.lock().get('ports'))

    # ---- sessions -------------------------------------------------------
    def live_sessions(self, check=False):
        """CHECK: fail if the engine does (else no sessions are listed then)."""
        return [_session(self.name, name, labels) for name, labels in _containers(self.name, check)]


    def uncovered_containers(self, check=False):
        """The domain's running containers of any kind (sessions, services, helpers) started by an
        older version of this tool, which did not cover decl/.git: unlabelled; or labelled (a label
        its image could set) but with CAP_SYS_ADMIN (a mount over decl/.git can be undone with it)
        or with /d/decl read-write and nothing over /d/decl/.git."""
        from .platform import engine
        listed = engine().containers(f'domain.domain={self.name}', check=check)
        older = {name for name, labels in listed if labels.get(DECL_COVER) != '1'}
        labelled = [name for name, _ in listed if name not in older]
        traits = engine().container_traits(labelled, check=check) if labelled else {}
        older |= {name for name in labelled if traits.get(name, set()) & {'CAP_SYS_ADMIN', 'DECL_UNCOVERED', '?'}}
        return sorted(older)


def _containers(domain, check=False):
    from .platform import engine
    return engine().containers('domain.session=1', f'domain.domain={domain}', check=check)


def _session(domain, name, labels):
    writes = labels.get('domain.writes', '')
    ports = labels.get('domain.ports', '')
    return Session(name, labels.get('domain.kind', '?'), labels.get('domain.target', '?'),
                   tuple(f'{domain}/{p}' for p in writes.split(',') if p),
                   tuple(tuple(int(n) for n in p.split(':')) for p in ports.split(',') if PORT_SPEC.fullmatch(p)),
                   labels.get(DECL_COVER) == '1')
