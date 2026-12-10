# Configuration

Two kinds of files: the **machine configuration** (yours, never visible in sessions) and each domain's **declarations** (a git repository that domain sessions can edit).

## Machine configuration

`$DOMAINS_CONFIG`, or `$XDG_CONFIG_HOME/domains/config.toml` (`~/.config/domains/config.toml`). Every key is optional; `domain install` writes the defaults.

```toml
root = "~/domains"             # ROOT/<domain>/{decl,data}
manual = "/path/to/dir"        # mounted read-only at /d/manual in sessions (default: docs/manual)
engine = "/usr/bin/podman"     # container engine (default: podman on PATH)
git = "/usr/bin/git"           # for the declaration history (default: git on PATH; set it when
                               #   a wrapper on PATH refuses `git init`)
storage = "auto"               # auto | btrfs | plain (snapshots need btrfs)
service_manager = "systemd"    # how units run: systemd user units
bin_dir = "~/.local/bin"       # where `domain install` writes the commands
plugins = ["android"]          # optional plugins (domains.plugins.<name>)
```

Hosts are files next to it: `~/.config/domains/hosts/<name>.toml` (see [hosts.md](hosts.md)).

Environment overrides: `DOMAINS_ROOT` (the root), `DOMAIN_MANUAL_DIR`, `DOMAIN_TOOL_GRACE` (seconds before an unused tool unit is archived, default 3600), `DOMAIN_ARCHIVE_DAYS` (how long archives stay, default 90).

## A domain

```
ROOT/acme/
  decl/                      the declarations (work tree; sessions can write it)
    domain.toml
    scopes/<scope>/          scope.toml, Containerfile, tools.sh, helper files
    projects/<project>/      project.toml
    services/<name>.toml     plus <name>.Containerfile or <name>/ (a build context)
    tools/<tool>.toml        plus tools/<tool>/Containerfile for a built tool
    caches/<cache>.toml
  data/                      never in git
    projects/ scopes/ tools/ caches/   (Btrfs subvolumes when available)
    identity/                forge and agent logins
    services/                secrets (<name>.env) and volumes
    state/                   lock.json, apply results, logs, decl.git (the declarations' history)
    snapshots/ archive/ tmp/
```

[examples/acme](../examples/acme) has one of each.

### domain.toml

```toml
schema = 1
image = "registry.fedoraproject.org/fedora:44@sha256:<digest>"   # root scopes build FROM it
ports = [21000, 21999]          # this domain's ports: services, session --port
shared = false                  # true: infrastructure for other domains (no projects)
agents = ["claude-code"]        # coding agents whose state sessions keep (default: all)

[hosts.server]                  # this domain's identity on a host (see hosts.md)
user = "acme-svc"

[devices.phone]                 # a device its sessions may use (see android.md)
android_user = 10
```

`ports`, `[hosts.*]` and `[devices.*]` are **locked** on first use (`data/state/lock.json`): they keep domains apart, and a session can edit domain.toml. A change takes effect after `domain relock acme --yes` on the main machine, which checks it against the other domains again.

### Scopes

`scope.toml` (all optional): `parent = "base"` (none: a root scope, built from `image`), `tools = [...]`, `caches = [...]`, `env = {...}`, `nested_containers = true`. With nested containers, the scope's image needs `unshare` (util-linux 2.39 or newer; without it, nested containers are off) and, for container networks, `pasta` (passt); `DOMAIN` and `DOMAIN_*` can't be set in `env` (here or in tools, caches and projects).

`Containerfile` starts with `FROM parent` (replaced by the parent's image). Its build context is the scope's directory.

`tools.sh` runs in the scope's image with `$TOOLS=/d/scopes/<scope>` writable and `$TOOLS/bin` on PATH; it reruns when it or a helper file next to it changes. What it installs is recorded; anything else in `$TOOLS` later is drift.

### Projects

`project.toml`: `scope` (required), `tools`, `caches`, `[env]`, and `[[repos]]` with `url`, `account` (`LOGIN` or `LOGIN@HOST`; optional for public repositories) and `path`.

### Tools and caches

A tool: `image = "...@sha256:..."` (optionally `subpath`), or `tools/<name>/Containerfile`, or `volume = true`; plus `path = ["bin"]` and `env = {...}`. A cache: `env = {...}` pointing tools at `/d/caches/<name>`.

### Services

See the manual's "Services" section and the docstring of `src/domains/services.py`, which lists every key. Exactly one of `project`, `image`, `containerfile` or `[build]` says what runs. `project` services run only on the main machine; images run anywhere.

## Commands

```
domain   install [--no-units] | uninstall | doctor
domain   init DOMAIN [--image IMAGE] [--ports LOW-HIGH] [--shared]
domain   migrate DOMAIN [--dry-run] | relock DOMAIN [--yes]
domain   host list | add NAME KIND [KEY=VALUE]... | setup NAME | shell NAME DOMAIN
domain   apply | status | snapshot | snapshots   DOMAIN
domain   enter DOMAIN [--admin] [--port HOST[:CONTAINER]]... [-- CMD]
domain   account add|rm|list DOMAIN [LOGIN[@HOST]] [--from GH_CONFIG_DIR] [--interactive]
domain   cache prune DOMAIN | reap | rollback DOMAIN --to SNAPSHOT
domain   service list|status|logs|start|restart|stop|rm|purge|secrets|secret|seed|backup|backups|expose ...
domain   device info|<plugin action> DOMAIN/DEVICE ...
project  enter DOMAIN/PROJECT [--rw PROJECT]... [--port ...] [-- CMD] | rm | rollback | rebind | import
scope    rm DOMAIN/SCOPE [--detach] | rollback
tool     enter | archive | restore | purge   DOMAIN/TOOL
```

`--help` on each command has the details.
