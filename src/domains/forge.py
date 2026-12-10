"""Git hosting: the domain's accounts and how its projects' repositories are cloned.

A domain logs in to its forge accounts inside its own sessions (`gh auth login` keeps the
tokens in /d/identity/gh); nothing on this machine holds them. A repository of a project names
the account that clones it:

    # decl/projects/<project>/project.toml
    [[repos]]
    url = "https://github.com/acme/api.git"
    account = "acme-bot"        # LOGIN or LOGIN@HOST; optional for public repositories
    path = "api"                # optional: directory in the project (default: from the URL)

Clones run in a throwaway container of the project's scope image (it needs git; gh for private
repositories), with the domain's identity. The clone is configured for that account: git asks
gh for that login's token (credential.username), so several accounts of one host can coexist in
a domain. `github.account` is set too, for tools that read it (git-gh-account).
"""
import re

from .util import Fail

ENV = {
    'GH_CONFIG_DIR': '/d/identity/gh',
    'GIT_CONFIG_GLOBAL': '/d/identity/gitconfig',
    'GIT_GH_ACCOUNT_STATE_DIR': '/d/identity/git-gh-account',
}
DIRECTORIES = ('gh', 'git-gh-account')
# The domain's global git configuration (created once; sessions may change it).
GITCONFIG = """\
[credential "https://github.com"]
\thelper =
\thelper = !gh auth git-credential
[credential "https://gist.github.com"]
\thelper =
\thelper = !gh auth git-credential
[credential]
\tuseHttpPath = true
[user]
\tuseConfigOnly = true
[init]
\tdefaultBranch = main
[safe]
\tdirectory = *
"""
ACCOUNT = re.compile(r'([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))(?:@([a-z0-9.-]+))?')
URL = re.compile(r'(https://[A-Za-z0-9.-]+(:\d+)?/|[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:)[A-Za-z0-9._~/-]+')
PATH = re.compile(r'[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*')

CLONE = r'''set -eu
url=$1 path=$2 login=$3
if [ -n "$login" ]; then
  git -c credential.username="$login" clone --quiet -- "$url" "$path"
  git -C "$path" config credential.username "$login"
  git -C "$path" config github.account "$login"
else
  git clone --quiet -- "$url" "$path"
fi
'''


def repo_path(project, repo):
    """Where a declared repository lives in the project (validated)."""
    url = repo.get('url')
    if not isinstance(url, str) or not URL.fullmatch(url):
        raise Fail(f'project {project}: repo url {url!r} must be https://HOST/... or USER@HOST:...')
    path = repo.get('path') or url.rstrip('/').rsplit('/', 1)[-1].rsplit(':', 1)[-1].removesuffix('.git')
    if not PATH.fullmatch(path) or '..' in path.split('/') or path.startswith('.'):
        raise Fail(f'project {project}: invalid repo path {path!r}')
    return path


def clone_command(project, repo):
    """argv (run in the scope image, in the project's home) that clones a declared repository."""
    path = repo_path(project, repo)
    account = repo.get('account') or ''
    m = ACCOUNT.fullmatch(account) if account else None
    if account and not m:
        raise Fail(f'project {project}: account {account!r} must be LOGIN or LOGIN@HOST')
    return ['sh', '-c', CLONE, 'clone', repo['url'], path, m[1] if m else '']


def ensure_identity(identity):
    """The forge part of a domain's identity directory."""
    for sub in DIRECTORIES:
        (identity / sub).mkdir(parents=True, exist_ok=True)
    gitconfig = identity / 'gitconfig'
    if not gitconfig.exists():
        gitconfig.write_text(GITCONFIG, encoding='utf-8')


LOGGED_IN = re.compile(r'Logged in to (\S+) (?:account|as) ([A-Za-z0-9-]+)')


def parse_account(text):
    """LOGIN[@HOST] -> (login, host); host defaults to github.com."""
    m = ACCOUNT.fullmatch(text or '')
    if not m:
        raise Fail(f'account {text!r} must be LOGIN or LOGIN@HOST')
    return m[1], m[2] or 'github.com'


def account_name(login, host):
    return login if host == 'github.com' else f'{login}@{host}'


def logged_in(status_output):
    """Accounts in `gh auth status` output, as LOGIN[@HOST]."""
    return sorted({account_name(m[2], m[1]) for m in LOGGED_IN.finditer(status_output)})
