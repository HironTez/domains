"""A throwaway machine for unit tests: its own ROOT, configuration and hosts, no real state touched."""
import os
import shutil
import tempfile
import textwrap
import unittest
from pathlib import Path

from domains import config
from domains import hosts as hostmod

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / 'examples' / 'acme' / 'decl'


class MachineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='domains-test-'))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / 'root'
        self.root.mkdir()
        conf_dir = self.tmp / 'config' / 'domains'
        (conf_dir / 'hosts').mkdir(parents=True)
        (conf_dir / 'config.toml').write_text('storage = "plain"\n')
        self.hosts_dir = conf_dir / 'hosts'
        env = {'DOMAINS_ROOT': str(self.root), 'DOMAINS_CONFIG': str(conf_dir / 'config.toml'),
               'XDG_CONFIG_HOME': str(self.tmp / 'config'), 'XDG_CACHE_HOME': str(self.tmp / 'cache'),
               'XDG_STATE_HOME': str(self.tmp / 'state')}
        saved = {k: os.environ.get(k) for k in env}
        os.environ.update(env)

        def restore():
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            config.reset()
            hostmod._cache.clear()
        self.addCleanup(restore)
        config.reset()
        hostmod._cache.clear()

    def host(self, name, text):
        (self.hosts_dir / f'{name}.toml').write_text(textwrap.dedent(text))
        hostmod._cache.pop(name, None)

    def domain(self, name, files):
        """Write ROOT/<name>/decl from {relative path: text}; returns the decl path."""
        decl = self.root / name / 'decl'
        for rel, text in files.items():
            path = decl / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(textwrap.dedent(text))
        (self.root / name / 'data' / 'state').mkdir(parents=True, exist_ok=True)
        return decl

    def example(self, name='acme'):
        decl = self.root / name / 'decl'
        shutil.copytree(EXAMPLE, decl)
        (self.root / name / 'data' / 'state').mkdir(parents=True)
        self.host('server', 'kind = "ssh"\naddress = "server.example.net"\n')
        return decl


BASE = {
    'scopes/base/Containerfile': 'FROM parent\n',
}


def simple(ports='[20000, 20099]', extra=''):
    """Files of a minimal schema-1 domain with one scope and one project."""
    return {**BASE,
            'domain.toml': f'schema = 1\nimage = "registry.example/img:1"\nports = {ports}\n{extra}',
            'projects/app/project.toml': 'scope = "base"\n'}
