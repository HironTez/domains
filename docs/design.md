# Design

## Goals

- **Walls between domains.** An agent working for one client can't see another client's projects, tools, credentials or services, nor your personal ones.
- **Sessions die completely.** Whatever a session starts (background jobs, `nohup` daemons, nested containers) ends with it.
- **Declared, not accumulated.** Tools, projects, services and accounts are declared in one git repository per domain; a machine comes back from declarations plus git remotes. Hand-installed tools show up as drift.
- **Shared where it is cheap.** Inside a domain, projects share tools through a tree of scopes, and heavy SDKs and caches through units.
- **Nothing on the main machine runs project code**, except inside containers.

## Objects

| Object | Declared in | Data | Removed by |
|---|---|---|---|
| domain | `decl/domain.toml` | `ROOT/<d>/` | by hand |
| scope | `decl/scopes/<s>/` (`scope.toml`, `Containerfile`, `tools.sh`) | `data/scopes/<s>/` (its tools directory) | `scope rm` (cascades to sub-scopes; refuses while projects are bound unless `--detach`) |
| project | `decl/projects/<p>/project.toml` | `data/projects/<p>/` (its home: repos, project-only tools, inner Podman storage) | `project rm` |
| tool unit | `decl/tools/<t>.toml` | an image, or `data/tools/<t>/` | archived when unused, archive deleted after 90 days |
| cache | `decl/caches/<c>.toml` | `data/caches/<c>/` | with its last project, or `domain cache prune` |
| service | `decl/services/<n>.toml` | `data/services/` (secrets, volumes) | `domain service rm|purge` |

Scope and project directories are Btrfs subvolumes when the storage supports it, so snapshots are instant.

## Sessions

A session is a fresh `podman run --rm --init` container of the project's scope image, started from the user's shell. When the shell exits, the container's init exits and the kernel kills every process in its PID namespace. A reaper removes containers whose launcher died.

Paths are the same in every session (`/d/...`):

| Mount | Project session | Domain session | Admin session |
|---|---|---|---|
| `/d/projects` | read-only, own project (and `--rw` ones) read-write | read-only | read-write |
| `/d/scopes/<s>` | its scope chain, read-write | all, read-write | all, read-write |
| `/d/decl` | read-only, except its chain's scope directories | read-write | read-write |
| `/d/tools/<t>`, `/d/caches/<c>` | the connected ones | the live ones | the live ones |
| `/d/identity` | read-write | read-write | read-write |
| `/d/tmp` | read-write | read-write | read-write |
| other domains, the user's home, the main machine's Podman | not mounted | not mounted | not mounted |

The session manual (`assets/AGENTS.session.md`) is mounted read-only where each coding agent reads its global instructions, and the user manual at `/d/manual`.

**Network.** Sessions use pasta. The ports a session may reach on the main machine's loopback are forwarded into it one by one (`-T`): the domain's own services, shared services that list the domain as a consumer, and for a project session the `reach` ports of its project's services. Nothing else on the main machine's loopback is reachable. `localhost` is IPv4 inside (a hosts file plus an nft rule against `::1` on forwarded ports, which pasta would otherwise forward to `::1` on the main machine). `--port HOST:CONTAINER` publishes a session port on the main machine's `127.0.0.1` for the session's lifetime.

**Nested containers** run rootless inside the session's user namespace (every capability in a user namespace of their own, none beyond `NET_ADMIN` in the container, `/dev/fuse`, no SELinux label, the default seccomp profile as with `SYS_ADMIN`, no `--privileged`), with storage in the project's home. A scope can turn them off (`nested_containers = false`). Such a session runs in a child user namespace with its own mount, PID and network namespaces, so that the kernel locks its read-only mounts ([security.md](security.md#read-only-mounts-in-sessions-with-nested-containers)); `/dev/net/tun` lets pasta connect its network.

**Admin and project sessions talk to the main machine through a broker.** The launcher listens on a socket mounted into the session. The session's `domain` (and in admin sessions `project`) client passes its terminal over it. The launcher accepts a fixed list of commands for that domain (`sessions.ADMIN_ACTIONS`, `PROJECT_ACTIONS`), runs them and logs each. Project sessions get only their own project's services. Removals, LAN exposure, relock and rollbacks are never reachable from a session.

## Declarations and the reconciler

`domain-reconciler` (a user unit) watches every domain's `decl/` and applies changes a few seconds after the files stop changing. It only creates and updates:

- builds scope images (`localhost/domain-scope-<d>.<s>`, labeled with a hash of the scope's chain), each from only its own directory;
- runs `tools.sh` in the scope's image with only that scope's tools directory writable, after a snapshot, and records a manifest of the result (anything else later is drift);
- creates projects and clones their repositories in a throwaway container with the domain's identity;
- makes connected tool units live, archives unused ones after a grace period;
- creates, updates and restarts services on every host;
- commits the declarations and pushes them to branch `decl-<domain>` if a remote is configured (by hand: `git --git-dir data/state/decl.git remote add origin <url>`). The git directory is `data/state/decl.git`, outside the session-writable `decl/` (sessions see it read-only at `/d/decl/.git`), and commits run without hooks, fsmonitor, or the user's global and system git configuration: everything in `decl/` is session input.

It never deletes. A removed declaration shows up in `domain status` until it is removed with an explicit command.

## The lock

Domain sessions edit `decl/domain.toml`. What keeps domains apart must not follow such an edit: the port range, the identity on each host, the user on each device. So each value is checked against every other domain the first time it is used and stored in `data/state/lock.json`, outside every session. Changes take effect with `domain relock` on the main machine, which checks again.

## Hosts and services

See [hosts.md](hosts.md). The model: every service, wherever it runs, ends up on the main machine's loopback under one port of the domain's range, and the domain's sessions reach exactly those ports. Hosts other than the main machine run images only, built from commits, never live working trees: a different machine may have a different architecture and can't mount the main machine's files reliably.

## Platform layer

`platform/` isolates what is specific to this Linux setup:

- `engine.py`: the container engine (Podman): run options for sessions, networking, image mounts.
- `storage.py`: snapshots (Btrfs subvolumes, or a plain backend without snapshots).
- `services.py`: the service manager (systemd user units, rendered from a `Unit` description).

A port to another system (macOS with a Linux VM, for example) means new implementations of these three plus the session launcher's assumptions about namespaces. Host kinds (`hosts/`) are already pluggable.

## Not covered

- Uncommitted work and caches aren't restorable from declarations; projects without a remote need their own backup.
- Secrets are write-only from sessions, but code that a service runs can read the service's own secrets. A session that can change that code can therefore reach them (see [security.md](security.md)).
- Windows and macOS main machines.
