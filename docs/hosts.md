# Hosts

The **main machine** (host `local`) runs sessions, the reconciler and services. Any number of other **hosts** can run a domain's services. They run images, not working trees: a pinned image, a Containerfile from the declarations, or a `[build]` of a committed revision of a project. Sessions stay on the main machine.

Wherever a service runs, its ports end up on the main machine's `127.0.0.1`, so the domain's sessions reach every service of the domain on `localhost:PORT`. Services on a host reach the main machine's ports they list in `reach`: the main machine forwards those to the host ("uplinks").

## Adding a host

1. Describe it on the main machine:
   ```bash
   domain host add server ssh address=server.example.net
   # writes ~/.config/domains/hosts/server.toml
   ```
2. Give each domain that uses it an identity there, in its `decl/domain.toml`:
   ```toml
   [hosts.server]
   user = "acme-svc"
   ```
3. `domain host setup server` (if the kind needs it), then `domain apply acme`. The first apply locks the allocation.
4. Declare services with `host = "server"`.

`domain host list` shows hosts and which domains use them. `domain host shell server acme` opens a shell as the domain's identity there. `domain doctor` checks that every host answers.

## ssh hosts

Any Linux machine with rootless Podman 4.4+ (with pasta) and Python 3.8+.

```toml
# ~/.config/domains/hosts/server.toml
kind = "ssh"
address = "server.example.net"
port = 22                          # optional
identity = "~/.ssh/id_domains"     # optional: the key for every account on this host
python = "python3"                 # optional
options = ["StrictHostKeyChecking=yes"]   # optional: extra ssh -o options
```

**One account per domain on the host.** Create it yourself (`useradd acme-svc`, subuid/subgid ranges, `loginctl enable-linger acme-svc` so services start at boot) and authorize your key for it. The tool copies a self-contained agent (`remote/dsvc.py`) into `~/.local/share/domains/` of that account, and the first run binds the account to the domain and its port range: it then refuses any other domain.

A **link unit** per (host, domain) on the main machine keeps one `ssh -N` running with the domain's forwards: service ports from the host's loopback to the main machine's `127.0.0.1`, and the uplinks the other way. The reconciler restarts it when the ports change.

**Isolation on the host** comes from the Unix accounts: separate files, processes and Podman storage per domain. Loopback ports are not per account: another account on the same host can connect to a domain's published ports. Put mutually untrusted domains on different hosts.

## Writing a new host kind

A kind is a class registered with `domains.hosts.register` (see `hosts/__init__.py`, `HostKind`). It says:

- which keys its host file and a domain's allocation accept (`validate_config`, `validate_allocation`), and when two domains' allocations clash (`clash`);
- how to reach the domain's identity there (`transport`, `connected`);
- how to install and run the agent (`prepare`, `agent_argv`); a kind built on `hosts.remote.DsvcKind` reuses the `dsvc` protocol;
- how ports get between the host and the main machine (`link`, `link_state`, `keepalive`);
- optionally a `DeviceKind` (`devices`), if hosts of this kind are also devices for sessions.

`ssh` (`hosts/ssh.py`) is the reference; `plugins/android` is a plugin that adds a kind. A plugin is a package `domains.plugins.<name>` that registers its kinds on import and is enabled with `plugins = ["<name>"]` in config.toml.
