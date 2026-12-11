# Android plugin

A rooted Android phone (Magisk) can be two things for your domains:

- a **host** that runs their services (arm64 containers under a small Alpine runtime with Podman), and
- a **device** whose apps their sessions install and test, each domain in its own Android user, without `adb` in the session.

Enable the plugin in `~/.config/domains/config.toml`:

```toml
plugins = ["android"]
```

The main machine needs `adb`, with the phone connected over USB (or `adb connect`) and authorized.

## The phone as a host

```toml
# ~/.config/domains/hosts/phone.toml
kind = "android"
serial = "R5CN0EXAMPLE"         # optional: only if more than one device is attached
```

`domain host setup phone` (once, and after updates of the tool) installs the runtime under `/data/domains`: an Alpine minirootfs (downloaded from the Alpine CDN, checksum verified), Podman inside it, the `dsvc` agent, and a Magisk module that starts it at boot. The phone needs internet access during setup.

A domain that runs services there:

```toml
# decl/domain.toml
[hosts.phone]
uid = 2901          # 2900-2999, unique per domain, never changes
memory = "4g"       # cap for all of the domain's services on the phone
size_gb = 32        # the domain's storage: an ext4 image of this size
```

Each domain gets its own UID, storage image and Podman storage on the phone. Services are declared as usual with `host = "phone"` and run arm64 images: pin multi-arch images, or `[build]` from a commit (the build runs on the phone). `sysv_shm = true` in a service preloads a SysV shared-memory shim for programs such as PostgreSQL that need it on kernels without `CONFIG_SYSVIPC` (`runtime/sysvshm/`).

The phone's service ports are forwarded to the main machine's `127.0.0.1` with `adb forward`, and the `reach` ports the other way with `adb reverse`. The reconciler re-establishes them after a reconnect.

### Links

A service on the main machine can need a counterpart app on the phone, for example a reverse-tethering relay. A `[[links]]` entry keeps `adb reverse SOCKET tcp:PORT` in place while that service runs, and starts the app's action once after each reconnect:

```toml
[[links]]
service = "shared/relay"                  # DOMAIN/SERVICE on the main machine
socket = "localabstract:relay"
port = 31416
component = "com.example.relay/.MainActivity"
action = "com.example.relay.START"
```

## The phone as a device

```toml
# decl/domain.toml
[devices.phone]
android_user = 10       # the domain's own Android user (create it on the phone; 0 = primary)
```

Sessions of that domain get the `device` command (`device help`):

```
info                              Android user, registered apps
install APK [--grant]             install into this domain's Android user (registers the app)
uninstall PACKAGE
start PACKAGE [ACTIVITY]          launcher activity by default
stop|clear PACKAGE                force-stop / clear app data
logcat PACKAGE [-n LINES] [-f]    only that app's log lines
instrument PACKAGE/RUNNER [-e KEY VALUE]...
screenshot > FILE.png             only while this domain's user is on screen
input tap X Y | swipe X1 Y1 X2 Y2 [MS] | keyevent KEY... | text STRING
ui                                UI hierarchy (uiautomator) as XML
permissions PACKAGE               what the app requests and what it has in this user
grant|revoke PACKAGE PERMISSION...
setting [list] | get NAME | set NAME VALUE
```

`grant` and `revoke` take what the app requests: runtime permissions (`POST_NOTIFICATIONS`, `CAMERA`, ...; `pm grant` in the domain's user), special access kept as app-ops (`SCHEDULE_EXACT_ALARM`, `USE_FULL_SCREEN_INTENT`, `SYSTEM_ALERT_WINDOW`, `WRITE_SETTINGS`, `MANAGE_EXTERNAL_STORAGE`, `REQUEST_INSTALL_PACKAGES`, `PACKAGE_USAGE_STATS`, `TURN_SCREEN_ON`), and three switches of their own: `notification-listener`, `dnd-access` (alias `ACCESS_NOTIFICATION_POLICY`) and `battery-unrestricted` (alias `REQUEST_IGNORE_BATTERY_OPTIMIZATIONS`). Install-time permissions are granted at install; `install --grant` grants all runtime ones.

`setting` changes only a fixed list with checked values: vibration and haptics, the vibration intensities, screen-off timeout (per Android user), and stay-awake, ringer mode, do not disturb and the ring, music, alarm and notification volumes (the whole phone). `set` prints the old and the new value. Settings of the whole phone also change for the other domains and the phone's owner; the battery exemption is per package for all users.

A broker on the main machine runs these with `adb`, only for the domain's Android user and only for apps the domain installed through it (or that you registered: `domain device adopt acme/phone com.example.app`). `adb` itself, which is root on a rooted phone, never reaches a session.

## Limits

- One phone is one host kind instance; several phones are several host files.
- Domains on the same phone share its kernel and its loopback ports; put mutually untrusted domains on different phones.
- The phone can be disconnected: its services keep running, but commands from the main machine fail with "not connected" until it is back.
