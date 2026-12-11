# domains

Walled workspaces and project sessions.

Every project is in its own container. You work in isolated `sessions` that cleanup any leftover processes on exit.

- A **domain** (`personal`, `work`) is an isolated workspace that holds `projects`, `scopes` and `services`.
- A **scope** (`web`, `Android`) is a container for tools that can be used by multiple projects. Scopes can be nested.
- A **project** container holds the source, project-specific packages, tools and any produced data. It also gets access to required `scopes` and a read-only access to other `projects` within the same domain.

Everything is declared so the state can be rebuilt from declarations.

```bash
domain init work                       # a domain with a base scope and a free port range
$EDITOR ~/domains/work/decl/projects/shop/project.toml
project enter work/shop                # a shell in the project; tools from its scope
project enter work/shop -- claude      # or an agent, walled into this one domain
domain status work
```

- **Heavy tools and caches:** SDKs as tool units (images or volumes), archived when unused. Caches are shared between the projects that declare them.
- **Services:** long-running containers. They run on this machine or on another **host**.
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
