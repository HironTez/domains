# Security

What `domains` walls off, how, and what it doesn't. The threat it is built for: **an agent or a dependency running in a session does something you didn't intend**, because it misread a task, followed instructions planted in a repository, or ran a malicious package. It should then damage at most the domain it ran in, and within that, mostly what the session could write anyway.

It is not a sandbox for hostile code that attacks the kernel. Sessions are rootless containers; a kernel or Podman escape is out of scope.

## Boundaries

| Boundary | Enforced by |
|---|---|
| domain ↔ domain | separate mounts: a session mounts only its domain's directories, never `ROOT` or other domains |
| session ↔ main machine's files | no mount of the user's home, the main machine's Podman socket or `/run/user/<uid>` |
| session ↔ main machine's network services | pasta forwards only the listed loopback ports into a session (the domain's services, permitted shared services, a project's `reach`) |
| project session ↔ the rest of its domain | read-only mounts of other projects, of `decl/` (except its scope chain's directories) and of other scopes |
| sessions ↔ the configuration | the machine configuration, host files and `data/state` (locks, the declarations' history) are never mounted |
| declared ↔ locked | ports and host/device allocations take effect only through the lock, which a session can't edit |
| session ↔ device | a broker on the main machine runs a fixed command set for the domain's own allocation; `adb` never reaches a session |

## Inputs the main machine treats as hostile

Everything a session can write is input to code running on the main machine outside every container. The rule: the main machine **reads and validates** that input, and anything that would *execute* it runs in a throwaway container.

- **Declarations** (`decl/`): parsed as TOML and validated (names, ports, paths, pinned images, allowlisted Podman options). Containerfiles and `tools.sh` run only inside container builds and scope containers.
- **The declarations' history** lives in `data/state/decl.git`, not in `decl/.git`. A session that could write `.git` could plant a hook, `core.fsmonitor` or a credential helper, and the reconciler's `git commit` would run it as you. Commits also ignore your global and system git configuration, so `.gitattributes` in `decl/` can't select a filter driver you have defined. `domain migrate` moves an older `decl/.git` and keeps only its objects and backup URL.
- **Project repositories:** `git status` and `git archive` (for `[build]` services) run in a container with the project read-only, no network and no capabilities. A repository's `.git/config` can define commands too.
- **Pruning `/d/tmp`** runs in a container that mounts only that folder, because a symlink swapped in during a walk on the main machine could aim the deletion anywhere.
- **Broker requests** from sessions (admin, project, device) are matched against fixed command lists and the session's own domain, and each is logged.

## Secrets

Service secrets are write-only from sessions. Only names declared in `secrets = [...]` can be set (typed without echo, piped, or generated), no command prints a value, and sessions don't mount `data/services`. This keeps values out of declarations, transcripts and git history.

It does **not** keep them from code: a service's code reads its own secrets, and a session that can change that code (the project's own sessions, the domain's admin session) can make it reveal them. Secrets of one project's services are out of reach of other projects' sessions, because those can't change the declarations or the code.

Forge tokens and agent logins live in the domain's identity directory, which every session of the domain can read. A domain's sessions are trusted with that domain's accounts; use separate domains for accounts that must not meet.

## Hosts

- **ssh hosts:** one Unix account per domain, bound to that domain by the agent on first use. Files, processes and Podman storage are separate per account. **Loopback ports are not:** another account on the same host can connect to a domain's published ports. Put mutually untrusted domains on different hosts.
- **Android hosts:** one UID and one storage image per domain, under a root-run runtime. The runtime and the device broker use `adb`, which is root on a rooted phone, so the phone trusts the main machine completely. Sessions only reach it through the broker. The runtime's Alpine minirootfs is checked against the checksum published next to it, so its integrity rests on TLS to the Alpine CDN. `runtime/sysvshm/libsysvshm.so` is a prebuilt binary; its source and build command are next to it.
- **Links** forward only the domain's own ports, from the domain's locked range.

## Network exposure

Service ports are published on loopback only. Publishing on the LAN is an explicit step on the main machine (`domain service expose`); no session can do it. `enter --port` publishes on loopback, for the session's lifetime.

## Known gaps

- Sessions have outbound internet access. A session can send whatever it can read (its domain's code and tokens) anywhere.
- Nested containers need `SYS_ADMIN` inside the session's user namespace, which widens the kernel surface a session can reach. Scopes that don't need them should set `nested_containers = false`.
- `/d/tmp` is a channel between all sessions of a domain, including between projects; agents are told to treat it as data.
- An admin session can do anything within its domain, and more sooner than the reconciler would.

## Reporting

Please report vulnerabilities privately through the repository's security advisories rather than in public issues.
