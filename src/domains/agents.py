"""Coding agents in sessions: where each keeps its configuration and reads its instructions.

Each domain has one identity directory (data/identity, /d/identity in its sessions) shared by its
sessions, so an agent logs in once per domain. An adapter says where the agent keeps its state
in there (an environment variable) and where it reads global instructions: the session manual
(assets/AGENTS.session.md) is mounted read-only at that path.

    # decl/domain.toml
    agents = ["claude-code", "codex"]       # default: every adapter below

A new agent is one class here.
"""
import json
import os

from .util import Fail, log


class Agent:
    name = None
    directory = None           # under /d/identity
    variable = None            # the environment variable that points the agent there
    instructions = 'AGENTS.md'
    extra_env = {}

    def env(self):
        return {self.variable: f'/d/identity/{self.directory}', **self.extra_env}

    def prepare(self, dom, homes):
        """Before a session with these home directories starts."""


class ClaudeCode(Agent):
    name = 'claude-code'
    directory = 'claude'
    variable = 'CLAUDE_CONFIG_DIR'
    instructions = 'CLAUDE.md'
    extra_env = {'DISABLE_AUTOUPDATER': '1'}     # images are rebuilt, not updated in place

    def prepare(self, dom, homes):
        for home in homes:
            trust_claude_home(dom, home)


class Pi(Agent):
    name = 'pi'
    directory = 'pi'
    variable = 'PI_CODING_AGENT_DIR'


class Codex(Agent):
    name = 'codex'
    directory = 'codex'
    variable = 'CODEX_HOME'


AGENTS = {a.name: a for a in (ClaudeCode(), Pi(), Codex())}


def enabled(dom):
    names = dom.config.get('agents', list(AGENTS))
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise Fail(f'{dom.name}: agents must be a list of names ({", ".join(AGENTS)})')
    unknown = [n for n in names if n not in AGENTS]
    if unknown:
        raise Fail(f'{dom.name}: unknown agents {", ".join(unknown)} (known: {", ".join(AGENTS)})')
    return [AGENTS[n] for n in names]


def env(dom):
    merged = {}
    for agent in enabled(dom):
        merged.update(agent.env())
    return merged


def directories(dom):
    return [agent.directory for agent in enabled(dom)]


def instruction_mounts(dom, manual):
    """(source, target, writable): the session manual as each agent's global instructions."""
    return [(manual, f'/d/identity/{a.directory}/{a.instructions}', False) for a in enabled(dom)]


def prepare(dom, homes):
    for agent in enabled(dom):
        agent.prepare(dom, homes)


def trust_claude_home(dom, home):
    """Mark a session's home as trusted in Claude Code's configuration, so the trust dialog
    doesn't return every session: Claude Code doesn't save the answer for the home folder, and
    a trusted parent doesn't count inside a git repository, so each home gets its own record."""
    path = dom.path('identity', 'claude', '.claude.json')
    try:
        conf = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}
    except (OSError, ValueError) as exc:
        log(f'warning: {path} unreadable, home not marked trusted for Claude Code: {exc}')
        return
    if not isinstance(conf, dict) or not isinstance(conf.get('projects', {}), dict):
        return
    if conf.get('projects', {}).get(home, {}).get('hasTrustDialogAccepted'):
        return
    conf.setdefault('projects', {}).setdefault(home, {})['hasTrustDialogAccepted'] = True
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w', encoding='utf-8') as stream:
        json.dump(conf, stream, indent=2)
    os.replace(tmp, path)
