"""Machine configuration: where domains live, which tools to use, the hosts of this machine.

Read from $DOMAINS_CONFIG or $XDG_CONFIG_HOME/domains/config.toml (all keys optional):

    root = "~/domains"            # domains: ROOT/<domain>/{decl,data}
    manual = "/path/to/dir"       # mounted read-only into sessions at /d/manual (default: docs/manual)
    engine = "/usr/bin/podman"    # container engine (default: podman on PATH)
    git = "/usr/bin/git"          # git for the declaration history (default: git on PATH;
                                  # set it to bypass a wrapper that blocks `git init`)
    storage = "auto"              # auto | btrfs | plain (snapshots need btrfs)
    service_manager = "systemd"   # how long-running units run (systemd user units)
    bin_dir = "~/.local/bin"      # where `domain install` links the commands
    plugins = ["android"]         # optional plugins (domains.plugins.<name>)

Hosts (machines that run a domain's services besides this one) are files next to it:
$XDG_CONFIG_HOME/domains/hosts/<name>.toml, see docs/hosts.md. Nothing here is a domain's
declaration: sessions never see or change this configuration.
"""
import hashlib
import os
import shutil
import sys
import tempfile
import tomllib
import zipfile
from functools import cache
from pathlib import Path

from .util import Fail, name_ok

PACKAGE = Path(__file__).resolve().parent
REPO = PACKAGE.parent.parent          # source checkout (bin/, docs/, examples/); absent in a zipapp


def _files_root():
    """A directory with the package's data files (assets, plugin runtimes, the remote agent): the
    package itself, or, when it runs from a zipapp, a copy extracted once per build (sessions
    bind-mount some of these files, which can't come from inside an archive)."""
    if PACKAGE.is_dir():
        return PACKAGE
    archive = next((p for p in PACKAGE.parents if p.is_file()), None)
    if archive is None or not zipfile.is_zipfile(archive):
        raise Fail(f'cannot find the package files ({PACKAGE})')
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()[:16]
    cache = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache') / 'domains'
    target = cache / f'files-{digest}'
    if (target / '.complete').is_file():
        return target / PACKAGE.name
    staging = Path(tempfile.mkdtemp(prefix='files-', dir=_mkdirs(cache)))
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            name = info.filename
            if not name.startswith(PACKAGE.name + '/') or name.endswith('/') or '__pycache__' in name:
                continue
            path = staging / name
            if '..' in Path(name).parts:
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(zf.read(info))
            mode = (info.external_attr >> 16) & 0o777
            os.chmod(path, mode or 0o644)
    (staging / '.complete').touch()
    try:
        staging.rename(target)
    except OSError:                   # another process extracted it first
        shutil.rmtree(staging, ignore_errors=True)
    return target / PACKAGE.name


def _mkdirs(path):
    path.mkdir(parents=True, exist_ok=True)
    return path


FILES = _files_root()
ASSETS = FILES / 'assets'
LOCAL = 'local'                       # the name of this machine as a host


def config_home():
    return Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'domains'


def _expand(value):
    return Path(os.path.expandvars(str(value))).expanduser()


class Config:
    def __init__(self, path=None):
        self.path = Path(path or os.environ.get('DOMAINS_CONFIG') or config_home() / 'config.toml')
        try:
            data = tomllib.loads(self.path.read_text(encoding='utf-8')) if self.path.is_file() else {}
        except tomllib.TOMLDecodeError as exc:
            raise Fail(f'{self.path}: {exc}')
        self.data = data
        # DOMAINS_ROOT overrides the file (tests, a second tree on one machine).
        self.root = _expand(os.environ.get('DOMAINS_ROOT') or data.get('root') or Path.home() / 'domains')
        bundled = REPO / 'docs' / 'manual' if (REPO / 'docs' / 'manual').is_dir() else FILES / 'manual'
        self.manual = _expand(os.environ.get('DOMAIN_MANUAL_DIR') or data.get('manual') or bundled)
        engine = data.get('engine') or shutil.which('podman') or '/usr/bin/podman'
        self.engine = str(_expand(engine))
        git = data.get('git') or shutil.which('git')
        self.git = str(_expand(git)) if git else None
        self.storage = data.get('storage', 'auto')
        if self.storage not in ('auto', 'btrfs', 'plain'):
            raise Fail(f'{self.path}: storage must be auto, btrfs or plain')
        self.service_manager = data.get('service_manager', 'systemd')
        self.bin_dir = _expand(data.get('bin_dir') or Path.home() / '.local' / 'bin')
        self.plugins = list(data.get('plugins', []))
        self.hosts_dir = self.path.parent / 'hosts'

    def host_files(self):
        """name -> parsed hosts/<name>.toml of this machine."""
        found = {}
        for path in sorted(self.hosts_dir.glob('*.toml')) if self.hosts_dir.is_dir() else []:
            name = name_ok('host', path.stem)
            if name == LOCAL:
                raise Fail(f'{path}: "{LOCAL}" is this machine; pick another host name')
            try:
                found[name] = tomllib.loads(path.read_text(encoding='utf-8'))
            except tomllib.TOMLDecodeError as exc:
                raise Fail(f'{path}: {exc}')
        return found


def self_command(cli='domain'):
    """(argv, env) that run this tool's `cli` command from units and helpers on this machine: the
    same interpreter and the same code as now, a source checkout (src/) or a zipapp (the .pyz)."""
    return [sys.executable, '-m', 'domains', cli], {'PYTHONPATH': str(PACKAGE.parent)}


@cache
def get():
    return Config()


def reset():
    """Forget the cached configuration (tests)."""
    get.cache_clear()
