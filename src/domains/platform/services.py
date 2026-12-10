"""Service manager: long-running units (the reconciler, host services, links to other hosts).

systemd user units are the one implementation. A unit is described by `Unit` and rendered by
the manager, so launchd or a built-in supervisor only need to implement this class.
"""
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .. import config
from ..util import Fail, login_name, run, write_atomic


@dataclass
class Unit:
    name: str                      # without suffix, e.g. domain-reconciler
    description: str
    command: list                  # argv
    restart: str = 'always'        # always | on-failure | no
    stop_command: list = None
    stop_timeout: int = 60
    timer: str = None              # systemd OnCalendar / OnUnitActiveSec expression -> a timer
    timer_boot: str = None         # OnBootSec, with timer
    oneshot: bool = False
    kill_mixed: bool = False
    env: dict = field(default_factory=dict)


def _quote(arg):
    arg = str(arg)
    if any(ord(c) < 32 for c in arg):
        raise Fail(f'control character in a unit file value: {arg!r}')
    if arg and not any(c in arg for c in ' "\'\\%$;'):
        return arg
    return '"' + arg.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%').replace('$', '$$') + '"'


class Systemd:
    name = 'systemd'

    def __init__(self):
        self.dir = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'systemd' / 'user'

    def available(self):
        """None if the user's systemd answers, else why not."""
        if not shutil.which('systemctl'):
            return 'systemctl not found'
        out = run(['systemctl', '--user', 'is-system-running'], check=False, capture_output=True, text=True)
        state = out.stdout.strip()
        if state in ('', 'offline', 'unknown'):
            return f'no systemd user instance ({(out.stderr or state or "no answer").strip()[:200]})'
        return None

    def _ctl(self, *args, capture=True):
        if not shutil.which('systemctl'):
            raise Fail('systemctl not found: the service manager is systemd (user units)')
        return run(['systemctl', '--user', *args], check=False, capture_output=capture, text=True)

    def render(self, unit):
        env = {'PATH': os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin'), **unit.env}
        _quote(unit.description)
        lines = ['[Unit]', f'Description={unit.description}', 'After=network-online.target', '',
                 '[Service]']
        lines += [f'Environment={_quote(f"{k}={v}")}' for k, v in env.items()]
        lines.append('ExecStart=' + ' '.join(map(_quote, unit.command)))
        if unit.oneshot:
            lines.append('Type=oneshot')
        else:
            if unit.stop_command:
                lines.append('ExecStop=' + ' '.join(map(_quote, unit.stop_command)))
            if unit.restart != 'no':
                lines += [f'Restart={unit.restart}', 'RestartSec=10']
            lines.append(f'TimeoutStopSec={unit.stop_timeout}')
        if unit.kill_mixed:
            lines.append('KillMode=mixed')
        if not unit.timer:
            lines += ['', '[Install]', 'WantedBy=default.target']
        return '\n'.join(lines) + '\n'

    def render_timer(self, unit):
        lines = ['[Unit]', f'Description={unit.description} (timer)', '', '[Timer]']
        if unit.timer_boot:
            lines.append(f'OnBootSec={unit.timer_boot}')
        if unit.timer.startswith('every '):
            lines.append(f'OnUnitActiveSec={unit.timer.removeprefix("every ")}')
        else:
            lines += [f'OnCalendar={unit.timer}', 'Persistent=true', 'RandomizedDelaySec=120']
        lines += ['', '[Install]', 'WantedBy=timers.target']
        return '\n'.join(lines) + '\n'

    def install(self, unit):
        """Write the unit (and its timer); returns True if anything changed."""
        files = {f'{unit.name}.service': self.render(unit)}
        if unit.timer:
            files[f'{unit.name}.timer'] = self.render_timer(unit)
        changed = False
        for filename, text in files.items():
            path = self.dir / filename
            if not path.is_file() or path.read_text(encoding='utf-8') != text:
                write_atomic(path, text)
                changed = True
        return changed

    def uninstall(self, name):
        self._ctl('disable', '--now', f'{name}.service', f'{name}.timer')
        for suffix in ('service', 'timer'):
            (self.dir / f'{name}.{suffix}').unlink(missing_ok=True)

    def reload(self):
        self._ctl('daemon-reload')

    def enable(self, name, timer=False):
        self._ctl('enable', '--now' if timer else '--quiet', f'{name}.{"timer" if timer else "service"}')

    def start(self, name):
        return self._ctl('start', f'{name}.service', capture=False).returncode

    def stop(self, name):
        return self._ctl('stop', f'{name}.service', capture=False).returncode

    def restart(self, name):
        return self._ctl('restart', f'{name}.service', capture=False).returncode

    def is_active(self, name):
        if not shutil.which('systemctl'):
            return False
        return self._ctl('is-active', '--quiet', f'{name}.service').returncode == 0

    def state(self, name, timer=False):
        """True if active, else a short description of the state (timer: of NAME.timer)."""
        if not shutil.which('systemctl'):
            return 'unknown (no systemctl)'
        state = self._ctl('is-active', f'{name}.{"timer" if timer else "service"}').stdout.strip()
        return True if state == 'active' else state or 'unknown'

    def status(self, name):
        self._ctl('status', '--no-pager', '-n', '5', f'{name}.service', capture=False)

    def logs(self, name, lines):
        run(['journalctl', '--user', '-u', f'{name}.service', '-n', str(lines), '--no-pager', '-o', 'cat'],
            check=False)

    def units(self, prefix):
        """Installed unit names (without suffix) starting with prefix."""
        if not self.dir.is_dir():
            return []
        return sorted({p.name.rsplit('.', 1)[0] for p in self.dir.glob(f'{prefix}*.service')})

    def lingering(self):
        out = run(['loginctl', 'show-user', login_name(), '-p', 'Linger'],
                  check=False, capture_output=True, text=True).stdout
        return out.strip() == 'Linger=yes'


_manager = None


def manager():
    global _manager
    if _manager is None:
        kind = config.get().service_manager
        if kind != 'systemd':
            raise Fail(f'service manager {kind!r} is not supported (only systemd)')
        _manager = Systemd()
    return _manager
