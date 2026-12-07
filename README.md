# domains

Walled workspaces for projects and the coding agents working on them, on one Linux machine plus any other machines you want to run services on.

A **domain** (`personal`, `acme`, `client-b`) holds projects, their tools, forge accounts, agent logins and services, and sees nothing of the other domains. You work in **sessions**: rootless Podman containers that start from your shell and die completely when you leave, background jobs and nested containers included. Everything is **declared** in a git repository per domain and applied by a reconciler, so a machine can be rebuilt from declarations plus git remotes.

```bash
domain init acme                       # a domain with a base scope and a free port range
$EDITOR ~/domains/acme/decl/projects/shop/project.toml
project enter acme/shop                # a shell in the project; tools from its scope
project enter acme/shop -- claude      # or an agent, walled into this one domain
domain status acme
```

- **Scopes:** a tree of container images plus shared tool directories per domain (`base` → `web` → ...). A project gets its scope's chain; tools installed by hand show up as drift.
- **Heavy tools and caches:** SDKs as tool units (images or volumes), archived when unused. Caches are shared between the projects that declare them.
- **Services:** long-running containers declared next to the projects. They run on this machine or on another **host** (a server over ssh, a rooted Android phone), and their ports are on `localhost` in the domain's sessions wherever they run. Write-only secrets, backups, LAN exposure as an explicit admin step.
- **Devices:** narrow, checked access from sessions to hardware, e.g. installing and testing apps in a domain's own Android user without `adb`.
- **Snapshots:** on Btrfs, every writable session snapshots what it can change first.
- **Agents:** Claude Code, Codex and Pi keep one login per domain; the session manual is mounted as their global instructions.

## Requirements

Linux with Python 3.11+, rootless Podman 5.0+ with pasta, systemd user units, subuid/subgid ranges for your user, `git`, `tar`, `zstd`. Btrfs for snapshots (optional). `domain doctor` checks all of it.

## Install

```bash
git clone https://github.com/OWNER/domains && cd domains
bin/domain install          # commands in ~/.local/bin, the reconciler and timers, completion
domain doctor
```

`bin/domain` runs from the checkout without installing. A single-file build: `make zipapp` (dist/domains.pyz).

## Documentation

- [docs/manual/manual.md](docs/manual/manual.md): the user manual (also mounted into every session)
- [docs/configuration.md](docs/configuration.md): the machine configuration and the declarations
- [docs/hosts.md](docs/hosts.md): other machines that run services; [docs/android.md](docs/android.md): the Android plugin
- [docs/design.md](docs/design.md): how it works and why; [docs/security.md](docs/security.md): what is walled and what isn't
- [examples/acme](examples/acme): a complete example domain

## Status

Early. Linux only so far; the platform layer (container engine, storage, service manager) and host kinds are interfaces, so other platforms can be added (see docs/design.md).

## License

MIT, see [LICENSE](LICENSE).
