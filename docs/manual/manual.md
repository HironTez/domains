# Domains: user manual

How to work with projects under `domains`. Every session can read this file at `/d/manual/manual.md` (read-only), so all project, scope, account, host and service names in it are **made-up examples**.

In a session, find the real names with `ls /d/projects`, `ls /d/decl/scopes` and `ls /d/decl/services`. Commands marked *(main)* only work in a shell on the main machine, not in a session.

## The model in one minute

- **Domains** are walls: for example `personal` and `acme` (a client). Nothing of one is visible in the other: not its files, accounts, services or network ports. A domain marked `shared = true` runs infrastructure for others (a local model, web search) and holds no projects.
- **Projects:** a project is a directory, `ROOT/<domain>/data/projects/<project>/`, holding one or more repositories. Each project is bound to one **scope**.
- **Scopes:** a scope is a container image plus a shared tools directory. Scopes form a tree (`base`, then `web` under it, ...). A project gets the tools of its scope and of all its parents.
- **Sessions:** you work in a **session**, a container started from your shell. When you leave it, everything started in it is gone: background jobs, daemons, nested containers.
- **Declarations:** everything is described by files in `ROOT/<domain>/decl/` (a git repository). The reconciler applies changes automatically.
- **Hosts:** the main machine runs sessions and services. Other machines of yours (a server over ssh, a rooted Android phone) can run a domain's **services**; their ports still appear on the main machine's `localhost`.

`ROOT` is `~/domains` unless the configuration says otherwise.

## Daily work

```bash
project enter acme/shop-api                  # shell in the project (its home: /d/projects/shop-api)
project enter personal/notes -- claude       # run a command (an agent) directly
project enter acme/shop-api --rw shop-ui     # also open another project of acme read-write
project enter acme/shop-ui --port 21100:5173 # 127.0.0.1:21100 on the main machine reaches 5173 inside
domain enter acme                            # set up the domain: scopes and declarations writable
domain enter acme --admin                    # everything writable (snapshot first, red prompt)
  project enter shop-api                     #   inside it: a project session of acme; exit returns
domain status acme                           # scopes, projects, tools, services, drift, sessions  (main)
```

**Tab completion** completes names from the declarations: `project enter sho<Tab>` gives `acme/shop-api` (a bare word matches every domain), `project enter ac<Tab>` gives `acme/`.

Inside a project session:

- **Repositories** are at `~/<repo>`. Other projects of the domain are readable at `/d/projects/<other>`.
- **Two projects at once:** `--rw OTHER` (repeatable, same domain only) mounts `/d/projects/OTHER` read-write. The session is still the first project's: its home, scope tools and caches. Agents see it in `$DOMAIN_WRITABLE_PROJECTS`.
- **A port for this session:** `--port HOST:CONTAINER` (repeatable; `--port 21100` means the same port inside) publishes the session's port on the main machine's `127.0.0.1:HOST` while the session runs. HOST must be in the domain's port range and free. Only loopback, never the LAN. For something that should keep running, declare a service.
- **Handoffs between sessions:** `/d/tmp` (`$DOMAIN_TMP`) is shared read-write by every session of the domain. A session's own `/tmp` dies with it. Entries unchanged for 7 days are deleted; nothing there is backed up.

**From an admin session**, `project enter PROJECT [-- CMD]` opens a project session of the same domain on the same terminal. The admin session also controls the domain's services (below) through the main machine.

## Tools

| Need | Where | Who |
|---|---|---|
| a system package for a scope | `decl/scopes/<s>/Containerfile` (starts with `FROM parent`) | project session (its scope chain) or domain session |
| a user-level tool (npm global, downloaded binary) | `decl/scopes/<s>/tools.sh` (pin versions, check sha256) | same |
| a heavy SDK or toolchain | `decl/tools/<t>.toml`, then `tools = ["<t>"]` in a scope or project | domain session |
| a shared cache | `decl/caches/<c>.toml`, then `caches = ["<c>"]` | domain session |
| a new project | `decl/projects/<p>/project.toml` | domain session |
| an existing directory as a project | `project import acme/<p> DIR` | *(main)* |
| a new scope | `decl/scopes/<s>/` with `scope.toml` (`parent = "base"`), `Containerfile`, optional `tools.sh` | domain session |

The reconciler applies changes seconds after the files stop changing. Image changes reach **new** sessions; `tools.sh` results are live at once. A tool installed by hand into `/d/scopes` is **drift**: `domain status` reports it and a rebuild loses it.

A project:

```toml
# decl/projects/shop-api/project.toml
scope = "web"
tools = ["jdk-21"]              # optional
caches = ["gradle"]             # optional

[[repos]]
url = "https://github.com/acme-corp/shop-api.git"
account = "acme-bot"            # LOGIN or LOGIN@HOST; optional for public repositories
path = "shop-api"               # optional: directory in the project

[env]                           # for its sessions and services
API_BASE_URL = "http://127.0.0.1:21200"
```

A tool unit is an image (`image = "...@sha256:..."`, mounted read-only at `/d/tools/<t>`), a Containerfile next to it, or a writable volume (`volume = true`, filled with `tool enter acme/<t>` *(main)*). A unit nobody uses for an hour is archived and restored when connected again.

Removals and rollbacks are never automatic: `project rm`, `project rebind`, `scope rm`, `... rollback --to SNAPSHOT` *(main)*.

## Accounts

Each domain has its own forge accounts and coding-agent logins, in `/d/identity` (on the main machine `ROOT/<domain>/data/identity`). **Log in once per domain**:

```bash
domain account add acme acme-bot              # take the token from the main machine's gh  (main)
domain account add acme acme-bot --interactive   # or log in inside the domain
domain account list acme
domain enter acme                             # then start your agent and log in there
```

Every repository is cloned with the account its declaration names; `git config credential.username` in it shows which.

## Services

A domain's long-running programs are declared in `decl/services/<name>.toml` and run by the reconciler on the main machine (default) or on another host (`host = "<name>"`).

```toml
# decl/services/api.toml: the project's working tree, in its scope image
project = "shop-api"
workdir = "shop-api"
command = ["node", "server.js"]
ports = ["21200:8080"]            # HOST:CONTAINER; HOST in the domain's port range
reach = [21300]                   # loopback ports it may reach (other services, shared ones)
secrets = ["STRIPE_KEY"]          # names only
```

```toml
# decl/services/db.toml: a pinned image
image = "docker.io/library/postgres:17@sha256:<digest>"
ports = ["21300:5432"]
volumes = { data = "/var/lib/postgresql/data" }
secrets = ["POSTGRES_PASSWORD"]
backup = { command = ["pg_dumpall", "-U", "postgres"], keep = 14, suffix = "sql" }
```

```toml
# decl/services/web.toml: an image built from a commit, on another host
host = "server"
ports = ["21400:3000"]
memory = "256m"
[build]
project = "shop-ui"
repo = "shop-ui"
ref = "main"                      # what runs there: commit, then restart
```

- **Ports:** wherever a service runs, its HOST port is on the main machine's `127.0.0.1` and on `localhost` in the domain's sessions. IPv4 only.
- **Who reaches what:** the domain's sessions reach its services; other domains don't. A service reaches only what its `reach` lists. A shared domain's service lists the domains that may use it (`consumers = ["acme"]`); their sessions see it in `$DOMAIN_SHARED_SERVICES`.
- **Code changes:** a `project` service runs the working tree, so restart it after changing code. A `[build]` service runs a commit, so commit first and then restart it.
- **Secrets** are set, never read: `domain service secret acme/api STRIPE_KEY` (typed, not echoed, or piped in), `--generate`, `--unset`; `domain service secrets acme/api` lists the names. A declared secret that isn't set gets a random value when the service first starts.

```bash
domain service list acme
domain service status|logs|start|stop|restart acme/api [-n LINES] [--wait SECONDS]
domain service backup|backups acme/db
domain service expose acme/api 21200:8080        # publish on the LAN (--off to undo)  (main)
domain service rm|purge acme/api                 # after removing its declaration  (main)
```

In an admin session the domain can be left out (`domain service logs api`). In a project session the same commands work for that project's own services: `secrets`, `secret`, `start`, `restart`, `logs`, `status`.

## Hosts

Hosts are configured on the main machine, one file each, and a domain declares its own identity there:

```toml
# ~/.config/domains/hosts/server.toml           # decl/domain.toml of acme
kind = "ssh"                                     [hosts.server]
address = "server.example.net"                   user = "acme-svc"
```

`domain host list`, `domain host setup server`, `domain host shell server acme` *(main)*. The first apply locks the allocation; changing it later needs `domain relock acme --yes` *(main)*, so a session can't move its domain onto another domain's identity.

## Devices

A domain that declares `[devices.<name>]` gets the `device` command in its sessions (`device help`). It reaches only what the domain's allocation allows, for example its own Android user and the apps installed through it:

```bash
device install app-debug.apk --grant
device start com.example.notes
device logcat com.example.notes -n 200
device screenshot > screen.png
device permissions com.example.notes                     # what it requests and has
device grant com.example.notes POST_NOTIFICATIONS SCHEDULE_EXACT_ALARM notification-listener
device setting set alarm-volume 5                        # `device setting list` names them
```

There is no direct access (no `adb`). Grant permissions and change settings with these commands, not by tapping through the phone's Settings app.

## Snapshots

On Btrfs, sessions that can write snapshot what they can change first, and the reconciler does too before `tools.sh` runs. `domain snapshots acme`, `project rollback acme/shop-api --to SNAPSHOT` *(main)*. On other filesystems there are no snapshots; `domain status` says so.

## Troubleshooting

| Symptom | Check |
|---|---|
| a declaration change isn't applied | `domain status DOMAIN` (last apply and its error); the reconciler's log |
| "image not built" on enter | `domain apply DOMAIN` and read the error |
| a tool installed by hand vanished | it was drift: declare it in `tools.sh` |
| a service on another host is down | `domain status DOMAIN` (host state), `domain host shell HOST DOMAIN` *(main)* |
| a dev server in a session isn't reachable | enter with `--port HOST:CONTAINER` (HOST in the domain's range) |
| something on this machine looks wrong | `domain doctor` *(main)* |
